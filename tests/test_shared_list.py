import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from email_sender.config import SharedSettings
from email_sender.shared_list import (ADD_MESSAGE, COMMIT_MESSAGE, SharedList, SharedListError, SharedPerson, parse_people,
                                      with_person, without_person)

from .fake_remote import LIST_FILE, PEOPLE, SECRET_FILE, FakeRemoteTestCase, as_file


class FileTests(unittest.TestCase):
    def test_people_are_read(self):
        result = parse_people(as_file(PEOPLE))
        self.assertEqual(result.people, [
            SharedPerson("ana@example.com", "Ana Rossi", "2026-12-04", "Ana"),
            SharedPerson("bo@example.com", "", "2026-12-05", ""),
            SharedPerson("yi@example.com", "Yiğit Öz", "2026-12-06", "Yiğit"),
        ])
        self.assertEqual(result.skipped, [])

    def test_greeting_uses_the_first_name_or_else_the_address(self):
        from email_sender.templates import parse_template, render
        template = parse_template("Subject: Hi $first_name\n\nHi $first_name ($name)\n")
        entries = [{"first_name": "Mary Ann", "last_name": "Lee", "email": "mal@example.com"},
                   {"last_name": "Rossi", "email": "rossi.family@example.com"},
                   {"email": "bo.k+news@example.com"}]
        greetings = [render(template, p.to_recipient()).text for p in parse_people(as_file(entries)).people]
        self.assertEqual(greetings, ["Hi Mary Ann (Mary Ann Lee)\n", "Hi rossi.family (Rossi)\n", "Hi bo.k (bo.k)\n"])

    def test_bad_entries_are_skipped_and_reported(self):
        result = parse_people(as_file([{"email": "nope"}, {"first_name": "X"}, {"email": 5}, PEOPLE[0], PEOPLE[0]]))
        self.assertEqual(len(result.people), 1)
        self.assertEqual(len(result.skipped), 4)

    def test_line_breaks_in_names_are_removed(self):
        result = parse_people(as_file([{"email": "a@example.com", "first_name": "A\r\nBcc: x@example.com"}]))
        self.assertEqual(result.people[0].name, "A Bcc: x@example.com")

    def test_unexpected_content_is_refused(self):
        for raw in (b"", b"{", b"[]", b'{"subscribers": {}}', b'{"subscribers": ["a@example.com"]}', b"\xff\xfe",
                    b'{"subscribers": [{"email": "a@example.com", "email": "b@example.com"}]}'):
            with self.subTest(raw=raw), self.assertRaises(SharedListError):
                parse_people(raw)

    def test_removing_keeps_everything_else_byte_for_byte(self):
        for newline in ("\r\n", "\n"):
            raw = as_file(PEOPLE, newline)
            self.assertEqual(without_person(raw, " BO@example.com"), as_file([PEOPLE[0], PEOPLE[2]], newline))
        four = json.dumps({"note": "keep me", "subscribers": PEOPLE}, indent=4).encode()
        self.assertEqual(without_person(four, "bo@example.com"),
                         json.dumps({"note": "keep me", "subscribers": [PEOPLE[0], PEOPLE[2]]}, indent=4).encode())

    def test_every_copy_of_the_person_is_removed(self):
        raw = as_file([PEOPLE[0], PEOPLE[2], {"email": "ANA@example.com"}])
        self.assertEqual(without_person(raw, "ana@example.com"), as_file([PEOPLE[2]]))

    def test_removing_the_last_person_and_an_unknown_person(self):
        self.assertEqual(parse_people(without_person(as_file([PEOPLE[0]]), "ana@example.com")).people, [])
        self.assertIsNone(without_person(as_file(PEOPLE), "an@example.com"))


    def test_adding_keeps_everything_else_byte_for_byte(self):
        day = date(2026, 12, 12)
        new = {"first_name": "Çağ", "last_name": "Su", "email": "new@example.com", "subscription_date": "2026-12-12"}
        for newline in ("\r\n", "\n"):
            raw = as_file(PEOPLE, newline)
            added = with_person(raw, " New@Example.com", "Çağ", " Su\r\n", day)
            self.assertEqual(added, as_file([*PEOPLE, new], newline))
            self.assertEqual(without_person(added, "new@example.com"), raw)  # adding and removing leaves no trace
        self.assertEqual(with_person(as_file([]), "new@example.com", day=day),
                         as_file([{"email": "new@example.com", "subscription_date": "2026-12-12"}]))
        self.assertIsNone(with_person(as_file(PEOPLE), "BO@example.com"))


class RepositoryTests(FakeRemoteTestCase):
    def setUp(self):
        super().setUp()
        self.shared = SharedList(self.settings)
        self.downloads = self.base / "downloads"
        self.downloads.mkdir()
        patcher = mock.patch.object(tempfile, "tempdir", str(self.downloads))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pull_gets_the_newest_list_and_leaves_nothing_behind(self):
        self.assertEqual(len(self.shared.pull().people), 3)
        self.teammate_writes(as_file(PEOPLE[:1]))
        before = self.commit_count()
        self.assertEqual([p.email for p in self.shared.pull().people], ["ana@example.com"])
        self.assertEqual(self.commit_count(), before)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_other_files_are_never_downloaded(self):
        folder = self.base / "peek"
        self.shared._download(str(folder))
        secret = self.git("rev-parse", f"main:{SECRET_FILE}", cwd=self.remote).decode().strip()
        missing = self.git("rev-list", "--objects", "--all", "--missing=print", cwd=folder).decode()
        self.assertIn(f"?{secret}", missing)

    def test_remove_changes_only_that_person(self):
        before = self.commit_count()
        found, now = self.shared.remove("bo@example.com")
        self.assertTrue(found)
        self.assertEqual([p.email for p in now.people], ["ana@example.com", "yi@example.com"])
        self.assertEqual(self.remote_file(), as_file([PEOPLE[0], PEOPLE[2]]))
        self.assertEqual(self.remote_file(SECRET_FILE), b"top-secret\n")
        self.assertEqual(self.commit_count(), before + 1)
        changed = self.git("diff", "--name-only", "main~1", "main", cwd=self.remote).decode().split()
        self.assertEqual(changed, [LIST_FILE])
        message = self.git("log", "-1", "--format=%B", "main", cwd=self.remote).decode().strip()
        self.assertEqual(message, COMMIT_MESSAGE)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_add_changes_only_that_file_and_ignores_people_already_there(self):
        before = self.commit_count()
        added, now = self.shared.add("new@example.com", "New", "Person")
        self.assertTrue(added)
        self.assertEqual(now.people[-1].name, "New Person")
        self.assertTrue(self.remote_file().startswith(as_file(PEOPLE)[:-12]))
        changed = self.git("diff", "--name-only", "main~1", "main", cwd=self.remote).decode().split()
        self.assertEqual(changed, [LIST_FILE])
        self.assertEqual(self.git("log", "-1", "--format=%B", "main", cwd=self.remote).decode().strip(), ADD_MESSAGE)
        self.assertFalse(self.shared.add("NEW@example.com")[0])
        self.assertEqual(self.commit_count(), before + 1)
        with self.assertRaises(SharedListError):
            self.shared.add("not an address")

    def test_removing_someone_who_is_not_there_changes_nothing(self):
        before = self.commit_count()
        self.assertFalse(self.shared.remove("nobody@example.com")[0])
        self.assertEqual(self.commit_count(), before)

    def test_a_teammates_change_at_the_same_moment_is_kept(self):
        new = {"email": "new@example.com", "subscription_date": "2026-12-12"}
        real_push, calls = self.shared._push, []

        def push_after_teammate(*args):
            calls.append(1)
            if len(calls) == 1:
                self.teammate_writes(as_file([*PEOPLE, new]))
            real_push(*args)

        with mock.patch.object(self.shared, "_push", push_after_teammate):
            self.assertTrue(self.shared.remove("bo@example.com")[0])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.remote_file(), as_file([PEOPLE[0], PEOPLE[2], new]))

    def test_problems_give_clear_messages(self):
        for settings, text in (
            (SharedSettings((self.base / "missing.git").as_uri(), LIST_FILE, "main"), "No access"),
            (SharedSettings(self.settings.repo, "nope.json", "main"), "no file 'nope.json'"),
            (SharedSettings(self.settings.repo, "Accounts", "main"), "isn't a normal file"),
            (SharedSettings(self.settings.repo, LIST_FILE, "other"), "no 'other' branch"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(SharedListError, text):
                SharedList(settings).pull()
        with mock.patch("subprocess.run", side_effect=FileNotFoundError), \
                self.assertRaisesRegex(SharedListError, "Git isn't installed"):
            self.shared.pull()

    def test_a_broken_file_is_never_rewritten(self):
        self.teammate_writes(b'{"subscribers": [')
        before = self.commit_count()
        with self.assertRaisesRegex(SharedListError, "isn't valid JSON"):
            self.shared.remove("ana@example.com")
        self.assertEqual(self.commit_count(), before)


if __name__ == "__main__":
    unittest.main()
