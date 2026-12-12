import imaplib
import os
import tempfile
import unittest
from email import message_from_bytes, policy
from pathlib import Path
from unittest import mock

from email_sender.blocklist import DoNotEmail
from email_sender.config import KEYS, ConfigError, InboxSettings, load_inbox_settings
from email_sender.inbox import InboxError, check_requests, classify, find_requests, own_words

from .fake_inbox import FOOTER, QUOTED, FakeInbox, mail

SETTINGS = InboxSettings("imap.example.com", "team@example.com", "secret", "team@example.com")


def kind(raw):
    return classify(message_from_bytes(raw, policy=policy.default))[0]


class ClassifyTests(unittest.TestCase):
    def test_clear_requests(self):
        for raw in (
            mail("a@example.com", "unsubscribe"),
            mail("a@example.com", "Unsubscribe", "sent from my phone"),
            mail("a@example.com", text="Unsubscribe" + QUOTED),
            mail("a@example.com", text="\nplease unsubscribe me!\n\nThanks\nAna\n" + QUOTED),
            mail("a@example.com", html="<div dir=ltr>Unsubscribe</div><br><div class=\"gmail_quote\">On ... " + FOOTER + "</div>"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(kind(raw), "clear")

    def test_our_own_quoted_footer_never_counts(self):
        wrapped = "Thanks, works great!\n\nOn Mon, 1 Dec 2026 at 10:00, Example Team\n<team@example.com> wrote:\n\n" + FOOTER
        for raw in (
            mail("a@example.com", text="Thanks, works great!\n" + QUOTED),
            mail("a@example.com", text=wrapped),
            mail("a@example.com", text="Super!\n\nAm 01.12.2026 um 10:00 schrieb Example Team:\n\n" + FOOTER),
            mail("a@example.com", text="Nice\n\n-----Original Message-----\nFrom: Example Team\n" + FOOTER),
            mail("a@example.com", text="Nice\n\nan unknown quote line\nHi Ana,\n\n--\n" + FOOTER),
            mail("a@example.com", html="<p>Thanks!</p><blockquote>" + FOOTER + "</blockquote>"),
            mail("a@example.com", text=QUOTED),
            mail("a@example.com", text=""),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(kind(raw), "")

    def test_own_words_above_a_wrapped_quote_line_are_kept(self):
        raw = mail("a@example.com", text="unsubscribe\n\nOn Mon, 1 Dec 2026, Example Team\n<team@example.com> wrote:\n> Hi\n")
        self.assertEqual(own_words(message_from_bytes(raw, policy=policy.default)), "unsubscribe")
        self.assertEqual(kind(mail("a@example.com", text="On second thought, unsubscribe me\n" + QUOTED)), "review")

    def test_anything_less_certain_is_left_for_a_person(self):
        for text in ("Please don't unsubscribe me, I love it", "How do I unsubscribe?", "Could you remove me from this?",
                     "Stop emailing me", "please delete my data", "Ich möchte mich abmelden", "no more emails please"):
            with self.subTest(text=text):
                self.assertEqual(kind(mail("a@example.com", text=text + "\n" + QUOTED)), "review")

    def test_faked_senders_and_automatic_replies(self):
        fake = {"Authentication_Results": "mx.google.com; spf=fail; dmarc=fail (p=NONE) header.from=example.com"}
        self.assertEqual(kind(mail("a@example.com", "unsubscribe", **fake)), "review")
        self.assertEqual(kind(mail("a@example.com", "unsubscribe", Auto_Submitted="auto-replied")), "")

    def test_odd_messages_do_not_crash(self):
        self.assertEqual(kind(b"From: a@example.com\nContent-Type: text/plain; charset=nope\n\nunsubscribe\n"), "clear")
        self.assertEqual(kind(b"From: a@example.com\nContent-Type: image/png\n\n\x00\xff"), "")
        self.assertEqual(kind(b""), "")


class InboxTests(unittest.TestCase):
    KNOWN = {"ana@example.com", "bo@example.com", "team@example.com"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.blocklist = DoNotEmail(Path(tmp.name) / "do_not_email.json")
        self.inbox = FakeInbox()

    def check(self, known=None):
        return [(r.email, r.kind) for r in check_requests(SETTINGS, known or self.KNOWN, self.blocklist, self.inbox)]

    def blocked(self):
        return self.blocklist.matching(self.KNOWN | {"stranger@example.com"})

    def test_clear_requests_are_blocked_and_the_rest_is_shown(self):
        self.inbox.add(mail("Ana <Ana@Example.com>", "unsubscribe"), age=50)
        self.inbox.add(mail("bo@example.com", text="how do I unsubscribe?" + QUOTED), age=40)
        self.inbox.add(mail("stranger@example.com", "Unsubscribe"), age=30)
        self.assertEqual(self.check(), [("stranger@example.com", "unknown"), ("bo@example.com", "review"),
                                        ("ana@example.com", "clear")])
        self.assertEqual(self.blocked(), {"ana@example.com"})
        self.assertTrue(self.inbox.logged_out)

    def test_unrelated_mail_is_never_opened(self):
        self.inbox.add(mail("bank@example.com", "Your statement", "private. unsubscribe here"))
        self.inbox.add(mail("shop@example.com", "Unsubscribe from winter! Sale", "private"))
        self.inbox.add(mail("diana@example.com", "Hi", "private, unsubscribe"))  # contains "ana@example.com"
        self.inbox.add(mail("ana@example.com", "Lunch?", "private"))
        self.inbox.add(mail("team@example.com", "unsubscribe", "our own mail"))
        self.assertEqual(self.check(), [])
        self.assertNotIn("whole", [what for what, _ in self.inbox.fetched])

    def test_spam_folder_and_servers_other_than_gmail(self):
        self.inbox.add(mail("ana@example.com", "unsubscribe"), folder=1)
        self.assertEqual(self.check(), [("ana@example.com", "clear")])
        self.inbox = FakeInbox(gmail=False)
        self.inbox.add(mail("bo@example.com", "unsubscribe"))
        self.assertEqual(self.check(), [("bo@example.com", "clear")])

    def test_allowing_someone_again_ignores_the_old_request_but_not_a_new_one(self):
        self.inbox.add(mail("ana@example.com", "unsubscribe"), age=100)
        self.check()
        self.blocklist.remove("ana@example.com")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.blocked(), set())
        self.inbox.add(mail("ana@example.com", "unsubscribe"), age=-5)
        self.assertEqual(self.check(), [("ana@example.com", "clear")])
        self.assertEqual(self.blocked(), {"ana@example.com"})

    def test_people_already_deleted_do_not_come_back(self):
        self.inbox.add(mail("ana@example.com", "unsubscribe"))
        self.check()
        self.assertEqual(self.check(known={"bo@example.com"}), [])

    def test_many_people(self):
        known = {f"p{i}@example.com" for i in range(105)}
        for i in (0, 19, 20, 104):
            self.inbox.add(mail(f"p{i}@example.com", text="unsubscribe" + QUOTED))
        self.assertEqual(len(self.check(known)), 4)

    def test_problems_give_clear_messages(self):
        for error in (OSError("no network"), imaplib.IMAP4.error("bad"), InboxError("login")):
            self.inbox.error = error
            with self.subTest(error=error), self.assertRaises(InboxError):
                find_requests(SETTINGS, self.KNOWN, self.inbox)


class SettingsTests(unittest.TestCase):
    def test_off_unless_set_and_uses_the_sending_login(self):
        env = {k: v for k, v in os.environ.items() if k not in KEYS}
        env.update(SENDER_EMAIL="team@example.com", SMTP_HOST="smtp.example.com", SMTP_USERNAME="login@example.com",
                   SMTP_PASSWORD="secret")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(load_inbox_settings(None))
            os.environ["IMAP_HOST"] = "imap.example.com"
            found = load_inbox_settings(None)
            self.assertEqual((found.host, found.username, found.password), ("imap.example.com", "login@example.com", "secret"))
            self.assertNotIn("secret", repr(found))
            os.environ["IMAP_HOST"] = "https://imap.example.com/"
            with self.assertRaises(ConfigError):
                load_inbox_settings(None)


if __name__ == "__main__":
    unittest.main()
