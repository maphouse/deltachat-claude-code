"""Local control socket: lets a process running as the bot's own Unix user list
the bot's chats and dispatch a turn into one of them (the coordinator pattern).

Protocol: one JSON request line per connection, answered by JSON lines.
  {"op": "chats"}                          → {"ok": true, "chats": [...]}
  {"op": "dispatch", "chat": "...", "prompt": "...", "from": "coordinator",
   "wait": true}                           → zero or more {"queued": n} lines,
                                             then {"ok": true, "text": "..."}
                                             or {"ok": false, "error": "..."}
The socket is a filesystem Unix socket with mode 600: only the bot's user can
connect. There is no network listener.
"""
import json
import logging
import os
import socket
import threading
from collections import deque
from pathlib import Path

from . import store

log = logging.getLogger("agentbot.ipc")

SOCKET_NAME = "agentbot.sock"
STATE_FILE = Path.home() / ".local" / "state" / "agentbot" / "bot-dir"
DISPATCH_TIMEOUT_S = 6 * 3600


class Job:
    """One dispatched turn. Collects the turn's assistant text; `done` fires
    when the turn's result event arrives (or the session dies)."""

    def __init__(self, chat_id: int, prompt: str, label: str):
        self.chat_id = chat_id
        self.prompt = prompt
        self.label = label
        self.done = threading.Event()
        self.started = False
        self.starting = False   # being handed to the session right now
        self.error: str | None = None
        self._texts: list[str] = []   # text since the last tool call
        self.artifacts: list[str] = []

    def add_text(self, text: str):
        self._texts.append(text)

    def tool_called(self):
        self._texts = []

    @property
    def text(self) -> str:
        parts = list(self._texts)
        parts += [f"[artifact sent to the chat]\n{a}" for a in self.artifacts]
        return "\n\n".join(p for p in parts if p.strip())

    def fail(self, error: str):
        if not self.done.is_set():
            self.error = error
            self.done.set()


class Dispatcher:
    """Turn bookkeeping per chat. Every message handed to a session appends its
    owner (None for the human, a Job for a dispatch) to `owners`. Claude Code
    folds a message sent mid-turn into the running turn and emits one result for
    both, so a result event closes everything sent before it. Dispatches wait in
    a per-chat FIFO `queue` until the chat has no turn in flight, so a Job is
    always the first owner of its turn."""

    def __init__(self, bot):
        self.bot = bot
        self.lock = threading.RLock()
        self.owners: dict[int, deque] = {}
        self.queue: dict[int, deque] = {}

    # -- hooks called by the bot ------------------------------------------
    def turn_started(self, chat_id: int, job: Job | None = None):
        with self.lock:
            self.owners.setdefault(chat_id, deque()).append(job)

    def on_event(self, chat_id: int, event: dict, artifacts: list[str]):
        etype = event.get("type")
        with self.lock:
            owners = self.owners.get(chat_id)
            head = owners[0] if owners else None
            if etype == "assistant" and isinstance(head, Job):
                for block in event.get("message", {}).get("content", []):
                    if block.get("type") == "text" and block.get("text", "").strip():
                        head.add_text(block["text"].strip())
                    elif block.get("type") == "tool_use":
                        head.tool_called()
                head.artifacts += artifacts
            elif etype == "result":
                for finished in self.owners.pop(chat_id, ()):
                    if isinstance(finished, Job):
                        if event.get("is_error") and not finished.text:
                            finished.error = event.get("result") or "turn ended with an error"
                        finished.done.set()
        if etype == "result":
            self._start_next(chat_id)

    def session_reset(self, chat_id: int):
        """A new session process took over the chat: turns in flight are gone
        (except a dispatch that is being handed to that very session)."""
        with self.lock:
            keep = deque()
            for owner in self.owners.pop(chat_id, deque()):
                if isinstance(owner, Job) and owner.starting:
                    keep.append(owner)
                elif isinstance(owner, Job):
                    owner.fail("the chat's session ended or restarted before the turn finished")
            if keep:
                self.owners[chat_id] = keep

    # -- state ------------------------------------------------------------
    def busy(self, chat_id: int) -> bool:
        """A turn is in flight. Turns of a session that has died never get a
        result, so they're dropped here rather than blocking the chat."""
        with self.lock:
            owners = self.owners.get(chat_id)
            if not owners:
                return False
            if any(isinstance(o, Job) and o.starting for o in owners):
                return True
            if self.bot.session_manager.get(chat_id) is None:
                self.session_reset(chat_id)
                return bool(self.owners.get(chat_id))
            return True

    def queued(self, chat_id: int) -> int:
        with self.lock:
            return len(self.queue.get(chat_id, ()))

    # -- dispatch ---------------------------------------------------------
    def submit(self, job: Job) -> int:
        """Run the job now if the chat is idle, else queue it. Returns how many
        jobs are ahead of it (0 = started)."""
        with self.lock:
            q = self.queue.setdefault(job.chat_id, deque())
            q.append(job)
            ahead = len(q) - 1 + (1 if self.busy(job.chat_id) else 0)
        if not ahead:
            self._start_next(job.chat_id)
        return ahead

    def _start_next(self, chat_id: int):
        while True:
            with self.lock:
                if self.busy(chat_id):
                    return
                q = self.queue.get(chat_id)
                job = None
                while q and job is None:
                    job = q.popleft()
                    if job.done.is_set():
                        job = None
                if job is None:
                    return
                job.started = job.starting = True
                # owner recorded before the turn is sent, so its result can't
                # race past the bookkeeping
                self.turn_started(chat_id, job)
            # handed over without the lock: starting a session can take seconds
            try:
                ok, err = self.bot.deliver_dispatch(job), "could not start the chat's session"
            except Exception as e:
                log.exception("dispatch into chat %d failed", chat_id)
                ok, err = False, str(e)
            with self.lock:
                job.starting = False
                if ok:
                    return
                owners = self.owners.get(chat_id)
                if owners and job in owners:
                    owners.remove(job)
                job.fail(err)

    def check_alive(self, job: Job):
        """Fail a running job whose session process has gone away."""
        if job.started and not job.starting and not job.done.is_set() \
                and self.bot.session_manager.get(job.chat_id) is None:
            self.busy(job.chat_id)   # drops the dead session's turns, failing the job
            job.fail("the chat's session ended before the turn finished")
            self._start_next(job.chat_id)


def resolve_chat(chats: list[dict], ref: str) -> tuple[dict | None, str | None]:
    """Name (case-insensitive), then chat id, then cwd. Several matches: the one
    whose chat still exists, if exactly one; otherwise an error listing them
    (archiving happens in the owner's client, which the bot can't see)."""
    ref = ref.strip()
    norm = os.path.realpath(os.path.expanduser(ref)) if ref else ref
    tries = [
        [c for c in chats if (c.get("name") or "").lower() == ref.lower()],
        [c for c in chats if ref.isdigit() and c["chat_id"] == int(ref)],
        [c for c in chats if os.path.realpath(c["cwd"]) == norm],
    ]
    for found in tries:
        if not found:
            continue
        if len(found) == 1:
            return found[0], None
        active = [c for c in found if not c.get("gone")]
        if len(active) == 1:
            return active[0], None
        listing = "\n".join(f"  {c['chat_id']}  {c.get('name') or '-'}  {c['cwd']}"
                            f"  last used {(c.get('last_used') or '')[:10]}" for c in found)
        return None, f"'{ref}' matches several chats; use a chat id:\n{listing}"
    return None, f"no chat matches '{ref}' (name, chat id or directory)"


def db_chats() -> list[dict]:
    """Every bound chat from the database (status fields left unknown)."""
    conn = store._connect()
    rows = conn.execute(
        "SELECT b.chat_id, b.name, b.cwd, b.last_used, b.session_id, x.prompt "
        "FROM bindings b LEFT JOIN chat_context x ON x.chat_id = b.chat_id "
        "ORDER BY b.last_used DESC").fetchall()
    conn.close()
    return [{"chat_id": r[0], "name": r[1], "cwd": r[2], "last_used": r[3],
             "session_id": r[4], "prompt": r[5]} for r in rows]


class Server:
    def __init__(self, bot, bot_dir: Path):
        self.bot = bot
        self.path = bot_dir / SOCKET_NAME
        self.dispatcher = Dispatcher(bot)

    def start(self):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        sock.listen(8)
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(str(self.path.parent) + "\n")
        except OSError:
            log.warning("could not write %s", STATE_FILE)
        threading.Thread(target=self._accept_loop, args=(sock,), daemon=True,
                         name="ipc").start()
        log.info("control socket at %s", self.path)

    def _accept_loop(self, sock):
        while True:
            conn, _ = sock.accept()
            threading.Thread(target=self._serve, args=(conn,), daemon=True,
                             name="ipc-conn").start()

    def _serve(self, conn):
        with conn, conn.makefile("rwb") as f:
            def send(obj):
                f.write((json.dumps(obj) + "\n").encode())
                f.flush()
            try:
                req = json.loads(f.readline() or b"{}")
                op = req.get("op")
                if op == "chats":
                    send({"ok": True, "chats": self.chats()})
                elif op == "dispatch":
                    self._dispatch(req, send)
                else:
                    send({"ok": False, "error": f"unknown op {op!r}"})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                log.exception("control request failed")
                try:
                    send({"ok": False, "error": str(e)})
                except OSError:
                    pass

    def chats(self) -> list[dict]:
        live = self.bot.session_manager.all_live()
        out = []
        for c in db_chats():
            cid = c["chat_id"]
            c["live"] = cid in live
            c["busy"] = self.dispatcher.busy(cid)
            c["queued"] = self.dispatcher.queued(cid)
            c["gone"] = self.bot.chat_gone(cid)
            out.append(c)
        return out

    def _dispatch(self, req: dict, send):
        prompt = (req.get("prompt") or "").strip()
        if not prompt:
            return send({"ok": False, "error": "empty prompt"})
        chat, err = resolve_chat(self.chats(), str(req.get("chat", "")))
        if err:
            return send({"ok": False, "error": err})
        if chat.get("gone"):
            return send({"ok": False, "error": f"chat {chat['chat_id']} no longer exists"})
        job = Job(chat["chat_id"], prompt, (req.get("from") or "coordinator").strip())
        ahead = self.dispatcher.submit(job)
        if ahead:
            send({"queued": ahead, "chat_id": job.chat_id, "name": chat.get("name")})
        if not req.get("wait", True):
            return send({"ok": True, "queued": ahead, "chat_id": job.chat_id})
        waited = 0
        while not job.done.wait(5):
            waited += 5
            self.dispatcher.check_alive(job)
            if waited >= DISPATCH_TIMEOUT_S:
                job.fail("timed out waiting for the turn")
        if job.error:
            send({"ok": False, "error": job.error, "text": job.text,
                  "chat_id": job.chat_id})
        else:
            send({"ok": True, "text": job.text, "chat_id": job.chat_id})
