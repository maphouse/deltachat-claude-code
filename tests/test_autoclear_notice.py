"""The notice after an auto-clear names the previous session the way /clear does,
as a /resume command.

Run: dcbot-venv/bin/python -m unittest tests.test_autoclear_notice (from the repo root)
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentbot import autoclear, commands, store


class AutoclearNotice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = mock.patch.object(store, "DB_PATH", Path(self.tmp.name) / "t.db")
        self.db.start()
        store.init_db()

    def tearDown(self):
        self.db.stop()
        self.tmp.cleanup()

    def test_notice_has_resume_line(self):
        sid = "73609df2-0000-4000-8000-000000000000"
        store.set_setting(autoclear.NOTE_KEY.format(5), json.dumps(
            {"path": "/x/t.md", "hours": 24, "previous": sid}))
        notice, hint = autoclear.take_note(5)
        self.assertTrue(notice.endswith("\n" + commands.previous_line(sid)))
        self.assertIn(f"/resume {sid}", notice)
        self.assertIn(sid, hint)
        self.assertIsNone(autoclear.take_note(5))   # shown once


if __name__ == "__main__":
    unittest.main()
