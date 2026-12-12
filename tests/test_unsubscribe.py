"""Remembering and forgetting people who opted out, and keeping them out of every campaign."""

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from email_sender.blocklist import DoNotEmail
from email_sender.campaign import plan_campaign
from email_sender.config import DEFAULT_SUBSCRIBERS_FILE, KEYS, ConfigError, load_shared_settings
from email_sender.importer import plan_import, read_table
from email_sender.recipients import Recipient, RecipientError
from email_sender.sender import SendLog
from email_sender.web.store import RecipientTable


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.blocklist = DoNotEmail(self.root / "state" / "do_not_email.json")
        self.log = SendLog(self.root / "state" / "log.csv")
        self.csv = self.root / "recipients.csv"


class DoNotEmailTests(TempDirTestCase):
    def test_remembers_without_storing_the_address(self):
        self.assertEqual(self.blocklist.matching(["ana@example.com"]), set())
        self.blocklist.add("Ana@Example.com ")
        self.blocklist.add("ana@example.com")
        self.assertEqual(self.blocklist.matching(["ana@example.com", "bo@example.com"]), {"ana@example.com"})
        stored = self.blocklist.path.read_text(encoding="utf-8").lower()
        self.assertNotIn("ana", stored)
        self.assertNotIn("example.com", stored)

    def test_can_be_undone(self):
        self.blocklist.add("ana@example.com")
        self.assertTrue(self.blocklist.remove("ana@example.com"))
        self.assertFalse(self.blocklist.remove("ana@example.com"))
        self.assertEqual(self.blocklist.matching(["ana@example.com"]), set())

    def test_a_damaged_file_stops_everything(self):
        self.blocklist.add("ana@example.com")
        for content in ("", "{}", "[]", '{"key": "zz", "blocked": {}}', '{"key": "", "blocked": {}}'):
            self.blocklist.path.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(RecipientError):
                self.blocklist.matching(["ana@example.com"])


class PlanTests(TempDirTestCase):
    SHARED = [Recipient(e, n, frozenset({"newsletter"})) for e, n in
              (("ana@example.com", "Ana Rossi"), ("bo@example.com", ""), ("cy@example.com", "Cy"))]

    def emails(self, tags=None, shared=None):
        plan = plan_campaign(self.csv, tags, "c", self.log, shared=shared, blocklist=self.blocklist)
        return [r.email for r in plan.pending]

    def test_both_lists_are_combined_without_duplicates_or_opt_outs(self):
        self.csv.write_text("email,name,status,tags\nme@example.com,Me,,tester\nana@example.com,Ana,,tester\n"
                            "bo@example.com,Bo,unsubscribed,\n", encoding="utf-8")
        self.assertEqual(self.emails(shared=self.SHARED), ["me@example.com", "ana@example.com", "cy@example.com"])
        self.assertEqual(self.emails({"tester"}, self.SHARED), ["me@example.com", "ana@example.com"])
        self.assertEqual(self.emails({"newsletter"}, self.SHARED), ["ana@example.com", "cy@example.com"])
        self.blocklist.add("ana@example.com")
        self.blocklist.add("cy@example.com")
        self.assertEqual(self.emails(shared=self.SHARED), ["me@example.com"])
        self.assertEqual(self.emails(), ["me@example.com"])

    def test_only_the_shared_list(self):
        self.assertEqual(self.emails(shared=self.SHARED), ["ana@example.com", "bo@example.com", "cy@example.com"])
        self.assertEqual(self.emails(shared=[]), [])

    def test_import_does_not_add_them_back(self):
        self.blocklist.add("ana@example.com")
        plan = plan_import(read_table("ana@example.com\nbo@example.com\n"), None, ["email", "name", "status", "tags"], [],
                           tags=[], today=date(2026, 12, 12), blocklist=self.blocklist)
        self.assertEqual([p["email"] for p in plan.add], ["bo@example.com"])
        self.assertEqual(plan.blocked, [{"email": "ana@example.com", "status": "asked to be deleted"}])


class ForgetTests(TempDirTestCase):
    def test_log_keeps_totals_but_not_the_person(self):
        self.assertFalse(self.log.forget("ana@example.com"))
        self.log.record("one", "ana@example.com", "sent")
        self.log.record("one", "bo@example.com", "sent")
        self.log.record("two", "ana@example.com", "failed", "550 <ana@example.com> unknown")
        before = [(c["campaign"], c["sent"], c["failed"]) for c in self.log.summary()]
        self.assertTrue(self.log.forget("Ana@example.com"))
        self.assertEqual([(c["campaign"], c["sent"], c["failed"]) for c in self.log.summary()], before)
        self.assertNotIn("ana", self.log.path.read_text(encoding="utf-8"))
        self.assertIn("bo@example.com", self.log.sent_to("one"))
        self.log.record("one", "cy@example.com", "sent")
        self.assertIn("cy@example.com", self.log.sent_to("one"))

    def test_list_and_backup(self):
        backup = self.root / "recipients.csv.bak"
        self.csv.write_bytes("﻿email;name;note\r\nana@example.com;Ana;\"x;y\"\r\nbo@example.com;Bo;José\r\n".encode("utf-8"))
        backup.write_bytes(b"email,name\nANA@example.com,Ana\n")
        table = RecipientTable(self.csv)
        self.assertTrue(table.forget("ana@example.com"))
        self.assertEqual(self.csv.read_bytes(), "﻿email;name;note\r\nbo@example.com;Bo;José\r\n".encode("utf-8"))
        self.assertEqual(backup.read_bytes(), b"email,name\n")
        before = self.csv.read_bytes()
        self.assertFalse(table.forget("nobody@example.com"))
        self.assertEqual(self.csv.read_bytes(), before)


class SharedSettingsTests(unittest.TestCase):
    def load(self, **values):
        env = {k: v for k, v in os.environ.items() if k not in KEYS}
        with mock.patch.dict(os.environ, {**env, **values}, clear=True):
            return load_shared_settings(None)

    def test_off_by_default_and_defaults(self):
        self.assertIsNone(self.load())
        found = self.load(SUBSCRIBERS_REPO="https://github.com/your-org/private.git")
        self.assertEqual((found.file, found.branch), (DEFAULT_SUBSCRIBERS_FILE, "main"))

    def test_bad_values(self):
        repo = "https://github.com/your-org/private.git"
        for values in ({"SUBSCRIBERS_REPO": "--upload-pack=x"}, {"SUBSCRIBERS_REPO": "https://me:token@github.com/o/r.git"},
                       {"SUBSCRIBERS_REPO": "ext::sh -c x"}, {"SUBSCRIBERS_REPO": repo, "SUBSCRIBERS_FILE": "../x.json"},
                       {"SUBSCRIBERS_REPO": repo, "SUBSCRIBERS_FILE": "a\\b.json"},
                       {"SUBSCRIBERS_REPO": repo, "SUBSCRIBERS_BRANCH": "--force"}):
            with self.subTest(values=values), self.assertRaises(ConfigError) as caught:
                self.load(**values)
            self.assertNotIn("token@", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
