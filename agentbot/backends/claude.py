import glob
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import AgentSession

log = logging.getLogger("agentbot.backends.claude")


def _find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    for candidate in [
        Path.home() / ".local" / "bin" / "claude",
        Path.home() / ".claude" / "local" / "claude",
        Path("/usr/local/bin/claude"),
    ]:
        if candidate.is_file():
            return str(candidate)
    return "claude"


CLAUDE_BIN = _find_claude()


def control_ok(resp: dict | None) -> tuple[bool, dict, str]:
    """Unpack a control() return value into (success, payload, error).

    Responses look like {"type": "control_response", "response":
    {"subtype": "success"|"error", "request_id": ..., "response": {...} |
    "error": "..."}}.
    """
    if not resp:
        return False, {}, "no response (timed out or process died)"
    r = resp.get("response") or {}
    if r.get("subtype") == "success":
        return True, r.get("response") or {}, ""
    return False, {}, r.get("error") or json.dumps(resp)


class ClaudeSession(AgentSession):
    """Claude Code: one long-lived `claude -p` process per chat, user turns and
    control requests (interrupt, set_model, ...) over stdin as stream-json."""

    backend = "claude"
    label = "Claude Code"
    binary = "claude"
    permission_modes = ["auto", "plan", "acceptEdits", "manual", "dontAsk", "bypassPermissions"]
    supports_effort = True

    def __init__(self, session_id: str, cwd: str, model: str,
                 permission_mode: str, effort: str = None,
                 resume: bool = False, on_event=None, system_prompt: str = None,
                 on_model=None):
        self.session_id = session_id
        self.cwd = cwd
        self.model = model
        self.permission_mode = permission_mode
        self.effort = effort
        self.system_prompt = system_prompt
        self.on_event = on_event
        # exact model id the API reports (e.g. claude-opus-5-5), not the alias
        self.resolved_model = None
        self.on_model = on_model
        self._catalog = None
        self.proc = None
        self._reader_thread = None
        self._lock = threading.Lock()
        self._pending_controls: dict[str, threading.Event] = {}
        self._control_responses: dict[str, dict] = {}
        self._alive = False
        self.last_activity = time.monotonic()
        self.init_data = None
        self._start(resume=resume)

    def _build_cmd(self, resume: bool) -> list[str]:
        cmd = [
            CLAUDE_BIN, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", self.permission_mode,
        ]
        # no --model: let settings files pick, the same as running `claude` here
        if self.model:
            cmd.extend(["--model", self.model])
        if resume:
            cmd.extend(["--resume", self.session_id])
        else:
            cmd.extend(["--session-id", self.session_id])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        # Claude Code snapshots this on the conversation's first request and a
        # --resume keeps the snapshot, so edits land on the next /clear or /new
        if self.system_prompt:
            cmd.extend(["--append-system-prompt", self.system_prompt])
        return cmd

    def _start(self, resume: bool = False):
        cmd = self._build_cmd(resume)
        shown = [f"<{len(a)} chars>" if a == self.system_prompt else a for a in cmd]
        log.info("spawning: %s (cwd=%s)", " ".join(shown), self.cwd)
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
            cwd=self.cwd,
        )
        self._alive = True
        self._init_event = threading.Event()
        self._reader_thread = threading.Thread(
            target=self._read_loop, daemon=True, name=f"reader-{self.session_id[:8]}",
        )
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, daemon=True, name=f"stderr-{self.session_id[:8]}",
        )
        self._stderr_thread.start()

    def wait_ready(self, timeout: float = 10.0) -> bool:
        """Is the subprocess up and talking?

        The CLI emits system/init only after the first user message, so init is
        useless as a readiness signal — waiting on it made every --resume look
        like a failure. The control channel answers before init, and a resume of
        an unknown session id exits within ~1s, so probe that instead.
        """
        if self._init_event.is_set():
            return self.alive
        ok, _, _ = control_ok(self.control("get_context_usage", timeout=timeout))
        return ok and self.alive

    def _read_loop(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    log.warning("non-json line from claude: %r", line[:200])
                    continue

                self.last_activity = time.monotonic()

                if event.get("type") == "system" and event.get("subtype") == "init":
                    self.init_data = event
                    self._note_model(event.get("model"))
                    log.info("session init: session_id=%s, model=%s",
                             event.get("session_id"), event.get("model"))
                    if event.get("session_id"):
                        self.session_id = event["session_id"]
                    self._init_event.set()

                elif event.get("type") == "assistant":
                    self._note_model((event.get("message") or {}).get("model"))

                elif event.get("type") == "control_response":
                    # the CLI nests request_id inside "response", not at top level
                    req_id = (event.get("request_id")
                              or (event.get("response") or {}).get("request_id"))
                    if req_id and req_id in self._pending_controls:
                        self._control_responses[req_id] = event
                        self._pending_controls[req_id].set()

                if self.on_event:
                    try:
                        self.on_event(event)
                    except Exception:
                        log.exception("on_event handler error")
        except Exception:
            log.exception("reader loop crashed")
        finally:
            self._alive = False
            log.info("reader loop ended for %s", self.session_id[:8])
            for ev in self._pending_controls.values():
                ev.set()

    def _note_model(self, model: str | None):
        # "<synthetic>" marks CLI-generated messages, not a real model
        if not model or model.startswith("<") or model == self.resolved_model:
            return
        self.resolved_model = model
        if self.on_model:
            try:
                self.on_model(model)
            except Exception:
                log.exception("on_model handler error")

    def current_model(self) -> str | None:
        """Exact model id in use. Before the first reply, ask the CLI: its
        get_context_usage reports the model after settings files are applied."""
        if not self.resolved_model:
            ok, resp, _ = control_ok(self.control("get_context_usage"))
            if ok:
                self._note_model(resp.get("model"))
        return self.resolved_model

    def model_catalog(self) -> list[dict]:
        """Claude Code's model picker entries: value (alias), resolvedModel
        (exact id), displayName. Only the initialize response carries these;
        it's safe to send mid-session."""
        if self._catalog is None:
            ok, resp, _ = control_ok(self.control("initialize"))
            if not ok:
                return []
            self._catalog = resp.get("models") or []
        return self._catalog

    def _stderr_loop(self):
        try:
            for line in self.proc.stderr:
                line = line.strip()
                if line:
                    log.debug("claude stderr: %s", line[:500])
        except Exception:
            pass

    @property
    def alive(self) -> bool:
        return self._alive and self.proc is not None and self.proc.poll() is None

    def send_user(self, text: str):
        msg = {
            "type": "user",
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
            "session_id": "",
        }
        self._write(json.dumps(msg))

    def control(self, subtype: str, timeout: float = 10.0, **kwargs) -> dict | None:
        req_id = str(uuid.uuid4())
        request = {"subtype": subtype, **kwargs}
        msg = {
            "type": "control_request",
            "request_id": req_id,
            "request": request,
        }
        event = threading.Event()
        self._pending_controls[req_id] = event
        self._write(json.dumps(msg))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if event.wait(0.25):
                self._pending_controls.pop(req_id, None)
                return self._control_responses.pop(req_id, None)
            if not self.alive:
                break
        self._pending_controls.pop(req_id, None)
        if self.alive:
            log.warning("control request %s timed out", subtype)
        else:
            log.warning("control request %s: process not alive", subtype)
        return None

    def _write(self, line: str):
        with self._lock:
            if self.proc and self.proc.stdin and self.proc.poll() is None:
                try:
                    self.proc.stdin.write(line + "\n")
                    self.proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    log.warning("write failed — process dead")
                    self._alive = False

    def interrupt(self):
        return self.control("interrupt")

    def terminate(self):
        self._alive = False
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        log.info("terminated session %s", self.session_id[:8])

    # capabilities

    def set_model(self, model: str) -> tuple[bool, str]:
        ok, _, err = control_ok(self.control("set_model", model=model))
        if ok:
            self.model = model
            entry = next((m for m in self.model_catalog()
                          if model in (m.get("value"), m.get("resolvedModel"))), None)
            if entry and entry.get("resolvedModel"):
                # the session only reports it on its next reply; know it now
                self._note_model(entry["resolvedModel"])
        return ok, err

    def set_permission_mode(self, mode: str) -> tuple[bool, str]:
        ok, _, err = control_ok(self.control("set_permission_mode", mode=mode))
        if ok:
            self.permission_mode = mode
        return ok, err

    def context_usage(self) -> tuple[int, int] | None:
        ok, usage, _ = control_ok(self.control("get_context_usage"))
        if not ok:
            return None
        return usage.get("totalTokens", 0), usage.get("maxTokens") or 1

    def slash_commands(self) -> list[str]:
        init = self.init_data or {}
        cmds = init.get("slash_commands") or init.get("commands") or []
        return [c if isinstance(c, str) else c.get("name", c.get("value", "?")) for c in cmds]

    @classmethod
    def resume_hint(cls, cwd: str, session_id: str) -> str:
        return f"cd {cwd} && claude --resume {session_id}"

    @staticmethod
    def recent_sessions() -> list[tuple[str, str]]:
        base = os.path.expanduser("~/.claude/projects")
        results = []
        try:
            for f in sorted(glob.glob(f"{base}/**/*.jsonl", recursive=True),
                            key=os.path.getmtime, reverse=True)[:20]:
                sid = os.path.basename(f).removesuffix(".jsonl")
                proj = os.path.dirname(f).removeprefix(base + "/")
                results.append((sid, proj))
        except Exception:
            pass
        return results
