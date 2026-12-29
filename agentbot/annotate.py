"""/annotate: one of Claude's messages goes into a webxdc app where the user
selects words or phrases and annotates them; the notes come back as a turn.

Protocol (webxdc status-update payloads):
  bot  → app  {type: "doc",   v, text, title}   a version of the text
  app  → bot  {type: "notes", id, v, notes: [{start, end, quote, comment}], by, name}
  bot  → app  {type: "ack",   id}               notes delivered to Claude
Voice notes: a note may carry audio = {parts, mime, secs}; its recording travels
just before the notes batch, base64-split to fit the update size cap:
  app  → bot  {type: "audio", id, k, part, parts, data}   k = note index in the batch
  bot  → app  {type: "transcripts", id, texts: {k: text}}
The bot transcribes from memory and keeps no file: the updates are the copy.
Claude posts a new version by wrapping it in <revision review="N">…</revision>.

Claude can also open one itself: an <artifact>…</artifact> block in a reply is
taken out of the chat text and sent as a new app (same protocol from there on).
"""
import base64
import json
import logging
import re
import tempfile
import zipfile
from pathlib import Path

from . import store

log = logging.getLogger("agentbot.review")

APP_DIR = Path(__file__).parent / "annotator"

REVISION_RE = re.compile(
    r"<revision(?:\s+review=[\"']?#?(\d+)[\"']?)?\s*>\s*([\s\S]*?)\s*</revision>")

ARTIFACT_RE = re.compile(r"<artifact\b[^>]*>\s*([\s\S]*?)\s*</artifact>\s*")

ARTIFACT_FACT = (
    "To hand the user a long or structured piece of writing (anything with markdown "
    "tables, options or a plan for them to review, a long writeup), wrap it in "
    "<artifact>…</artifact> in your reply. The block is taken out of the chat message "
    "and sent as an app that renders the markdown (headings, lists, bold, code, tables) "
    "and lets the user attach notes to any word or phrase; the notes come back to you as "
    "a turn. Put a one-line summary outside the block. A bare <revision>…</revision> in a "
    "later reply posts a new version into the most recent artifact.")


def extract_artifacts(text: str) -> tuple[str, list[str]]:
    """Pull <artifact> blocks out of a reply: (remaining text, [bodies])."""
    found = []

    def sub(m):
        if m.group(1):
            found.append(m.group(1))
        return ""

    return ARTIFACT_RE.sub(sub, text), found


def build_xdc() -> Path:
    """Zip the app directory into a fresh .xdc; DC copies it into its blobdir."""
    fd, path = tempfile.mkstemp(suffix=".xdc", prefix="annotate-")
    with zipfile.ZipFile(open(fd, "wb"), "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(APP_DIR.iterdir()):
            if f.is_file():
                z.write(f, f.name)
    return Path(path)


def _title(text: str) -> str:
    first = next((l for l in text.splitlines() if l.strip()), "")
    first = re.sub(r"[#*`_>]+", "", first).strip()
    return first[:60] + ("…" if len(first) > 60 else "")


def _doc_update(v: int, text: str, info: str = None) -> dict:
    title = _title(text)
    update = {"payload": {"type": "doc", "v": v, "text": text, "title": title},
              "summary": f"v{v} · tap to annotate"}
    if title:
        update["document"] = title
    if info:
        update["info"] = info
    return update


def start(chat, text: str, session_id: str | None) -> int:
    """Send a review app for `text`; returns the review number."""
    xdc = build_xdc()
    try:
        msg = chat.send_message(file=str(xdc), filename="annotate.xdc")
    finally:
        xdc.unlink(missing_ok=True)
    review_id = store.add_review(msg.id, chat.id, session_id, text)
    msg.send_webxdc_status_update(_doc_update(1, text), "")
    return review_id


def post_revision(account, review: dict, text: str) -> int:
    """Push a new version into an existing review app; returns its number."""
    from deltachat_rpc_client import Message
    v = store.add_review_version(review["id"], text)
    Message(account, review["msg_id"]).send_webxdc_status_update(
        _doc_update(v, text, info=f"Claude posted v{v} of annotation #{review['id']}"), "")
    return v


def collect_notes(account, review: dict) -> list[dict]:
    """New `notes` batches since we last looked; advances the stored cursor."""
    from deltachat_rpc_client import Message
    msg = Message(account, review["msg_id"])
    updates = msg.get_webxdc_status_updates(review["last_serial"])
    batches = []
    last = review["last_serial"]
    history = None
    for u in updates:
        p = u.get("payload") or {}
        if p.get("type") == "notes" and p.get("notes"):
            if any(n.get("audio") for n in p["notes"]):
                if history is None:
                    history = msg.get_webxdc_status_updates(0)
                if not attach_audio(p, history):
                    # a chunk hasn't arrived yet: stop here (cursor stays before this
                    # batch) and pick it up on the update that completes it
                    log.info("review #%d: voice note %s incomplete, waiting", review["id"], p.get("id"))
                    break
            batches.append(p)
        last = max(last, u.get("serial", last))
    if last != review["last_serial"]:
        store.set_review_serial(review["id"], last)
    return batches


def attach_audio(batch: dict, updates: list[dict]) -> bool:
    """Reassemble each voice note's recording from the batch's `audio` updates into
    note["_audio"] (bytes). False if any part is still missing."""
    parts: dict[tuple, str] = {}
    for u in updates:
        p = u.get("payload") or {}
        if p.get("type") == "audio" and p.get("id") == batch.get("id"):
            parts[(p.get("k"), p.get("part"))] = p.get("data") or ""
    for k, n in enumerate(batch["notes"]):
        a = n.get("audio")
        if not a:
            continue
        want = int(a.get("parts") or 0)
        chunks = [parts.get((k, i)) for i in range(want)]
        if not want or any(c is None for c in chunks):
            return False
        try:
            n["_audio"] = base64.b64decode("".join(chunks))
        except ValueError:
            log.warning("voice note %s/%d: bad base64", batch.get("id"), k)
            n["_audio"] = b""
    return True


AUDIO_SUFFIX = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a",
                "audio/mpeg": ".mp3", "audio/wav": ".wav"}


def transcribe_voice(account, review: dict, batch: dict):
    """Transcribe the batch's voice notes into note["voice"] and post the texts back
    into the app. The audio only touches disk as a temp file during transcription."""
    from deltachat_rpc_client import Message
    from .transcribe import transcribe, NOT_INSTALLED
    texts = {}
    for k, n in enumerate(batch["notes"]):
        audio = n.pop("_audio", None)
        if audio is None:
            continue
        text = None
        if audio:
            mime = ((n.get("audio") or {}).get("mime") or "").split(";")[0]
            fd, tmp = tempfile.mkstemp(suffix=AUDIO_SUFFIX.get(mime, ".webm"), prefix="voicenote-")
            try:
                with open(fd, "wb") as f:
                    f.write(audio)
                text = transcribe(Path(tmp))
            finally:
                Path(tmp).unlink(missing_ok=True)
        if text == NOT_INSTALLED or not text:
            text = None
        n["voice"] = text or ""
        texts[str(k)] = text or "(couldn't transcribe this recording)"
        log.info("review #%d: voice note %d → %d chars", review["id"], k, len(text or ""))
    if texts:
        Message(account, review["msg_id"]).send_webxdc_status_update(
            {"payload": {"type": "transcripts", "id": batch.get("id", ""), "texts": texts}}, "")


def ack(account, review: dict, batch_id: str):
    from deltachat_rpc_client import Message
    Message(account, review["msg_id"]).send_webxdc_status_update(
        {"payload": {"type": "ack", "id": batch_id}}, "")


def format_notes(review: dict, batch: dict, include_text: bool) -> str:
    """Turn a notes batch into the turn Claude sees."""
    v = batch.get("v") or len(review["versions"])
    lines = [f"[annotation #{review['id']}, v{v}: notes on your message]"]
    if include_text:
        versions = review["versions"]
        text = versions[v - 1] if 0 < v <= len(versions) else versions[-1]
        lines += ["Full text being reviewed (from an earlier session):", "<<<", text, ">>>"]
    for i, n in enumerate(batch["notes"], 1):
        comment = (n.get("comment") or "").strip()
        if n.get("audio"):
            said = (n.get("voice") or "").strip()
            said = f"(voice) {said}" if said else "(voice note; transcription failed)"
            comment = f"{said} (typed) {comment}" if comment else said
        quote = n.get("quote")
        if quote:
            lines.append(f"{i}. on \"{quote}\": {comment}")
        else:
            lines.append(f"{i}. (general) {comment}")
    lines.append("")
    lines.append(f"Reply normally. If a revised version of the text would help, wrap it in "
                 f"<revision review=\"{review['id']}\">…</revision> in your reply; it is posted "
                 f"into the annotation app as v{len(review['versions']) + 1} instead of the chat.")
    return "\n".join(lines)


def extract_revisions(text: str, default_review: int | None) -> tuple[str, list[tuple[int, str]]]:
    """Pull <revision> blocks out of a reply. Returns the remaining text and
    [(review_id, revised_text)]; blocks with no known target stay in the text."""
    found = []

    def sub(m):
        rid = int(m.group(1)) if m.group(1) else default_review
        if rid is None or not m.group(2):
            return m.group(2)
        found.append((rid, m.group(2)))
        return f"\x00{len(found) - 1}\x00"

    out = REVISION_RE.sub(sub, text)
    return out, found
