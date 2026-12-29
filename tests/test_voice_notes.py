"""Voice notes in the annotation app: chunk reassembly, waiting for late chunks,
transcription without leaving files, and how the note reads to Claude.

Run: dcbot-venv/bin/python -m unittest tests.test_voice_notes (from the repo root)
"""
import base64
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from agentbot import annotate

REVIEW = {"id": 7, "msg_id": 99, "last_serial": 0, "versions": ["hello world"], "session_id": "s"}
AUDIO = b"\x1aE\xdf\xa3 fake webm bytes" * 50


def _updates(parts=2, drop=None):
    b64 = base64.b64encode(AUDIO).decode()
    size = -(-len(b64) // parts)
    ups, serial = [], 0
    for i in range(parts):
        serial += 1
        if i != drop:
            ups.append({"serial": serial, "payload": {"type": "audio", "id": "b1", "k": 1, "part": i,
                                                      "parts": parts, "data": b64[i * size:(i + 1) * size]}})
    serial += 1
    ups.append({"serial": serial, "payload": {"type": "notes", "id": "b1", "v": 1, "notes": [
        {"comment": "typed only", "start": 0, "end": 0, "quote": "hello"},
        {"comment": "", "start": 1, "end": 1, "quote": "world",
         "audio": {"parts": parts, "mime": "audio/webm", "secs": 3}}]}})
    return ups


class FakeMsg:
    sent = []

    def __init__(self, account, msg_id):
        pass

    def get_webxdc_status_updates(self, serial):
        return [u for u in self.ups if u["serial"] > serial]

    def send_webxdc_status_update(self, update, descr):
        FakeMsg.sent.append(update)


def _with_msg(ups):
    FakeMsg.ups = ups
    FakeMsg.sent = []
    mod = types.ModuleType("deltachat_rpc_client")
    mod.Message = FakeMsg
    return mock.patch.dict(sys.modules, {"deltachat_rpc_client": mod})


class VoiceNotes(unittest.TestCase):
    def test_reassembles_and_transcribes_without_files(self):
        seen = {}

        def fake_transcribe(path):
            seen["bytes"] = Path(path).read_bytes()
            seen["path"] = Path(path)
            return "make this shorter"

        with _with_msg(_updates()), mock.patch.object(annotate.store, "set_review_serial"), \
                mock.patch("agentbot.transcribe.transcribe", fake_transcribe):
            batches = annotate.collect_notes(None, dict(REVIEW))
            assert len(batches) == 1
            annotate.transcribe_voice(None, REVIEW, batches[0])
        assert seen["bytes"] == AUDIO
        assert seen["path"].suffix == ".webm" and not seen["path"].exists()
        assert "_audio" not in batches[0]["notes"][1]
        assert FakeMsg.sent[-1]["payload"] == {"type": "transcripts", "id": "b1",
                                               "texts": {"1": "make this shorter"}}
        text = annotate.format_notes(REVIEW, batches[0], include_text=False)
        assert '1. on "hello": typed only' in text
        assert '2. on "world": (voice) make this shorter' in text


    def test_waits_for_missing_chunk(self):
        stored = {}
        with _with_msg(_updates(parts=3, drop=1)), \
                mock.patch.object(annotate.store, "set_review_serial",
                                  lambda rid, s: stored.setdefault("s", s)):
            assert annotate.collect_notes(None, dict(REVIEW)) == []
        # cursor stops before the notes batch (serials 1 and 3 are chunks, 4 is notes)
        assert stored.get("s") == 3


    def test_failed_transcription_still_delivers(self):
        batch = {"id": "b2", "notes": [{"comment": "see also x", "audio": {"parts": 1}, "_audio": b"zz"}]}
        with _with_msg([]), mock.patch("agentbot.transcribe.transcribe", lambda p: None):
            annotate.transcribe_voice(None, REVIEW, batch)
        text = annotate.format_notes(REVIEW, batch, include_text=False)
        assert "(general) (voice note; transcription failed) (typed) see also x" in text
