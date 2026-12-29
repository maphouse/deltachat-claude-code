import base64
import hashlib
import logging
import os
import re
import shutil
import sys
import threading
import tomllib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from deltachat_rpc_client import Client, DeltaChat, Rpc, events
from deltachat_rpc_client.const import ChatType, SpecialContactId
from deltachat_rpc_client.events import EventType

from . import annotate, autoclear, backends, commands, ipc, store

# The RPC server may emit event types newer than the Python client knows about
# (e.g. IncomingWebxdcNotify). Patch the event loop to skip unknown types
# instead of crashing.
_original_process_events = Client._process_events

def _safe_process_events(self, until_func=None, until_event=False):
    if until_func is None:
        until_func = lambda e: False
    while True:
        event = self.account.wait_for_event()
        try:
            event["kind"] = EventType(event.kind)
        except ValueError:
            continue
        event["account"] = self.account
        self._on_event(event)
        if event.kind == EventType.INCOMING_MSG:
            self._process_messages()
        if until_func(event):
            return event
        if event.kind == until_event:
            return event

Client._process_events = _safe_process_events
from .render import ChatRenderer, parse_verbosity
from .backends import AgentSession
from .session import SessionManager
from .transcribe import transcribe, NOT_INSTALLED

BOT_DIR = Path.cwd()
ACCOUNTS_DIR = str(BOT_DIR / "accounts")


def _find_rpc_server() -> str:
    found = shutil.which("deltachat-rpc-server")
    if found:
        return found
    import sys
    venv_candidate = Path(sys.executable).parent / "deltachat-rpc-server"
    if venv_candidate.is_file():
        return str(venv_candidate)
    return "deltachat-rpc-server"


RPC_SERVER_PATH = _find_rpc_server()


def _key_fingerprint(contact) -> str | None:
    """OpenPGP v4 fingerprint of a contact's public key, or None for an
    address-only contact. The RPC API exposes the key (in the vCard) but not
    its fingerprint, so hash the primary key packet: SHA-1 over 0x99, a
    two-byte length, and the packet body (RFC 4880 §12.2)."""
    vcard = contact.make_vcard().replace("\r\n ", "")  # unfold lines
    m = re.search(r"^KEY:data:application/pgp-keys;base64\\?,(\S+)", vcard, re.M)
    if not m:
        return None
    key = base64.b64decode(m.group(1))
    if not key[0] & 0x40:  # rPGP writes new-format packet headers only
        return None
    if key[1] < 192:
        n, off = key[1], 2
    elif key[1] < 224:
        n, off = ((key[1] - 192) << 8) + key[2] + 192, 3
    else:
        n, off = int.from_bytes(key[2:6]), 6
    body = key[off:off + n]
    if body[:1] != b"\x04":
        return None
    return hashlib.sha1(b"\x99" + n.to_bytes(2) + body).hexdigest().upper()

def _claimed_owners() -> set[str]:
    """Fingerprints that claimed the bot through its invite link."""
    return {fp for fp in (store.get_setting("owner_fingerprints") or "").split(",") if fp}


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("agentbot")


# A line of Claude's reply that is just <send>path</send> sends that file
SEND_TAG_RE = re.compile(r"^[ \t]*<send>\s*([^<\n]+?)\s*</send>[ \t]*\n?", re.MULTILINE)
SEND_FACT = ("To send the user a file from this machine (a screenshot, image, PDF, "
             "build artifact), put <send>path</send> on a line of its own in your reply; "
             "relative paths resolve against the working directory and the line is "
             "replaced by the file. Send only what the user asked for or clearly wants. "
             "The user can also fetch a file with /send <path>.")

SKILL_FACT = ("When the user corrects how you did a task that one of this directory's "
              "skills (.claude/skills/) covers, update that skill rather than saving a "
              "memory, so each lesson lives in one place. The user's /learn command turns "
              "a session's work, plus related memory entries, into such a skill.")

RESET_TIME_RE = re.compile(
    r"resets?\s+(\d{1,2}:\d{2}\s*(?:am|pm))\s*\(UTC\)",
    re.IGNORECASE,
)


# The agentbot-wide system prompt every session gets. config.toml's `preamble_extra`
# is appended to it (the usual way to add install-specific text); `preamble`
# replaces it outright. Chat name/sharing facts and the chat prompt come after.
DEFAULT_PREAMBLE = """\
You are being used through agentbot: the user talks to you over Delta Chat (an \
encrypted messenger), often from a phone. Each of your text replies is sent as a \
chat message, so keep them concise; light markdown is fine but avoid wide tables \
and long code dumps unless asked.
Prefer an <artifact> over a long chat message: whenever a reply would be elaborate \
(a markdown table, options or trade-offs for the user to choose between, a plan or \
draft to review, anything longer than a few short paragraphs), put that part in an \
artifact and keep the chat text to a line or two. Short answers stay in chat.
Files the user sends are saved under .agentbot-inbox/ in the working directory and \
appear as [attached: <path>]; voice memos arrive already transcribed.
The user may reset this conversation with /clear; anything that should outlive it \
belongs in files (e.g. the project's CLAUDE.md)."""


class AgentBot:
    def __init__(self):
        self.bot_dir = BOT_DIR
        self.account = None
        self.config = self._load_config()
        store.init_db()
        store.DEFAULT_VERBOSE = parse_verbosity(self.config["verbose_tools"])
        self.config["admin_fingerprints"] |= _claimed_owners()
        self.session_manager = SessionManager(
            max_live=self.config["max_live_sessions"],
            idle_timeout_min=self.config["idle_timeout_min"],
        )
        self._renderers: dict[int, ChatRenderer] = {}
        # exact model id per chat, as last reported by its session
        self.chat_models: dict[int, str] = {}
        saved = store.get_setting("continue_after_reset")
        self.continue_after_reset = (saved == "1") if saved is not None else self.config.get("continue_after_reset", False)
        self._continue_timers: dict[int, threading.Timer] = {}
        self._rate_limited_chats: set[int] = set()
        # chat -> review whose notes Claude saw last; a bare <revision> goes there
        self._active_review: dict[int, int] = {}
        # contact id -> key fingerprint; fixed for a contact's lifetime
        self._fingerprints: dict[int, str | None] = {}
        # local control socket: `agentbot chats` / `agentbot dispatch`
        self.ipc = ipc.Server(self, BOT_DIR)
        self.dispatcher = self.ipc.dispatcher

    def _load_config(self) -> dict:
        try:
            with open(BOT_DIR / "config.toml", "rb") as f:
                cfg = tomllib.load(f)
        except FileNotFoundError:
            raise SystemExit(f"no config.toml in {BOT_DIR} — run "
                             "deltachat-claude-code-provision here first")
        home = os.path.expanduser("~")
        for key, value in {"allowed_roots": [home], "default_cwd": home,
                           "default_permission_mode": "bypassPermissions",
                           "max_live_sessions": 3, "idle_timeout_min": 30,
                           "verbose_tools": True, "autoclear_idle_hours": 0}.items():
            cfg.setdefault(key, value)
        # an empty default_model means "don't pass --model at all", letting the
        # cwd's .claude/settings*.json decide; None is how that travels
        cfg["default_model"] = cfg.get("default_model") or None
        cfg.setdefault("preamble", DEFAULT_PREAMBLE)
        if cfg.get("preamble_extra", "").strip():
            cfg["preamble"] = cfg["preamble"].rstrip() + "\n" + cfg["preamble_extra"].strip()
        cfg["admin_fingerprints"] = {fp.replace(" ", "").upper()
                                     for fp in cfg.get("admin_fingerprints", [])}
        if "admin_addresses" in cfg:
            log.warning("admin_addresses is no longer used; owners are admin_fingerprints only")
        return cfg

    def _is_owner(self, contact) -> bool:
        """An owner is a key-contact whose key fingerprint is in
        admin_fingerprints. Delta Chat keys contacts by fingerprint, so one
        person is one contact whichever relays they send through; address-only
        contacts (no key) never qualify."""
        if contact.id not in self._fingerprints:
            self._fingerprints[contact.id] = _key_fingerprint(contact)
        return self._fingerprints[contact.id] in self.config["admin_fingerprints"]

    @staticmethod
    def _is_group(chat) -> bool:
        """Any chat but a 1:1 — the chats where more than one person may speak."""
        return chat.get_basic_snapshot().chat_type != ChatType.SINGLE

    def get_renderer(self, chat_id: int) -> ChatRenderer | None:
        return self._renderers.get(chat_id)

    def spawn_session(self, chat_id: int, session_id: str, cwd: str,
                      resume: bool = False) -> AgentSession | None:
        binding = store.get_binding(chat_id)
        model = binding.get("model", self.config["default_model"]) if binding else self.config["default_model"]
        perm = binding.get("permission_mode", self.config["default_permission_mode"]) if binding else self.config["default_permission_mode"]
        effort = binding.get("effort") if binding else None
        system_prompt = self.system_prompt(chat_id)

        renderer = self._renderers.get(chat_id)
        if not renderer:
            return None

        # A resumed process is on probation until _resume_session() confirms it:
        # a failed --resume still emits an is_error result before exiting, which
        # would otherwise close the turn about to go to the fresh session.
        gate = {"open": not resume}

        def on_event(event):
            etype = event.get("type")
            if not gate["open"]:
                log.info("dropping %s event from unconfirmed resume of %s",
                         etype, session_id[:8])
                return
            if etype == "assistant":
                self._post_revisions(chat_id, event)
            sends = self._extract_sends(event) if etype == "assistant" else []
            artifacts = self._extract_artifacts(event) if etype == "assistant" else []
            if etype in ("assistant", "result", "user"):
                renderer.handle_event(event)
            for body in artifacts:
                self._send_artifact(chat_id, renderer, body)
            for path in sends:
                b = store.get_binding(chat_id)
                err = commands.send_file(renderer.chat, path, b["cwd"] if b else cwd, self)
                if err:
                    renderer.chat.send_text(f"⚠️ {err}")
            if etype == "result":
                self._record_result(chat_id, session_id, event)
                self._log_rate_limit_result(chat_id, event)
            if etype == "assistant":
                self._check_rate_limit(chat_id, event)
            if etype in ("assistant", "result"):
                self.dispatcher.on_event(chat_id, event, artifacts)

        def on_model(resolved):
            if self.chat_models.get(chat_id) == resolved:
                return
            self.chat_models[chat_id] = resolved
            b = store.get_binding(chat_id)
            if b:
                self.update_chat_description(self.account.get_chat_by_id(chat_id),
                                             b["session_id"], b["cwd"])

        # a new process: turns the old one had in flight will never finish
        self.dispatcher.session_reset(chat_id)
        session_cls = backends.get(binding.get("backend") if binding else None)
        session = session_cls(
            session_id=session_id, cwd=cwd, model=model,
            permission_mode=perm, effort=effort,
            resume=resume, on_event=on_event, system_prompt=system_prompt,
            on_model=on_model,
        )
        session._resume_gate = gate
        self.session_manager.register(chat_id, session)
        return session

    def _resume_session(self, chat_id: int, binding: dict) -> AgentSession | None:
        """Resume the chat's bound session; None (and nothing registered) if it
        can't be resumed, e.g. its transcript is gone or it was auto-cleared."""
        session = self.spawn_session(
            chat_id, binding["session_id"], binding["cwd"], resume=True,
        )
        if session and session.wait_ready(timeout=10.0):
            session._resume_gate["open"] = True
            return session
        log.warning("resume failed for session %s, starting fresh", binding["session_id"][:8])
        self.session_manager.remove(chat_id)
        return None

    def system_prompt(self, chat_id: int) -> str:
        """What goes in --append-system-prompt: the agentbot-wide preamble, a few
        facts about this chat, then the chat prompt. Layers on top of the cwd's
        CLAUDE.md, never replaces it."""
        binding = store.get_binding(chat_id)
        name = binding.get("name") if binding else None
        parts = [self.config["preamble"].strip(), SEND_FACT, annotate.ARTIFACT_FACT,
                 SKILL_FACT]
        facts = []
        if name:
            facts.append(f"This chat is named \"{name}\".")
        if store.is_shared(chat_id):
            facts.append("This chat is shared: messages may come from people other than "
                         "the owner.")
        if self._is_group(self.account.get_chat_by_id(chat_id)):
            facts.append("While anyone but owners is a member, each message starts with "
                         "[from: <name> (owner|guest)]; messages without it are from an "
                         "owner. The owner/guest status is verified by encryption key; the "
                         "name is chosen by the sender and may be spoofed.")
        if facts:
            parts.append(" ".join(facts))
        chat_prompt = store.get_chat_prompt(chat_id)
        if chat_prompt:
            parts.append("System prompt for this chat, set by its owner:\n" + chat_prompt)
        return "\n\n".join(parts)

    def update_chat_description(self, chat, session_id: str, cwd: str):
        desc = f"session: {session_id}\ncwd: {cwd}"
        if self.chat_models.get(chat.id):
            desc += f"\nmodel: {self.chat_models[chat.id]}"
        chat_prompt = store.get_chat_prompt(chat.id)
        if chat_prompt:
            desc = f"{chat_prompt}\n\n{desc}"
        try:
            chat._rpc.set_chat_description(chat.account.id, chat.id, desc)
        except Exception:
            log.debug("could not set chat description (1:1 chat?)", exc_info=True)

    def _record_result(self, chat_id: int, session_id: str, event: dict):
        store.record_usage(
            chat_id=chat_id,
            session_id=session_id,
            cost_usd=event.get("total_cost_usd"),
            input_tokens=event.get("usage", {}).get("input_tokens"),
            output_tokens=event.get("usage", {}).get("output_tokens"),
            cache_read=event.get("usage", {}).get("cache_read_input_tokens"),
            cache_creation=event.get("usage", {}).get("cache_creation_input_tokens"),
            num_turns=event.get("num_turns"),
            duration_ms=event.get("duration_ms"),
        )

    def _check_rate_limit(self, chat_id: int, event: dict):
        for block in event.get("message", {}).get("content", []):
            if block.get("type") != "text":
                continue
            m = RESET_TIME_RE.search(block.get("text", ""))
            if m:
                self._rate_limited_chats.add(chat_id)
                if self.continue_after_reset:
                    self._schedule_continue(chat_id, m.group(1))
                return

    def _post_revisions(self, chat_id: int, event: dict):
        """Move <revision> blocks out of Claude's reply and into their review
        apps, leaving a one-line pointer in the chat text."""
        for block in event.get("message", {}).get("content", []):
            if block.get("type") != "text" or "<revision" not in block.get("text", ""):
                continue
            text, found = annotate.extract_revisions(block["text"],
                                                   self._active_review.get(chat_id))
            for i, (rid, revised) in enumerate(found):
                rv = store.get_review(rid)
                if rv and rv["chat_id"] == chat_id:
                    try:
                        v = annotate.post_revision(self.account, rv, revised)
                        note = f"📝 posted v{v} to annotation #{rid}"
                    except Exception:
                        log.exception("posting revision to review %d failed", rid)
                        note = revised
                else:
                    note = revised
                text = text.replace(f"\x00{i}\x00", note)
            block["text"] = text

    @staticmethod
    def _extract_artifacts(event: dict) -> list[str]:
        """Strip <artifact> blocks from Claude's reply; returns their bodies."""
        bodies = []
        for block in event.get("message", {}).get("content", []):
            if block.get("type") != "text" or "<artifact" not in block.get("text", ""):
                continue
            block["text"], found = annotate.extract_artifacts(block["text"])
            bodies += found
        return bodies

    def _send_artifact(self, chat_id: int, renderer, body: str):
        """Send an artifact as an annotation app; a bare <revision> then targets it."""
        b = store.get_binding(chat_id)
        try:
            renderer._flush_buffer()
            rid = annotate.start(renderer.chat, body, b["session_id"] if b else None)
            self._active_review[chat_id] = rid
        except Exception:
            log.exception("sending artifact failed in chat %d", chat_id)
            renderer.chat.send_text(body)

    @staticmethod
    def _extract_sends(event: dict) -> list[str]:
        """Strip <send>path</send> lines from Claude's reply; returns the paths
        for sending once the text has gone out."""
        paths = []
        for block in event.get("message", {}).get("content", []):
            if block.get("type") != "text" or "<send>" not in block.get("text", ""):
                continue
            block["text"] = SEND_TAG_RE.sub(lambda m: paths.append(m.group(1)) or "",
                                            block["text"])
        return paths

    def _log_rate_limit_result(self, chat_id: int, event: dict):
        if chat_id not in self._rate_limited_chats:
            return
        self._rate_limited_chats.discard(chat_id)
        log.info("rate-limited result event for chat %d: %s", chat_id,
                 {k: v for k, v in event.items() if k != "message"})

    def _schedule_continue(self, chat_id: int, reset_time_str: str):
        self._cancel_continue(chat_id)
        now = datetime.now(timezone.utc)
        time_str = reset_time_str.strip().lower().replace(" ", "")
        for fmt in ("%I:%M%p", "%H:%M"):
            try:
                parsed = datetime.strptime(time_str, fmt)
                break
            except ValueError:
                continue
        else:
            log.warning("could not parse reset time: %s", reset_time_str)
            return
        reset = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
        if reset <= now:
            reset += timedelta(days=1)
        delay = (reset - now).total_seconds() + 60
        log.info("auto-continue for chat %d in %.0fs (reset %s UTC)",
                 chat_id, delay, reset.strftime("%H:%M"))
        timer = threading.Timer(delay, self._do_continue, args=(chat_id,))
        timer.daemon = True
        timer.start()
        self._continue_timers[chat_id] = timer
        renderer = self._renderers.get(chat_id)
        if renderer:
            renderer._send_text(
                f"⏰ will auto-continue at {reset.strftime('%H:%M')} UTC + 1 min"
            )

    def _do_continue(self, chat_id: int):
        self._continue_timers.pop(chat_id, None)
        log.info("auto-continuing chat %d after rate limit reset", chat_id)
        renderer = self._renderers.get(chat_id)
        if not renderer:
            log.warning("auto-continue: no renderer for chat %d", chat_id)
            return
        session = self.session_manager.get(chat_id)
        if not session:
            session = self._ensure_session(chat_id, renderer.chat)
        if session and session.alive:
            renderer._send_text("⏰ auto-continuing after rate limit reset")
            self.dispatcher.turn_started(chat_id)
            session.send_user("continue where you left off")
        else:
            renderer._send_text("⏰ auto-continue failed — session not available")

    def _cancel_continue(self, chat_id: int):
        timer = self._continue_timers.pop(chat_id, None)
        if timer:
            timer.cancel()

    def _ensure_session(self, chat_id: int, chat) -> AgentSession | None:
        session = self.session_manager.get(chat_id)
        if session:
            store.touch_binding(chat_id)
            return session

        binding = store.get_binding(chat_id)
        if binding:
            session = self._resume_session(chat_id, binding)
            if session:
                return session

        cwd = binding["cwd"] if binding else self.config["default_cwd"]
        session_id = str(uuid.uuid4())
        had_binding = binding is not None
        if binding:
            store.set_binding(chat_id, session_id, cwd, binding.get("model"),
                              binding.get("permission_mode") or self.config["default_permission_mode"],
                              effort=binding.get("effort"), name=binding.get("name"))
        else:
            store.set_binding(chat_id, session_id, cwd,
                              self.config["default_model"],
                              self.config["default_permission_mode"])
        if not had_binding:
            self.update_chat_description(chat, session_id, cwd)
        return self.spawn_session(chat_id, session_id, cwd)

    def _ensure_renderer(self, chat_id: int, chat) -> ChatRenderer:
        renderer = self._renderers.get(chat_id)
        if not renderer:
            binding = store.get_binding(chat_id)
            default = parse_verbosity(self.config["verbose_tools"])
            stored = binding.get("verbose") if binding else None
            renderer = ChatRenderer(chat, verbose=default if stored is None else stored)
            self._renderers[chat_id] = renderer
        return renderer

    def _guest_allowed(self, chat) -> bool:
        """A non-owner may use the bot only in a chat an owner has shared, and
        only while at least one owner is still a member of it."""
        if not store.is_shared(chat.id):
            return False
        return any(self._is_owner(c) for c in chat.get_contacts())

    def handle_message(self, event):
        snapshot = event.message_snapshot
        sender_snap = snapshot.sender.get_snapshot()
        sender = sender_snap.address
        text = (snapshot.text or "").strip()
        chat = snapshot.chat
        chat_id = chat.id

        owner = self._is_owner(snapshot.sender)
        if not owner and not self._guest_allowed(chat):
            log.warning("ignoring %s (key %s) in chat %d (not an owner, chat not shared)",
                        sender, self._fingerprints.get(snapshot.sender.id), chat_id)
            return

        if not text and not snapshot.file:
            return

        self._cancel_continue(chat_id)

        log.info("message from %s in chat %d: %r", sender, chat_id, text[:100])

        renderer = self._ensure_renderer(chat_id, chat)
        renderer.set_inbound(snapshot.id)
        renderer.react_receipt()

        quote_obj = getattr(snapshot, "quote", None)
        quoted = quote_obj.text.strip() if quote_obj and getattr(quote_obj, "text", None) else None
        quoted_id = getattr(quote_obj, "message_id", None) if quote_obj else None

        if snapshot.file:
            text = self._handle_attachment(chat_id, snapshot, text)
            if not text:
                renderer.react_done()
                return

        parsed = commands.classify(text) if text else None
        if parsed:
            cmd, args = parsed
            result = commands.handle(cmd, args, chat_id, chat, self, owner=owner,
                                     quoted=quoted, quoted_id=quoted_id, sender=sender)
            if isinstance(result, commands.Deliver):
                text, quoted = str(result), None
            elif result is not None:
                if result:
                    chat.send_text(result)
                renderer.react_done()
                return

        # checked before the prefixes below push the "!" off the start
        if text.startswith("!"):
            renderer._show_bash_output = True

        if quoted and text:
            text = f"[replying to: \"{quoted}\"]\n{text}"

        if text and self._is_group(chat) and not self._all_owners(chat):
            role = "owner" if owner else "guest"
            text = f"[from: {sender_snap.display_name} ({role})]\n{text}"

        if text:
            self._deliver(chat_id, chat, text)

    def _deliver(self, chat_id: int, chat, text: str, dispatched: bool = False) -> bool:
        """Hand a user turn to the chat's session, starting or reviving it.
        `dispatched`: the dispatcher has already recorded the turn's owner."""
        renderer = self._ensure_renderer(chat_id, chat)
        session = self._ensure_session(chat_id, chat)
        if not session:
            chat.send_text("failed to start session — check logs")
            renderer.react_done(error=True)
            return False

        if not session.alive:
            self.session_manager.remove(chat_id)
            session = self._ensure_session(chat_id, chat)
            if not session or not session.alive:
                chat.send_text("session died — try /new or /clear")
                renderer.react_done(error=True)
                return False

        note = autoclear.take_note(chat_id)
        if note:   # first turn after an idle auto-clear: say so, and where the old context is
            chat.send_text(note[0])
            text = f"{note[1]}\n{text}"
        if not dispatched:
            self.dispatcher.turn_started(chat_id)
        session.send_user(text)
        return True

    def deliver_dispatch(self, job) -> bool:
        """Run a dispatched prompt in its chat as if the owner had typed it,
        behind a visible line saying where it came from."""
        chat = self.account.get_chat_by_id(job.chat_id)
        self._cancel_continue(job.chat_id)
        renderer = self._ensure_renderer(job.chat_id, chat)
        renderer._flush_buffer()
        msg = chat.send_text(f"↪ from {job.label}:\n{job.prompt}")
        renderer.set_inbound(msg.id)
        renderer.react_receipt()
        text = (f"[dispatched from {job.label}: the final text of your reply goes back "
                f"to it as the result]\n{job.prompt}")
        return self._deliver(job.chat_id, chat, text, dispatched=True)

    def chat_gone(self, chat_id: int) -> bool:
        """The chat no longer exists for the bot (deleted, or the bot was removed)."""
        try:
            chat = self.account.get_chat_by_id(chat_id)
            chat.get_basic_snapshot()
            return not chat.can_send()
        except Exception:
            return True

    def quoted_text(self, chat_id: int, msg_id: int | None, fallback: str | None) -> str | None:
        """The full text of a quoted message: the whole reply if it was one
        chunk of a split reply, else the message itself, else the quote."""
        if msg_id:
            renderer = self._renderers.get(chat_id)
            full = renderer.reply_text(msg_id) if renderer else None
            if full:
                return full
            try:
                from deltachat_rpc_client import Message
                text = Message(self.account, msg_id).get_snapshot().text
                if text and text.strip():
                    return text.strip()
            except Exception:
                log.debug("could not load quoted message %s", msg_id, exc_info=True)
        return fallback

    def _review_trusted(self, chat) -> bool:
        """Webxdc updates don't say who sent them, so notes are only taken from
        chats where anyone who could have sent them may use the bot: every
        member an owner, or a shared chat still holding an owner."""
        if store.is_shared(chat.id):
            return self._guest_allowed(chat)
        return self._all_owners(chat)

    def _all_owners(self, chat) -> bool:
        return all(c.id == SpecialContactId.SELF or self._is_owner(c)
                   for c in chat.get_contacts())

    def handle_webxdc_update(self, event):
        rv = store.get_review_by_msg(event.msg_id)
        if not rv:
            return
        batches = annotate.collect_notes(self.account, rv)
        if not batches:
            return
        chat = self.account.get_chat_by_id(rv["chat_id"])
        if not self._review_trusted(chat):
            log.warning("ignoring review notes in chat %d (untrusted members)", chat.id)
            return
        binding = store.get_binding(chat.id)
        same_session = binding and binding["session_id"] == rv["session_id"]
        for batch in batches:
            log.info("review #%d: %d notes in chat %d", rv["id"], len(batch["notes"]), chat.id)
            annotate.transcribe_voice(self.account, rv, batch)
            self._cancel_continue(chat.id)
            renderer = self._ensure_renderer(chat.id, chat)
            renderer.set_inbound(rv["msg_id"])
            renderer.react_receipt()
            self._active_review[chat.id] = rv["id"]
            text = annotate.format_notes(rv, batch, include_text=not same_session)
            if self._deliver(chat.id, chat, text):
                annotate.ack(self.account, rv, batch.get("id", ""))

    def _handle_attachment(self, chat_id: int, snapshot, text: str) -> str:
        src = Path(snapshot.file)
        # Voice memos are transcribed straight from Delta Chat's own copy (the blob):
        # Claude only ever sees the text, so a second copy in the inbox is dead weight.
        AUDIO_EXTS = {".ogg", ".mp3", ".wav", ".m4a", ".flac", ".opus", ".webm"}
        if src.suffix.lower() in AUDIO_EXTS:
            transcript = transcribe(src)
            if transcript and transcript != NOT_INSTALLED:
                log.info("transcribed voice memo: %s", transcript[:100])
                snapshot.chat.send_text(f"🎤 {transcript}")
                prefix = f"[voice memo transcription]\n{transcript}"
                return (prefix + "\n\n" + text) if text else prefix
            if transcript == NOT_INSTALLED:
                snapshot.chat.send_text(
                    "🎤 Can't transcribe voice memos yet — faster-whisper "
                    "isn't installed. On the bot's machine, run:\n"
                    f"  {sys.executable} -m pip install faster-whisper 'av<19'\n"
                    "then restart the bot. For now, please type your message."
                )
            else:
                snapshot.chat.send_text(
                    "🎤 Voice memo received but transcription failed. "
                    "Please type your message instead."
                )
            return text or ""

        binding = store.get_binding(chat_id)
        cwd = binding["cwd"] if binding else self.config["default_cwd"]
        inbox = Path(cwd) / ".agentbot-inbox"
        inbox.mkdir(exist_ok=True)
        dst = inbox / src.name
        counter = 1
        while dst.exists():
            dst = inbox / f"{src.stem}_{counter}{src.suffix}"
            counter += 1
        shutil.copy2(src, dst)
        log.info("saved attachment to %s", dst)
        suffix = f"\n[attached: {dst}]"
        return (text + suffix) if text else f"[attached: {dst}]"

    def handle_securejoin(self, event):
        """While the bot has no owner, the first person to join through its
        invite link claims it. The link is only ever printed to the operator
        (provisioning, the log), so holding it is the proof of ownership."""
        if event.progress != 1000 or self.config["admin_fingerprints"]:
            return
        contact = self.account.get_contact_by_id(event.contact_id)
        fp = _key_fingerprint(contact)
        if not fp:
            return
        claimed = _claimed_owners() | {fp}
        store.set_setting("owner_fingerprints", ",".join(sorted(claimed)))
        self.config["admin_fingerprints"] |= claimed
        self._fingerprints[contact.id] = fp
        log.info("owner claimed by %s (key %s)", contact.get_snapshot().address, fp)
        contact.create_chat().send_text(
            "You're this bot's owner now. Send any message to start a Claude Code "
            "session, or /help for commands.")

    def run(self):
        log.info("starting agentbot")
        with Rpc(accounts_dir=ACCOUNTS_DIR, rpc_server_path=RPC_SERVER_PATH) as rpc:
            dc = DeltaChat(rpc)
            accounts = dc.get_all_accounts()
            if not accounts:
                log.error("no accounts — run provision.py first")
                return
            account = accounts[0]
            log.info("running as %s", account.get_config("addr"))
            self.account = account
            autoclear.start(self)
            try:
                self.ipc.start()
            except OSError:
                log.exception("control socket unavailable; chats/dispatch disabled")
            if not self.config["admin_fingerprints"]:
                log.warning("no owner yet — the first person to open this invite "
                            "link in Delta Chat becomes the owner: %s",
                            account.get_qr_code())
            client = Client(
                account,
                hooks=[(self.handle_message, events.NewMessage(is_info=False)),
                       (self.handle_webxdc_update,
                        events.RawEvent(EventType.WEBXDC_STATUS_UPDATE)),
                       (self.handle_securejoin,
                        events.RawEvent(EventType.SECUREJOIN_INVITER_PROGRESS))],
            )
            client.run_forever()


def main():
    bot = AgentBot()
    bot.run()


if __name__ == "__main__":
    main()
