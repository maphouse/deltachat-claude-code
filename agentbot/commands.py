import glob
import logging
import os
import re
import socket
import uuid
from pathlib import Path

from PIL import Image

from . import store
from .avatar import BLACK, WHITE, color_for_path, make_avatar, random_color
from .session import control_ok

log = logging.getLogger("agentbot.commands")

SLASH_RE = re.compile(r"^/([a-z][a-z0-9-]*)(?:\s+([\s\S]+))?$", re.IGNORECASE)

BLOCKED = {"config", "keybindings", "keybindings-help", "update-config", "loop", "schedule"}


def classify(text: str) -> tuple[str, str] | None:
    text = text.strip()
    if not text.startswith("/"):
        return None
    m = SLASH_RE.match(text)
    if not m:
        return None
    return m.group(1).lower(), (m.group(2) or "").strip()


_CTX_COMMANDS = {"listen", "annotate", "commission", "share", "prompt", "system-prompt"}

# Commands a guest (non-owner in a shared chat) may run. Everything else in
# HANDLERS is owner-only; unknown /commands still pass through to Claude Code.
GUEST_COMMANDS = {"stop", "clear", "model", "effort", "verbose", "usage", "cost",
                  "help", "listen", "annotate", "avatar"}


def handle(cmd: str, args: str, chat_id: int, chat, bot, owner: bool = True,
           **ctx) -> str | None:
    handler = HANDLERS.get(cmd)
    if handler:
        if not owner and cmd not in GUEST_COMMANDS:
            return f"/{cmd} is owner-only"
        if cmd in _CTX_COMMANDS:
            return handler(args, chat_id, chat, bot, **ctx)
        return handler(args, chat_id, chat, bot)
    if cmd in BLOCKED:
        return f"/{cmd} requires a TTY — use `ssh {socket.gethostname()} -t 'claude'` instead."
    return None


def _cmd_new(args, chat_id, chat, bot):
    cwd = args or bot.config["default_cwd"]
    cwd = os.path.expanduser(cwd)
    if not _check_root(cwd, bot):
        return f"path not under allowed_roots: {cwd}"
    if not os.path.isdir(cwd):
        return f"directory not found: {cwd}"
    old = store.get_binding(chat_id)
    old_id = old["session_id"] if old else None
    bot.session_manager.remove(chat_id)
    session_id = str(uuid.uuid4())
    # the chat's model/effort/name outlive its sessions; set them before spawning
    store.set_binding(chat_id, session_id, cwd,
                      old.get("model") if old else bot.config["default_model"],
                      bot.config["default_permission_mode"],
                      effort=old.get("effort") if old else None,
                      name=old.get("name") if old else None)
    bot.spawn_session(chat_id, session_id, cwd)
    bot.update_chat_description(chat, session_id, cwd)
    msg = f"new session in {cwd}"
    if old_id:
        msg += f"\nprevious: {old_id}"
    return msg


def _cmd_clear(args, chat_id, chat, bot):
    binding = store.get_binding(chat_id)
    if not binding:
        return "no session bound to this chat"
    old_id = binding["session_id"]
    bot.session_manager.remove(chat_id)
    session_id = str(uuid.uuid4())
    cwd = binding["cwd"]
    store.set_binding(chat_id, session_id, cwd, binding.get("model", bot.config["default_model"]),
                      binding.get("permission_mode", bot.config["default_permission_mode"]),
                      effort=binding.get("effort"), name=binding.get("name"))
    bot.spawn_session(chat_id, session_id, cwd)
    bot.update_chat_description(chat, session_id, cwd)
    return f"cleared — fresh session in {cwd}\nprevious: {old_id}"


def _cmd_exit(args, chat_id, chat, bot):
    binding = store.get_binding(chat_id)
    if not binding:
        return "no session bound to this chat"
    sid = binding["session_id"]
    cwd = binding["cwd"]
    usage = store.session_usage(sid)
    turns = usage.get("turns", 0)
    cost = usage.get("total_cost") or 0
    bot.session_manager.remove(chat_id)
    store.delete_binding(chat_id)
    lines = [
        f"session ended · {turns} turns · ~${cost:.2f}",
        f"Terminal:  ssh {socket.gethostname()} -t 'cd {cwd} && claude --resume {sid}'",
        f"Here:     /resume {sid}",
    ]
    return "\n".join(lines)


def _cmd_resume(args, chat_id, chat, bot):
    if not args:
        return "usage: /resume <session-id>"
    session_id = args.split()[0]
    binding = store.get_binding(chat_id)
    cwd = binding["cwd"] if binding else bot.config["default_cwd"]
    bot.session_manager.remove(chat_id)
    store.set_binding(chat_id, session_id, cwd,
                      binding.get("model", bot.config["default_model"]) if binding else bot.config["default_model"],
                      binding.get("permission_mode", bot.config["default_permission_mode"]) if binding else bot.config["default_permission_mode"],
                      effort=binding.get("effort") if binding else None,
                      name=binding.get("name") if binding else None)
    bot.spawn_session(chat_id, session_id, cwd, resume=True)
    bot.update_chat_description(chat, session_id, cwd)
    return f"resumed session {session_id} in {cwd}"


def _cmd_sessions(args, chat_id, chat, bot):
    bindings = store.all_bindings()
    live = bot.session_manager.all_live()
    lines = ["bound chats:"]
    if not bindings:
        lines.append("  (none)")
    for b in bindings:
        sid = b["session_id"][:8]
        status = "live" if b["chat_id"] in live else "idle"
        name = b.get("name") or ""
        lines.append(f"  {name or 'chat'} · {sid}… · {b['cwd']} [{status}]")
    recent = _scan_recent_sessions()
    if recent:
        lines.append("\nrecent sessions on disk:")
        for sid, path in recent[:10]:
            lines.append(f"  {sid[:8]}… · {path}")
    return "\n".join(lines)


def _cmd_stop(args, chat_id, chat, bot):
    session = bot.session_manager.get(chat_id)
    if not session:
        return "no live session"
    session.interrupt()
    return "interrupted"


CLEAR_MODEL = {"default", "auto", "settings", "-"}


def _catalog_entry(catalog, model):
    """The picker entry for an alias or exact id, or None."""
    for m in catalog:
        if model in (m.get("value"), m.get("resolvedModel")):
            return m
    return None


def _describe_model(catalog, model):
    """'Opus 5.5 (claude-opus-5-5)' from an alias or id; the bare id if unknown."""
    m = _catalog_entry(catalog, model)
    if not m:
        return model
    name = m.get("displayName") or model
    if m.get("value") == "default":
        # "Default (recommended)" says nothing about which model it is
        name = (m.get("description") or "").split(" · ")[0] or name
    return f"{name} ({m.get('resolvedModel') or model})"


def _cmd_model(args, chat_id, chat, bot):
    session = bot.session_manager.get(chat_id)
    if not (session and session.alive):
        # only a running session can say which model it resolves to
        session = bot._ensure_session(chat_id, chat)
    binding = store.get_binding(chat_id)
    live = session and session.alive
    catalog = session.model_catalog() if live else []

    if not args:
        current = (session.current_model() if live else None) or \
            (binding.get("model") if binding else None)
        shown = _describe_model(catalog, current) if current else "unknown (session not running)"
        if binding and binding.get("model"):
            shown += f" — chat override: {binding['model']}"
        else:
            shown += " — no chat override (settings files / Claude Code default)"
        cur = _catalog_entry(catalog, current) if current else None
        lines = []
        for m in catalog:
            if m.get("value") == "default":
                continue
            marker = " ←" if cur and m.get("resolvedModel") == cur.get("resolvedModel") else ""
            lines.append(f"  {m.get('value')} — {m.get('displayName')} ({m.get('resolvedModel')}){marker}")
        if lines:
            return f"model: {shown}\n" + "\n".join(lines)
        return f"model: {shown}"

    model = args.split()[0]
    if model.lower() in CLEAR_MODEL:
        store.update_binding(chat_id, model=None)
        return ("model override cleared — the cwd's settings files decide "
                "(takes effect on next session start)")

    if live:
        ok, _, err = control_ok(session.control("set_model", model=model))
        if ok:
            session.model = model
            store.update_binding(chat_id, model=model)
            entry = _catalog_entry(catalog, model)
            if entry and entry.get("resolvedModel"):
                # the session only reports it on its next reply; show it now
                session.resolved_model = entry["resolvedModel"]
                bot.chat_models[chat_id] = entry["resolvedModel"]
                bot.update_chat_description(chat, binding["session_id"], binding["cwd"])
            return f"model → {_describe_model(catalog, model)}"
        return f"set_model failed: {err}"
    store.update_binding(chat_id, model=model)
    return f"model → {model} (takes effect on next session start)"


def _cmd_mode(args, chat_id, chat, bot):
    modes = ["auto", "plan", "acceptEdits", "manual", "dontAsk", "bypassPermissions"]
    binding = store.get_binding(chat_id)
    current = binding.get("permission_mode", bot.config["default_permission_mode"]) if binding else bot.config["default_permission_mode"]

    if not args:
        idx = modes.index(current) if current in modes else -1
        new_mode = modes[(idx + 1) % len(modes)]
    else:
        new_mode = args.split()[0]
        if new_mode not in modes:
            return f"unknown mode: {new_mode}\navailable: {', '.join(modes)}"

    session = bot.session_manager.get(chat_id)
    if session and session.alive:
        ok, _, err = control_ok(session.control("set_permission_mode", mode=new_mode))
        if ok:
            session.permission_mode = new_mode
            store.update_binding(chat_id, permission_mode=new_mode)
            return f"mode → {new_mode}"
        return f"set_permission_mode failed: {err}"
    store.update_binding(chat_id, permission_mode=new_mode)
    return f"mode → {new_mode} (takes effect on next session start)"


def _cmd_cwd(args, chat_id, chat, bot):
    binding = store.get_binding(chat_id)
    if not args:
        cwd = binding["cwd"] if binding else bot.config["default_cwd"]
        return f"cwd: {cwd}"
    new_cwd = os.path.expanduser(args.split()[0])
    if not _check_root(new_cwd, bot):
        return f"path not under allowed_roots: {new_cwd}"
    if not os.path.isdir(new_cwd):
        return f"directory not found: {new_cwd}"
    if not binding:
        return "no session bound — use /new first"
    session = bot.session_manager.get(chat_id)
    sid = binding["session_id"]
    if session and session.alive:
        session.terminate()
    bot.spawn_session(chat_id, sid, new_cwd, resume=True)
    store.update_binding(chat_id, cwd=new_cwd)
    return f"cwd → {new_cwd} (session resumed)"


def _cmd_effort(args, chat_id, chat, bot):
    levels = ["low", "medium", "high", "xhigh", "max"]
    if not args:
        binding = store.get_binding(chat_id)
        return f"effort: {binding.get('effort', '(default)') if binding else '(default)'}"
    level = args.split()[0].lower()
    if level not in levels:
        return f"unknown effort: {level}\navailable: {', '.join(levels)}"
    binding = store.get_binding(chat_id)
    if not binding:
        return "no session bound — use /new first"
    session = bot.session_manager.get(chat_id)
    sid = binding["session_id"]
    if session and session.alive:
        session.terminate()
    store.update_binding(chat_id, effort=level)
    bot.spawn_session(chat_id, sid, binding["cwd"], resume=True)
    return f"effort → {level} (session restarted)"


def _cmd_verbose(args, chat_id, chat, bot):
    renderer = bot.get_renderer(chat_id)
    if not renderer:
        return "no active session"
    if not args:
        renderer.verbose = not renderer.verbose
    else:
        renderer.verbose = args.lower() in ("on", "true", "1", "yes")
    state = "on" if renderer.verbose else "off"
    store.update_binding(chat_id, verbose=1 if renderer.verbose else 0)
    return f"verbose → {state}"


def _cmd_maxsessions(args, chat_id, chat, bot):
    if not args:
        return f"max concurrent sessions: {bot.session_manager.max_live}"
    try:
        n = int(args.split()[0])
    except ValueError:
        return "usage: /maxsessions <number>"
    if n < 1:
        return "minimum is 1"
    bot.session_manager.max_live = n
    return f"max concurrent sessions → {n} (until restart; edit config.toml to persist)"


def _cmd_usage(args, chat_id, chat, bot):
    binding = store.get_binding(chat_id)
    lines = []
    if binding:
        su = store.session_usage(binding["session_id"])
        turns = su.get("turns", 0)
        inp = su.get("total_input") or 0
        out = su.get("total_output") or 0
        dur = su.get("total_duration") or 0
        parts = [f"{turns} turns"]
        if inp or out:
            parts.append(f"{(inp + out) / 1000:.1f}k tok")
        if dur:
            parts.append(f"{dur / 1000:.0f}s")
        lines.append(f"session: {' · '.join(parts)}")
    session = bot.session_manager.get(chat_id)
    if session and session.alive:
        ok, usage, _ = control_ok(session.control("get_context_usage"))
        if ok:
            tokens = usage.get("totalTokens", 0)
            max_t = usage.get("maxTokens") or 1
            pct = tokens / max_t * 100
            lines.append(f"context: {tokens / 1000:.1f}k / {max_t / 1000:.0f}k ({pct:.0f}%)")
    tu = store.today_usage()
    t_turns = tu.get("turns", 0)
    if t_turns:
        t_tok = ((tu.get("total_input") or 0) + (tu.get("total_output") or 0)) / 1000
        lines.append(f"today: {t_turns} turns · {t_tok:.1f}k tok")
    wu = store.week_usage()
    w_turns = wu.get("turns", 0)
    w_sessions = wu.get("sessions", 0)
    if w_turns:
        w_tok = ((wu.get("total_input") or 0) + (wu.get("total_output") or 0)) / 1000
        w_dur = (wu.get("total_duration") or 0) / 1000 / 60
        lines.append(f"this week: {w_sessions} sessions · {w_turns} turns · {w_tok:.1f}k tok · {w_dur:.0f}m")
    return "\n".join(lines)


def _cmd_help(args, chat_id, chat, bot):
    lines = [
        "agentbot commands:",
        "",
        "session:",
        "  /new [dir]         — fresh session",
        "  /clear             — restart session, same cwd",
        "  /exit              — end session, show resume routes",
        "  /resume <id>       — resume a session",
        "  /sessions          — list bound chats + recent",
        "  /stop              — interrupt running turn",
        "",
        "settings:",
        "  /model [name|default] — show/set this chat's model (default = cwd's settings files)",
        "  /prompt ['text'|clear] — show/set this chat's system prompt (owner-only;",
        "                       alias /system-prompt)",
        "  /mode [name]       — show/cycle/set permission mode",
        "  /cwd [path]        — show/change working directory",
        "  /effort [level]    — show/set effort level",
        "  /verbose [on|off]  — toggle tool/thinking visibility",
        "  /maxsessions [n]   — show/set max concurrent sessions",
        "  /continue-after-reset — auto-continue after rate limit resets",
        "",
        "info:",
        "  /usage             — cost and context stats",
        "  /send <path>       — send a file to this chat",
        "  /learn [hint]      — save what this session did as a skill for this dir",
        "  /listen            — reply to a message to hear it (TTS)",
        "  /annotate          — reply to a message to annotate it in an app",
        "  /commission <name> [dir] [--model m] [--system-prompt 'text']",
        "                     — new shared chat for a project",
        "  /avatar            — new random avatar shape (color = this dir's)",
        "  /help              — this message",
        "",
        "sharing:",
        "  /share             — let everyone in this chat use the bot",
        "  /unshare           — back to owners only",
        "",
        "guests (non-owners in a shared chat) can use /stop /clear /model",
        "/effort /verbose /usage /help /listen /avatar; the rest are owner-only.",
        "any other /command is passed through to Claude Code.",
    ]
    session = bot.session_manager.get(chat_id)
    if session and session.init_data:
        cmds = _get_init_list(session, "commands")
        if cmds:
            lines.append("")
            lines.append("claude code commands:")
            for c in cmds[:20]:
                name = c if isinstance(c, str) else c.get("name", c.get("value", "?"))
                lines.append(f"  /{name}")
    return "\n".join(lines)


COMMISSION_USAGE = ("usage: /commission <name> [dir] [--model <model>] "
                    "[--system-prompt '<text>']")

# Opening quote → closing quote, including the curly ones phone keyboards type.
QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’", "«": "»"}
PROMPT_FLAG_RE = re.compile(r"(?:^|\s)--system-prompt(?:=|\s+|$)")
# phone keyboards autocorrect "--model" to "—model"
DASH_FLAG_RE = re.compile(r"(^|\s)[—–](?=[a-z])")


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and QUOTES.get(text[0]) == text[-1]:
        return text[1:-1].strip()
    return text


def _take_system_prompt(args: str) -> tuple[str, str | None]:
    """Split `--system-prompt <text>` out of args. A quoted value ends at the
    last matching closing quote, so apostrophes inside it (Don't) are fine and
    flags may follow it; an unquoted value runs to the end."""
    m = PROMPT_FLAG_RE.search(args)
    if not m:
        return args, None
    before, rest = args[:m.start()], args[m.end():].lstrip()
    if rest and rest[0] in QUOTES:
        close = rest.rfind(QUOTES[rest[0]])
        if close > 0:
            return f"{before} {rest[close + 1:]}", rest[1:close].strip()
    return before, rest.strip()


def _cmd_commission(args, chat_id, chat, bot, sender=None, **_kw):
    if not args:
        return COMMISSION_USAGE
    args = DASH_FLAG_RE.sub(r"\1--", args)
    args, chat_prompt = _take_system_prompt(args)
    if chat_prompt == "":
        return COMMISSION_USAGE
    tokens = args.split()
    model = None
    for flag in ("--model", "-m"):
        if flag in tokens:
            i = tokens.index(flag)
            if i + 1 >= len(tokens):
                return COMMISSION_USAGE
            model = tokens[i + 1]
            del tokens[i:i + 2]
    if not tokens or tokens[0].startswith("-"):
        return COMMISSION_USAGE
    name = tokens[0]
    cwd = " ".join(tokens[1:]) or bot.config["default_cwd"]
    cwd = os.path.expanduser(cwd)
    if not _check_root(cwd, bot):
        return f"path not under allowed_roots: {cwd}"
    if not os.path.isdir(cwd):
        return f"directory not found: {cwd}"
    try:
        account = chat.account
        group = account.create_group(name)
        members = [c for c in chat.get_contacts()]
        if members:
            group.add_contact(*members)
        try:
            avatar_path = Path(bot.bot_dir) / "avatars" / f"{name}.png"
            avatar_path.parent.mkdir(exist_ok=True)
            make_avatar(avatar_path, color=_dir_color(cwd, bot))
            group.set_image(str(avatar_path))
        except Exception:
            log.warning("avatar for group %r failed", name, exc_info=True)
        group_chat_id = group.id
        session_id = str(uuid.uuid4())
        store.set_binding(group_chat_id, session_id, cwd,
                          model or bot.config["default_model"],
                          bot.config["default_permission_mode"],
                          name=name)
        store.set_shared(group_chat_id, sender or "commission")
        if chat_prompt:
            store.set_chat_prompt(group_chat_id, chat_prompt, sender)
        bot.update_chat_description(group, session_id, cwd)
        intro = [f"📂 {name} — {cwd}", f"session {session_id}"]
        if model:
            intro.append(f"model: {model}")
        if chat_prompt:
            intro.append(f"system prompt: {chat_prompt}")
        intro.append("send a message to start")
        group.send_text("\n".join(intro))
        return f"created group '{name}' for {cwd}"
    except Exception as e:
        log.exception("commission failed")
        return f"commission failed: {e}"


def _dir_color(cwd: str, bot) -> tuple:
    """This directory's avatar color, so chats sharing a cwd share a color.
    Remembered in settings; first use adopts the color of an existing chat
    in the same directory, falling back to a hash of the path."""
    real = os.path.realpath(os.path.expanduser(cwd))
    key = "avatar_color:" + real
    saved = store.get_setting(key)
    if saved:
        return tuple(bytes.fromhex(saved)) + (255,)
    color = _existing_color(real, bot) or color_for_path(cwd)
    store.set_setting(key, bytes(color[:3]).hex())
    return color


def _existing_color(real_cwd: str, bot) -> tuple | None:
    """Background color of the avatar of some chat already bound to this dir."""
    for b in store.all_bindings():
        if os.path.realpath(os.path.expanduser(b["cwd"])) != real_cwd:
            continue
        try:
            name = bot.account.get_chat_by_id(b["chat_id"]).get_basic_snapshot().name
            img = Image.open(Path(bot.bot_dir) / "avatars" / f"{name}.png").convert("RGBA")
        except Exception:
            continue
        # face pixels are BLACK/WHITE; the rest is the background color
        counts = [(n, c) for n, c in img.getcolors(1 << 16) if c not in (BLACK, WHITE)]
        if counts:
            return max(counts)[1]
    return None


def _cmd_avatar(args, chat_id, chat, bot):
    binding = store.get_binding(chat_id)
    if not binding:
        return "no session bound to this chat"
    name = chat.get_basic_snapshot().name
    avatar_path = Path(bot.bot_dir) / "avatars" / f"{name}.png"
    avatar_path.parent.mkdir(exist_ok=True)
    real = os.path.realpath(os.path.expanduser(binding["cwd"]))
    shares_dir = any(b["chat_id"] != chat_id
                     and os.path.realpath(os.path.expanduser(b["cwd"])) == real
                     for b in store.all_bindings())
    if shares_dir:
        color = _dir_color(binding["cwd"], bot)
    else:
        # the only chat in this dir: nothing to match, so re-roll the color too
        color = random_color()
        store.set_setting("avatar_color:" + real, bytes(color[:3]).hex())
    make_avatar(avatar_path, color=color)
    chat.set_image(str(avatar_path))
    return f"new avatar for {binding['cwd']}"


def _cmd_prompt(args, chat_id, chat, bot, sender=None, **_kw):
    chat_prompt = store.get_chat_prompt(chat_id)
    if not args:
        if not chat_prompt:
            return ("no system prompt set for this chat\n"
                    "/prompt '<text>' to set one — it's appended after the agentbot "
                    "preamble, on top of the cwd's CLAUDE.md\n\n"
                    f"currently appended:\n\n{bot.system_prompt(chat_id)}")
        return (f"chat prompt:\n{chat_prompt}\n\n"
                f"appended to the system prompt (preamble + chat prompt):\n\n"
                f"{bot.system_prompt(chat_id)}")
    if args.lower() in ("clear", "none", "-"):
        if not chat_prompt:
            return "no system prompt set for this chat"
        store.clear_chat_prompt(chat_id)
        msg = "chat prompt cleared"
    else:
        text = _unquote(args)
        if not text:
            return "usage: /prompt ['<text>'|clear]"
        store.set_chat_prompt(chat_id, text, sender)
        msg = "chat prompt set"
    binding = store.get_binding(chat_id)
    if binding:
        bot.update_chat_description(chat, binding["session_id"], binding["cwd"])
        # the running conversation keeps its snapshotted system prompt
        msg += " — takes effect from the next /clear or /new"
    return msg


def _cmd_share(args, chat_id, chat, bot, sender=None, **_kw):
    if store.is_shared(chat_id):
        return "already shared — everyone in this chat can use the bot"
    store.set_shared(chat_id, sender or "?")
    return ("shared — everyone in this chat can now use the bot, as long as an owner "
            "stays in it. guests get full session access (same permissions as you).\n"
            "/unshare to revoke")


def _cmd_unshare(args, chat_id, chat, bot):
    if not store.is_shared(chat_id):
        return "not shared — only owners can use the bot here"
    store.unset_shared(chat_id)
    return "unshared — only owners can use the bot here"


def _cmd_listen(args, chat_id, chat, bot, quoted=None, **_kw):
    if not quoted:
        return "reply to a message with /listen to hear it"
    from . import tts
    if not tts.is_available():
        return ("piper-tts not installed. Install it in the bot's venv:\n"
                "  pip install piper-tts\n"
                "Then restart the bot.")
    audio = tts.synthesize(quoted)
    if not audio:
        return "TTS synthesis failed — check logs"
    try:
        chat.send_file(str(audio))
    except Exception as e:
        return f"failed to send audio: {e}"
    finally:
        audio.unlink(missing_ok=True)
    return ""


def _cmd_annotate(args, chat_id, chat, bot, quoted=None, quoted_id=None, **_kw):
    text = bot.quoted_text(chat_id, quoted_id, quoted)
    if not text:
        return "reply to a message with /annotate to annotate it"
    from . import annotate
    binding = store.get_binding(chat_id)
    try:
        annotate.start(chat, text, binding["session_id"] if binding else None)
    except Exception as e:
        log.exception("annotate failed")
        return f"couldn't start annotation: {e}"
    return ""


def _cmd_continue_after_reset(args, chat_id, chat, bot):
    if args:
        bot.continue_after_reset = args.lower() in ("on", "true", "1", "yes")
    else:
        bot.continue_after_reset = not bot.continue_after_reset
    store.set_setting("continue_after_reset", "1" if bot.continue_after_reset else "0")
    state = "on" if bot.continue_after_reset else "off"
    return f"continue-after-reset → {state}"


class Deliver(str):
    """A handler result that is sent to Claude as the user's turn, not shown."""


LEARN_PROMPT = """\
[agentbot /learn] Look back over this conversation and decide whether it contains \
a procedure worth keeping as a project skill: something likely to come up again \
in this directory, not a one-off.{hint}

If not, say so in a sentence and stop. Otherwise:
1. Look in {skills}/ for an existing skill covering the same ground; prefer \
updating it to adding a near-duplicate.
2. Read your memory directory for this project (the one your instructions name) \
for corrections and preferences that belong to this procedure, such as "don't \
do X for this kind of change". Fold them into the skill so it is their one home; \
leave unrelated memories alone.
3. Generalize what we did: the values that varied (places, dates, names, IDs) \
become parameters. Fixed, mechanical steps (queries, API calls, parsing, file \
edits) go into a script in the skill folder; judgment calls stay as prose steps \
in SKILL.md. Record the gotchas we hit and how they were resolved, since those \
are the main point. Leave out anything that only applied to this one case.
4. Scripts must be safe to rerun: anything touching production data is \
read-only unless I explicitly said otherwise. No secrets in the files; read \
tokens from where they already live.
5. SKILL.md starts with YAML frontmatter: `name` (kebab-case, same as the \
folder) and `description`, a single line saying when to use it, phrased as \
the requests that should trigger it. Keep it short: every description is \
loaded into every session in this directory.

Don't write anything yet. Reply with a draft: the skill's name, whether it is \
new or an update, its description, the files with a line each on what they do, \
the steps in brief, and which memory entries it absorbs. Wait for my go-ahead, \
then write it to {skills}/<name>/, test any script once, delete the absorbed \
memory files and their MEMORY.md lines, and commit the skill if this is a git repo."""


def _cmd_learn(args, chat_id, chat, bot):
    binding = store.get_binding(chat_id)
    cwd = binding["cwd"] if binding else bot.config["default_cwd"]
    hint = f"\nMy hint for the name or focus: {args}" if args else ""
    return Deliver(LEARN_PROMPT.format(
        hint=hint, skills=os.path.join(cwd, ".claude", "skills")))


def _cmd_send(args, chat_id, chat, bot):
    if not args:
        return "usage: /send <path>"
    binding = store.get_binding(chat_id)
    return send_file(chat, args.strip(), binding["cwd"] if binding else None, bot) or ""


def send_file(chat, path: str, cwd: str | None, bot) -> str | None:
    """Send a server file to the chat; relative paths resolve against cwd.
    Returns an error message, or None on success. Used by /send and <send> tags."""
    path = os.path.expanduser(path)
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    path = os.path.realpath(path)
    if not _check_root(path, bot):
        return f"path not under allowed_roots: {path}"
    if not os.path.isfile(path):
        return f"file not found: {path}"
    try:
        chat.send_file(path)
    except Exception as e:
        return f"send failed: {e}"
    return None


def _check_root(path: str, bot) -> bool:
    path = os.path.realpath(path)
    for root in bot.config.get("allowed_roots", []):
        if path == root or path.startswith(root + "/"):
            return True
    return False


def _get_init_list(session, key: str) -> list:
    if not session.init_data:
        return []
    return session.init_data.get(key, [])


def _scan_recent_sessions() -> list[tuple[str, str]]:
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


HANDLERS = {
    "new": _cmd_new,
    "clear": _cmd_clear,
    "exit": _cmd_exit,
    "resume": _cmd_resume,
    "sessions": _cmd_sessions,
    "stop": _cmd_stop,
    "model": _cmd_model,
    "mode": _cmd_mode,
    "cwd": _cmd_cwd,
    "effort": _cmd_effort,
    "verbose": _cmd_verbose,
    "usage": _cmd_usage,
    "cost": _cmd_usage,
    "help": _cmd_help,
    "commission": _cmd_commission,
    "avatar": _cmd_avatar,
    "prompt": _cmd_prompt,
    "system-prompt": _cmd_prompt,
    "share": _cmd_share,
    "unshare": _cmd_unshare,
    "maxsessions": _cmd_maxsessions,
    "send": _cmd_send,
    "learn": _cmd_learn,
    "listen": _cmd_listen,
    "annotate": _cmd_annotate,
    "continue-after-reset": _cmd_continue_after_reset,
}
