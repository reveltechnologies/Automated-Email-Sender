import html as html_lib
import re
import smtplib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from email.message import EmailMessage
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from email_sender.recipients import Recipient
from email_sender.inbox import classify
from email_sender.sender import SendLog, build_message, open_smtp, send_all
from email_sender.templates import RenderedEmail

from .helpers import FakeSMTP, make_settings


def message_for(email, name=""):
    settings = make_settings()
    recipient = Recipient(email, name)
    return recipient, build_message(settings, recipient, RenderedEmail("Hello", "Body\n"))


class OpenSmtpTests(unittest.TestCase):
    def test_hang_up_during_login_is_reported_as_a_login_failure(self):
        closed = []

        class HangsUpOnLogin:
            def __init__(self, *args, **kwargs):
                pass

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def login(self, user, password):
                raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

            def close(self):
                closed.append(True)

        settings = make_settings(smtp_security="starttls")
        with mock.patch("smtplib.SMTP", HangsUpOnLogin):
            with self.assertRaises(smtplib.SMTPAuthenticationError):
                open_smtp(settings)
        self.assertEqual(closed, [True])


class BuildMessageTests(unittest.TestCase):
    def test_one_recipient_per_message_with_unsubscribe(self):
        _, msg = message_for("ana@example.com", "Ana Rossi")
        self.assertEqual(msg["To"], "Ana Rossi <ana@example.com>")
        self.assertIsNone(msg["Cc"])
        self.assertIsNone(msg["Bcc"])
        self.assertEqual(msg["From"], "Example Team <team@example.com>")
        self.assertEqual(msg["List-Unsubscribe"], "<mailto:unsubscribe@example.com?subject=unsubscribe>")
        body = msg.get_body(("plain",)).get_content()
        self.assertTrue(body.startswith("Body\n"))
        self.assertIn("unsubscribe@example.com", body)

    def test_every_html_email_has_a_working_unsubscribe_button(self):
        rendered = RenderedEmail("Hello", "Body\n", "<html><body><p>Hi</p></body></html>")
        html = build_message(make_settings(), Recipient("a@example.com"), rendered).get_body(("html",)).get_content()
        link = re.search(r'<a href="(mailto:[^"]+)"[^>]*>Unsubscribe</a>', html)[1]
        self.assertLess(html.index(">Unsubscribe</a>"), html.index("</body>"))
        parts = urlsplit(html_lib.unescape(link))
        self.assertEqual(parts.path, "unsubscribe@example.com")
        # What the button creates is recognised by the mailbox check.
        reply = EmailMessage()
        reply["From"], reply["Subject"] = "a@example.com", parse_qs(parts.query)["subject"][0]
        reply.set_content(parse_qs(parts.query)["body"][0])
        self.assertEqual(classify(reply)[0], "clear")

    def test_our_own_button_in_a_reply_is_not_a_request(self):
        ours = build_message(make_settings(), Recipient("a@example.com"),
                             RenderedEmail("Hello", "Body\n", "<html><body><p>Hi</p></body></html>"))
        reply = EmailMessage()
        reply["From"], reply["Subject"] = "a@example.com", "Re: Hello"
        reply.set_content("<div>Thanks!</div>" + ours.get_body(("html",)).get_content(), subtype="html")
        self.assertEqual(classify(reply)[0], "")

    def test_plain_text_template_is_sent_as_text_only(self):
        text = "Hi <b>Bo</b>,\n\nSee https://example.com/a?x=1&y=2.\n"
        msg = build_message(make_settings(), Recipient("a@example.com"), RenderedEmail("Hello", text))
        self.assertFalse(msg.is_multipart())
        self.assertEqual(msg.get_content_type(), "text/plain")
        self.assertIsNone(msg.get_body(("html",)))
        body = msg.get_body(("plain",)).get_content()
        self.assertTrue(body.startswith(text))
        self.assertIn("unsubscribe@example.com", body)  # how to unsubscribe is still written in the email
        self.assertIn("List-Unsubscribe", msg)

    def test_html_part_gets_footer_inside_body(self):
        settings = make_settings()
        msg = build_message(settings, Recipient("a@example.com"),
                            RenderedEmail("Hi", "Body\n", "<html><body><p>Hi</p></body></html>"))
        html = msg.get_body(("html",)).get_content()
        self.assertIn("unsubscribe@example.com", html)
        self.assertTrue(html.rstrip().endswith("</body></html>"))

    def test_header_injection_is_rejected(self):
        with self.assertRaises(ValueError):
            build_message(make_settings(), Recipient("a@example.com"),
                          RenderedEmail("Hi\r\nBcc: victim@example.com", "Body\n"))


class SendAllTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = SendLog(Path(self.tmp.name) / "state" / "sent_log.csv")
        self.messages = [message_for(f"user{i}@example.com") for i in range(3)]

    def run_send(self, server):
        return send_all(make_settings(), self.messages, campaign="welcome", log=self.log,
                        delay=0, connect=server, progress=lambda _: None)

    def test_sends_each_and_logs(self):
        server = FakeSMTP()
        report = self.run_send(server)
        self.assertEqual(report.sent, 3)
        self.assertEqual(len(server.sent), 3)
        self.assertTrue(server.closed)
        self.assertEqual(self.log.sent_to("welcome"), {f"user{i}@example.com" for i in range(3)})
        self.assertEqual(self.log.sent_to("other-campaign"), set())

    def test_refused_recipient_is_skipped_not_fatal(self):
        report = self.run_send(FakeSMTP(refuse={"user1@example.com"}))
        self.assertEqual(report.sent, 2)
        self.assertEqual([email for email, _ in report.failed], ["user1@example.com"])
        self.assertNotIn("user1@example.com", self.log.sent_to("welcome"))

    def test_should_stop_halts_between_messages(self):
        server = FakeSMTP()
        results = []
        report = send_all(make_settings(), self.messages, campaign="welcome", log=self.log, delay=0,
                          connect=server, progress=lambda _: None,
                          on_result=lambda r, result, detail: results.append((r.email, result)),
                          should_stop=lambda: len(server.sent) >= 2)
        self.assertTrue(report.stopped)
        self.assertEqual(report.sent, 2)
        self.assertEqual(results, [("user0@example.com", "sent"), ("user1@example.com", "sent")])
        self.assertTrue(server.closed)

    def test_summary_per_campaign(self):
        self.log.record("welcome", "a@example.com", "sent")
        self.log.record("welcome", "b@example.com", "failed", "550")
        self.log.record("welcome", "b@example.com", "sent")  # retried successfully
        self.log.record("welcome", "c@example.com", "failed", "550")
        self.log.record("update", "a@example.com", "sent")
        summary = {s["campaign"]: s for s in self.log.summary()}
        self.assertEqual((summary["welcome"]["sent"], summary["welcome"]["failed"]), (2, 1))
        self.assertEqual((summary["update"]["sent"], summary["update"]["failed"]), (1, 0))
        self.assertEqual(SendLog(Path(self.tmp.name) / "none.csv").summary(), [])

    def test_runs_group_sends_by_campaign_and_pause(self):
        self.log.path.parent.mkdir(parents=True, exist_ok=True)
        self.log.path.write_text(
            "timestamp,campaign,email,result,detail\n"
            "2026-12-29T23:00:00+00:00,old,z@example.com,sent,\n"           # before `since`
            "2026-12-30T08:00:00+00:00,welcome,a@example.com,sent,\n"
            "2026-12-30T08:01:00+00:00,welcome,b@example.com,failed,550\n"
            "2026-12-30T08:02:00+00:00,welcome,c@example.com,sent,\n"
            "2026-12-30T09:00:00+00:00,welcome,b@example.com,sent,\n"       # an hour later: a new run
            "2026-12-30T09:05:00+00:00,update,a@example.com,sent,\n"
            "not a time,update,d@example.com,sent,\n", encoding="utf-8")
        runs = self.log.runs(datetime(2026, 12, 30, tzinfo=timezone.utc))
        self.assertEqual([(r["campaign"], r["start"][11:16], r["end"][11:16], r["sent"], r["failed"]) for r in runs], [
            ("welcome", "08:00", "08:02", 2, 1),
            ("welcome", "09:00", "09:00", 1, 0),
            ("update", "09:05", "09:05", 1, 0),
        ])
        self.assertNotIn("@", repr(runs))  # counts only, never addresses
        self.assertEqual(SendLog(Path(self.tmp.name) / "none.csv").runs(datetime.now(timezone.utc)), [])

    def test_connection_loss_stops_and_can_resume(self):
        server = FakeSMTP(disconnect_after=1)
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            self.run_send(server)
        self.assertTrue(server.closed)
        self.assertEqual(self.log.sent_to("welcome"), {"user0@example.com"})


if __name__ == "__main__":
    unittest.main()
