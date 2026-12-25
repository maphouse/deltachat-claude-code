"""`agentbot chats` and `agentbot dispatch`: talk to a running bot over its
local control socket (see ipc.py). Run as the bot's own Unix user."""
import argparse
import json
import os
import socket
import sys
from pathlib import Path

from . import ipc


def bot_dir(arg: str | None) -> Path:
    """--dir, then $AGENTBOT_DIR, then the dir the running bot recorded, then cwd."""
    if arg:
        return Path(arg).expanduser()
    if os.environ.get("AGENTBOT_DIR"):
        return Path(os.environ["AGENTBOT_DIR"]).expanduser()
    try:
        return Path(ipc.STATE_FILE.read_text().strip())
    except OSError:
        return Path.cwd()


def request(path: Path, req: dict):
    """Yield the bot's JSON reply lines."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(str(path))
        with s.makefile("rwb") as f:
            f.write((json.dumps(req) + "\n").encode())
            f.flush()
            for line in f:
                yield json.loads(line)


def cmd_chats(args) -> int:
    path = bot_dir(args.dir) / ipc.SOCKET_NAME
    try:
        chats = next(request(path, {"op": "chats"}))["chats"]
        running = True
    except (OSError, StopIteration):
        # bot not running: read the database, status unknown
        from . import store
        store.DB_PATH = bot_dir(args.dir) / "agentbot.db"
        if not store.DB_PATH.exists():
            print(f"error: no running bot and no database at {store.DB_PATH}",
                  file=sys.stderr)
            return 2
        chats, running = ipc.db_chats(), False
    if args.json:
        print(json.dumps({"bot_running": running, "chats": chats}, indent=2))
        return 0
    if not running:
        print("(bot not running: status unknown)", file=sys.stderr)
    for c in chats:
        state = ("gone" if c.get("gone") else "busy" if c.get("busy")
                 else "live" if c.get("live") else "idle") if running else "?"
        if c.get("queued"):
            state += f"+{c['queued']}q"
        prompt = (c.get("prompt") or "").replace("\n", " ")
        print(f"{c['chat_id']:>4}  {state:<8} {(c.get('last_used') or '')[:10]}  "
              f"{(c.get('name') or '-'):<20} {c['cwd']}"
              + (f"\n      {prompt[:100]}" if prompt and args.prompts else ""))
    return 0


def cmd_dispatch(args) -> int:
    path = bot_dir(args.dir) / ipc.SOCKET_NAME
    prompt = args.prompt if args.prompt != "-" else sys.stdin.read()
    req = {"op": "dispatch", "chat": args.chat, "prompt": prompt,
           "from": args.from_, "wait": not args.no_wait}
    try:
        for reply in request(path, req):
            if "queued" in reply and "ok" not in reply:
                print(f"queued behind {reply['queued']} turn(s) in chat "
                      f"{reply.get('name') or reply['chat_id']}", file=sys.stderr)
                continue
            if reply.get("ok"):
                if args.no_wait:
                    print(f"queued in chat {reply['chat_id']}"
                          + (f" ({reply['queued']} ahead)" if reply.get("queued") else ""),
                          file=sys.stderr)
                else:
                    print(reply.get("text", ""))
                return 0
            print(f"error: {reply.get('error')}", file=sys.stderr)
            if reply.get("text"):
                print(reply["text"])
            return 1
    except OSError as e:
        print(f"error: can't reach the bot at {path} ({e}); is it running?",
              file=sys.stderr)
        return 2
    print("error: the bot closed the connection without a reply", file=sys.stderr)
    return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="agentbot", description="Control a running agentbot over its local socket.")
    ap.add_argument("--dir", help="bot directory (default: $AGENTBOT_DIR, else the "
                                  "running bot's, else the current directory)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chats", help="list the bot's chats and their status")
    c.add_argument("--json", action="store_true")
    c.add_argument("--prompts", action="store_true", help="also show each chat prompt")
    c.set_defaults(func=cmd_chats)
    d = sub.add_parser("dispatch", help="run one turn in a chat; print its final text")
    d.add_argument("chat", help="chat name, chat id, or working directory")
    d.add_argument("prompt", help="the prompt, or - to read it from stdin")
    d.add_argument("--from", dest="from_", default="coordinator",
                   help="label shown in the chat (default: coordinator)")
    d.add_argument("--no-wait", action="store_true",
                   help="return once the turn is queued or started")
    d.set_defaults(func=cmd_dispatch)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
