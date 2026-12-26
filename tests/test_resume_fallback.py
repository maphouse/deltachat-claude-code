"""A failed --resume must not swallow the turn it was started for.

The CLI answers `--resume <unknown id>` with an is_error result before exiting
(every auto-cleared chat hits this). That result used to close the pending
dispatch, so the prompt sent to the fresh session was lost.

Run: dcbot-venv/bin/python -m unittest unittest tests.test_resume_fallback (from the repo root)
"""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agentbot import backends, bot as botmod, ipc, store
from agentbot.session import SessionManager

KNOWN = set()   # session ids whose transcript "exists"


class FakeSession(backends.AgentSession):
    def __init__(self, session_id, cwd, model, permission_mode, effort,
                 resume, on_event, system_prompt, on_model):
        self.session_id, self.on_event = session_id, on_event
        self.resolved_model, self.last_activity = None, 0
        self.sent = []
        self._alive = True
        if resume and session_id not in KNOWN:
            # what the real CLI does: an error result, then exit
            on_event({"type": "result", "is_error": True, "num_turns": 0,
                      "result": "", "session_id": session_id})
            self._alive = False

    @property
    def alive(self):
        return self._alive

    def wait_ready(self, timeout=10.0):
        return self._alive

    def send_user(self, text):
        self.sent.append(text)
        # the turn runs and finishes
        self.on_event({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "done: " + text.splitlines()[-1]}]}})
        self.on_event({"type": "result", "is_error": False, "result": "ok"})

    def terminate(self):
        self._alive = False


class FakeChat:
    id = 28

    def send_text(self, text):
        return mock.Mock(id=1)


class FakeRenderer:
    def __init__(self):
        self.chat = FakeChat()

    def __getattr__(self, name):   # handle_event, react_*, set_inbound, ...
        return lambda *a, **k: None


class ResumeFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = mock.patch.object(store, "DB_PATH", Path(self.tmp.name) / "t.db")
        self.db.start()
        store.init_db()
        self.backend = mock.patch.object(backends, "get", lambda name: FakeSession)
        self.backend.start()

        b = object.__new__(botmod.AgentBot)
        b.config = {"default_model": None, "default_permission_mode": "bypassPermissions",
                    "default_cwd": "/tmp"}
        b.session_manager = SessionManager()
        b._renderers = {28: FakeRenderer()}
        b._continue_timers, b.chat_models = {}, {}
        b.account = mock.Mock(get_chat_by_id=lambda cid: FakeChat())
        b.system_prompt = lambda cid: ""
        b._record_result = b._log_rate_limit_result = lambda *a: None
        b._check_rate_limit = b._post_revisions = lambda *a: None
        b.dispatcher = ipc.Dispatcher(b)
        self.bot = b

    def tearDown(self):
        self.backend.stop()
        self.db.stop()
        self.tmp.cleanup()

    def test_dispatch_survives_failed_resume(self):
        store.set_binding(28, "auto-cleared-id", "/tmp", None, "bypassPermissions")
        job = ipc.Job(28, "make the ticket", "coordinator")
        self.bot.dispatcher.submit(job)
        self.assertTrue(job.done.wait(2))
        self.assertIsNone(job.error)
        self.assertIn("done: make the ticket", job.text)
        fresh = self.bot.session_manager.get(28)
        self.assertNotEqual(fresh.session_id, "auto-cleared-id")
        self.assertEqual(len(fresh.sent), 1)

    def test_successful_resume_still_reports(self):
        KNOWN.add("live-id")
        store.set_binding(28, "live-id", "/tmp", None, "bypassPermissions")
        job = ipc.Job(28, "hello", "coordinator")
        self.bot.dispatcher.submit(job)
        self.assertTrue(job.done.wait(2))
        self.assertIsNone(job.error)
        self.assertEqual(self.bot.session_manager.get(28).session_id, "live-id")


if __name__ == "__main__":
    unittest.main()
