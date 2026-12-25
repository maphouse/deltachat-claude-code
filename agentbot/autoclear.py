"""Auto-clear idle chats, keeping a transcript. OPTIONAL: off unless config.toml sets
`autoclear_idle_hours` above 0 (the default is 0).

A chat whose Claude session has had no activity for `autoclear_idle_hours` gets its session saved as markdown under `transcript_dir` (default
~/.local/share/agentbot/transcripts/, outside every project repo, so transcripts are
never committed), in a folder mirroring the session's cwd relative to the home dir
(`_home` for ~ itself). Then the chat is rotated to a fresh session id, the same as
/clear but without starting a process: the next message starts it.

Nothing is posted when that happens (no notifications at odd hours). The chat's next
turn gets a one-line notice in the chat and a hint at the top of the prompt saying where
the transcript is, for Claude to read only if it needs the earlier context.

Never touched: chats with a turn in flight, queued dispatches or a scheduled
rate-limit continue, non-Claude backends, and sessions with nothing to save.
"""
import glob
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import store

log = logging.getLogger("agentbot.autoclear")

SWEEP_S = 600
NOTE_KEY = "autoclear_note:{}"
TOOL_INPUT_MAX = 400


def session_file(session_id: str) -> Path | None:
    hits = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl"))
    return Path(hits[0]) if hits else None


def transcript_root(config) -> Path:
    return Path(os.path.expanduser(config.get("transcript_dir")
                                   or "~/.local/share/agentbot/transcripts"))


def transcript_folder(config, cwd: str) -> Path:
    """<root>/<cwd relative to ~>, `_home` for ~ itself, `_abs/<path>` outside it."""
    home, cwd = Path.home().resolve(), Path(cwd).resolve()
    try:
        rel = cwd.relative_to(home)
        sub = Path("_home") if str(rel) == "." else rel
    except ValueError:
        sub = Path("_abs") / cwd.relative_to(cwd.anchor)
    return transcript_root(config) / sub


def _tz(config):
    try:
        return ZoneInfo(config["timezone"]) if config.get("timezone") else None
    except Exception:
        return None


def _when(ts: str | None, tz) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
    except ValueError:
        return None


def _tool_line(block) -> str:
    name, inp = block.get("name", "?"), block.get("input") or {}
    if name == "Bash" and inp.get("command"):
        detail = inp["command"]
    elif inp.get("file_path"):
        detail = inp["file_path"]
    elif inp.get("pattern"):
        detail = inp["pattern"]
    else:
        detail = json.dumps(inp, ensure_ascii=False)
    detail = detail if len(detail) <= TOOL_INPUT_MAX else detail[:TOOL_INPUT_MAX] + " …"
    return f"- 🔧 **{name}**: `{detail.replace('`', 'ˋ')}`" if "\n" not in detail else \
        f"- 🔧 **{name}**:\n\n  ```\n  " + detail.replace("\n", "\n  ") + "\n  ```"


def render(path: Path, meta: dict, tz=None) -> tuple[str, int]:
    """Markdown transcript of a session .jsonl: user turns, Claude's text and thinking,
    and one line per tool call (tool results are left out, they're the bulk).
    Returns (markdown, number of user turns)."""
    out, turns, first, last, prev = [], 0, None, None, None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = obj.get("type")
            if kind not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta"):
                continue
            when = _when(obj.get("timestamp"), tz)
            first, last = first or when, when or last
            content = obj.get("message", {}).get("content", "")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            parts = []
            for b in blocks:
                t = b.get("type")
                if t == "text" and b.get("text", "").strip():
                    txt = b["text"].strip()
                    if kind == "user" and txt.startswith(("<command-", "<local-command", "<system-reminder")):
                        continue
                    parts.append(txt)
                elif t == "thinking" and b.get("thinking", "").strip():
                    parts.append("> 💭 " + b["thinking"].strip().replace("\n", "\n> "))
                elif t == "tool_use":
                    parts.append(_tool_line(b))
            if not parts:
                continue
            stamp = f" · {when:%Y-%m-%d %H:%M}" if when else ""
            if kind == "user":
                turns += 1
                out.append(f"## 🧑 User{stamp}\n\n" + "\n\n".join(parts))
            elif prev == "assistant":   # one heading per run of Claude events
                out[-1] += "\n\n" + "\n\n".join(parts)
            else:
                out.append(f"### 🤖 Claude{stamp}\n\n" + "\n\n".join(parts))
            prev = kind
    head = [f"{k}: {v}" for k, v in meta.items() if v]
    if first:
        head.append(f"started: {first.isoformat(timespec='minutes')}")
    if last:
        head.append(f"last_activity: {last.isoformat(timespec='minutes')}")
    return "---\n" + "\n".join(head) + "\n---\n\n" + "\n\n".join(out) + "\n", turns


def _slug(s: str) -> str:
    return re.sub(r"[^\w.-]+", "-", s or "").strip("-")[:60] or "chat"


def save_transcript(config, binding: dict, chat_name: str, path: Path) -> Path | None:
    tz = _tz(config)
    meta = {"chat": chat_name, "chat_id": binding["chat_id"], "session_id": binding["session_id"],
            "cwd": binding["cwd"], "model": binding.get("model") or "",
            "resume": f"cd {binding['cwd']} && claude --resume {binding['session_id']}"}
    md, turns = render(path, meta, tz)
    if not turns:
        return None
    mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).astimezone(tz)
    folder = transcript_folder(config, binding["cwd"])
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{mtime:%Y-%m-%d %H%M} {_slug(chat_name)} {binding['session_id'][:8]}.md"
    out.write_text(md, encoding="utf-8")
    return out


def idle_seconds(binding: dict, path: Path) -> float:
    last = path.stat().st_mtime
    try:
        last = max(last, datetime.fromisoformat(binding["last_used"]).timestamp())
    except (KeyError, TypeError, ValueError):
        pass
    return time.time() - last


def sweep(bot) -> list[int]:
    """One pass over every binding; returns the chat ids cleared."""
    hours = float(bot.config.get("autoclear_idle_hours") or 0)
    if hours <= 0:
        return []
    cleared = []
    for b in store.all_bindings():
        cid = b["chat_id"]
        try:
            if b.get("backend") not in (None, "", "claude"):
                continue
            path = session_file(b["session_id"])
            if not path or idle_seconds(b, path) < hours * 3600:
                continue
            with bot.dispatcher.lock:   # a message arriving now waits for us
                if (bot.dispatcher.busy(cid) or bot.dispatcher.queued(cid)
                        or cid in bot._continue_timers):
                    continue
                current = store.get_binding(cid)
                if not current or current["session_id"] != b["session_id"]:
                    continue   # cleared or replaced since we listed it
                try:
                    chat_name = bot.account.get_chat_by_id(cid).get_basic_snapshot().name
                except Exception:
                    chat_name = b.get("name") or str(cid)
                saved = save_transcript(bot.config, current, chat_name, path)
                if saved is None:
                    continue   # nothing to keep (no user turns): leave it be
                bot.session_manager.remove(cid)
                new_id = str(uuid.uuid4())
                store.set_binding(cid, new_id, current["cwd"], current.get("model"),
                                  current.get("permission_mode") or bot.config["default_permission_mode"],
                                  effort=current.get("effort"), name=current.get("name"))
                store.set_setting(NOTE_KEY.format(cid), json.dumps(
                    {"path": str(saved), "hours": hours, "previous": current["session_id"]}))
            log.info("auto-cleared chat %d after %.0f h idle; transcript %s", cid, hours, saved)
            try:
                bot.update_chat_description(bot.account.get_chat_by_id(cid), new_id, current["cwd"])
            except Exception:
                log.debug("chat description not updated for %d", cid, exc_info=True)
            cleared.append(cid)
        except Exception:
            log.exception("auto-clear failed for chat %d", cid)
    return cleared


def take_note(chat_id: int) -> tuple[str, str] | None:
    """(chat notice, prompt hint) once, for the first turn after an auto-clear."""
    raw = store.get_setting(NOTE_KEY.format(chat_id))
    if not raw:
        return None
    store.delete_setting(NOTE_KEY.format(chat_id))
    n = json.loads(raw)
    home = os.path.expanduser("~")
    shown = n["path"].replace(home, "~", 1)
    notice = f"🧹 fresh context: this chat sat idle {n['hours']:g} h, so its session was cleared. Transcript: {shown}"
    hint = (f"[agentbot: this chat's previous session ({n['previous']}) was cleared after "
            f"{n['hours']:g} h idle. Its transcript is at {n['path']}; read it only if you "
            f"need earlier context.]")
    return notice, hint


def start(bot):
    def loop():
        while True:
            time.sleep(SWEEP_S)
            try:
                sweep(bot)
            except Exception:
                log.exception("auto-clear sweep failed")
    threading.Thread(target=loop, daemon=True, name="autoclear").start()
