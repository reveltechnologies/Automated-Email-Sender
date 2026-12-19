import contextlib
import email
import html
import io
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from email_sender.campaign import build_test_message
from email_sender.cli import main
from email_sender.config import KEYS, ConfigError, UnsubscribePage, load_settings, load_unsubscribe_page
from email_sender.inbox import classify
from email_sender.recipients import Recipient
from email_sender.sender import build_message
from email_sender.templates import RenderedEmail, TemplateError, parse_template, render
from email_sender.unsubscribe_page import PageError, fetch_used_codes, link_for, read_key, used_by

from .fake_page import SECRET, click_unsubscribe, start_page, visit
from .helpers import FakeSMTP, make_settings

PAGE = UnsubscribePage("https://unsubscribe.example.workers.dev", SECRET)


class OnlinePageTests(unittest.TestCase):
    def test_opening_the_link_changes_nothing_and_the_button_unsubscribes(self):
        page = start_page(self)
        link = link_for(page, "Ana@Example.com")
        status, text, headers = visit(link)
        self.assertEqual(status, 200)
        self.assertIn("Yes, unsubscribe me", text)
        self.assertIn("Example &#60;Team&#62;", text)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        visit(link, "HEAD")
        self.assertEqual(fetch_used_codes(page), {})

        click_unsubscribe(link)
        used = fetch_used_codes(page)
        found = used_by(page, used, ["ana@example.com", "bo@example.com"])
        self.assertEqual(list(found), ["ana@example.com"])
        self.assertAlmostEqual(found["ana@example.com"], time.time(), delta=30)
        time.sleep(0.02)
        click_unsubscribe(link)  # again, after signing up again: the newer time counts
        self.assertGreater(used_by(page, fetch_used_codes(page), ["ana@example.com"])["ana@example.com"], found["ana@example.com"])

    def test_gmails_own_unsubscribe_link(self):
        page = start_page(self)
        status, _, _ = visit(link_for(page, "ana@example.com"), "POST", b"List-Unsubscribe=One-Click",
                             {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((status, len(fetch_used_codes(page))), (200, 1))

    def test_wrong_links_and_keys_are_refused(self):
        page = start_page(self)
        link = link_for(page, "ana@example.com")
        for bad in (link[:-1], link[:-1] + ("0" if link[-1] != "0" else "1"), link + "0", page.url + "/", page.url + "/u/" + "0" * 48):
            self.assertEqual(visit(bad, "POST", b"")[0], 404, bad)
        self.assertEqual(visit(link, "PUT", b"")[0], 405)
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer " + "0" * 64}):
            self.assertEqual(visit(page.url + "/api/unsubscribed", headers=headers)[0], 401)
        self.assertEqual(fetch_used_codes(page), {})
        with self.assertRaisesRegex(PageError, "READ_KEY"):
            fetch_used_codes(UnsubscribePage(page.url, "f" * 64))

    def test_more_codes_than_fit_in_one_answer(self):
        page = start_page(self)
        everyone = [f"user{i}@example.com" for i in range(1003)]
        for address in everyone:
            visit(link_for(page, address), "POST", b"")
        self.assertEqual(set(used_by(page, fetch_used_codes(page), everyone)), set(everyone))

    def test_missing_settings_and_unreachable_page_are_explained(self):
        page = start_page(self, NO_DB="1")
        self.assertIn("Not set up yet", visit(link_for(page, "a@example.com"))[1])
        with self.assertRaisesRegex(PageError, "DB or READ_KEY"):
            fetch_used_codes(page)
        with self.assertRaisesRegex(PageError, "can't be reached"):
            fetch_used_codes(UnsubscribePage("http://127.0.0.1:9", SECRET))


class LinkInEmailTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings(unsubscribe_page=PAGE)
        self.link = link_for(PAGE, "ana@example.com")

    def test_button_text_and_headers_use_the_personal_link(self):
        msg = build_message(self.settings, Recipient("ana@example.com"),
                            RenderedEmail("Héllo", "Body\n", "<html><body><p>Hi</p></body></html>"))
        raw = msg.as_bytes().decode("ascii")
        self.assertIn(f"List-Unsubscribe: <{self.link}>,\n <mailto:unsubscribe@example.com?subject=unsubscribe>\n", raw)
        self.assertIn("List-Unsubscribe-Post: List-Unsubscribe=One-Click\n", raw)
        self.assertEqual(" ".join(email.message_from_string(raw)["List-Unsubscribe"].split()),
                         f"<{self.link}>, <mailto:unsubscribe@example.com?subject=unsubscribe>")
        self.assertIn(self.link, msg.get_body(("plain",)).get_content())
        button = re.search(r'<a href="([^"]+)"[^>]*>Unsubscribe</a>', msg.get_body(("html",)).get_content())[1]
        self.assertEqual(html.unescape(button), self.link)
        self.assertNotIn("ana", self.link)

    def test_links_are_personal_and_stay_the_same(self):
        self.assertEqual(link_for(PAGE, " ANA@example.com"), self.link)
        self.assertNotEqual(link_for(PAGE, "bo@example.com"), self.link)
        self.assertNotIn(SECRET, read_key(SECRET))

    def test_test_email_never_contains_the_sample_persons_link(self):
        template = parse_template("Subject: Hi\n\nBody\n", None, "t", "h")
        raw = build_test_message(self.settings, template, Recipient("ana@example.com", "Ana"), "me@example.com").as_string()
        self.assertNotIn(self.link.rpartition("/")[2], raw)
        self.assertIn(link_for(PAGE, "me@example.com"), raw)

    def test_quoted_footer_in_a_reply_is_not_a_request(self):
        ours = build_message(self.settings, Recipient("ana@example.com"),
                             RenderedEmail("Hello", "Body\n", "<html><body><p>Hi</p></body></html>"))
        for part, subtype in (("plain", "plain"), ("html", "html")):
            reply = email.message.EmailMessage()
            reply["From"], reply["Subject"] = "ana@example.com", "Re: Hello"
            reply.set_content("Thanks!\n" + ours.get_body((part,)).get_content(), subtype=subtype)
            self.assertEqual(classify(reply)[0], "", part)


class OwnLinkPlaceTests(unittest.TestCase):
    """Templates that say where the unsubscribe link goes."""

    BODY = '<html><body><p>Hi $first_name</p><a href="$unsubscribe_url" target="_blank">Unsubscribe</a></body></html>'

    def build(self, settings, to="ana@example.com"):
        template = parse_template("Subject: Hi\n\nBody\n", self.BODY)
        return build_message(settings, Recipient(to, "Ana"), render(template, Recipient(to, "Ana")))

    def test_link_is_filled_in_there_and_no_button_is_added(self):
        for settings, start in ((make_settings(unsubscribe_page=PAGE), link_for(PAGE, "ana@example.com")),
                                (make_settings(), "mailto:unsubscribe@example.com?subject=unsubscribe")):
            msg = self.build(settings)
            body = msg.get_body(("html",)).get_content()
            links = re.findall(r'<a href="([^"]+)"[^>]*>Unsubscribe</a>', body)
            self.assertEqual(len(links), 1)
            self.assertTrue(html.unescape(links[0]).startswith(start), links)
            self.assertNotIn("unsubscribe-address", body)
            self.assertNotIn("You are receiving", body)
            self.assertIn("You are receiving", msg.get_body(("plain",)).get_content())

    def test_test_email_uses_the_test_address(self):
        template = parse_template("Subject: Hi\n\nBody\n", self.BODY)
        msg = build_test_message(make_settings(unsubscribe_page=PAGE), template, Recipient("ana@example.com"), "me@example.com")
        body = msg.get_body(("html",)).get_content()
        self.assertIn(link_for(PAGE, "me@example.com"), body)
        self.assertNotIn(link_for(PAGE, "ana@example.com"), body)

    def test_placeholder_that_would_not_give_a_working_link_is_refused(self):
        for bad in ("<p>$unsubscribe_url</p>", '<!-- <a href="$unsubscribe_url">x</a> -->', '<a href="https://example.com/$unsubscribe_url">x</a>'):
            with self.assertRaisesRegex(TemplateError, "as the address of a link", msg=bad):
                parse_template("Subject: Hi\n\nBody\n", bad)
        with self.assertRaises(TemplateError):  # only for the HTML version
            parse_template("Subject: Hi\n\n$unsubscribe_url\n")

    def test_quoted_link_in_a_reply_is_not_a_request(self):
        for settings in (make_settings(unsubscribe_page=PAGE), make_settings()):
            reply = email.message.EmailMessage()
            reply["From"], reply["Subject"] = "ana@example.com", "Re: Hi"
            reply.set_content("<p>Thanks!</p>" + self.build(settings).get_body(("html",)).get_content(), subtype="html")
            self.assertEqual(classify(reply)[0], "")
            reply.set_content("<p>unsubscribe</p>" + self.build(settings).get_body(("html",)).get_content(), subtype="html")
            self.assertEqual(classify(reply)[0], "clear")
        reply.set_content(f"Thanks!\n\nUnsubscribe <{link_for(PAGE, 'ana@example.com')}>\n")
        self.assertEqual(classify(reply)[0], "")


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = self.root / ".env"
        patcher = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in KEYS}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, text):
        self.env.write_text("SENDER_EMAIL=team@example.com\n" + text, encoding="utf-8")

    def test_off_until_the_address_is_set(self):
        self.write(f"UNSUBSCRIBE_SECRET={SECRET}\n")
        self.assertIsNone(load_settings(self.env, require_smtp=False).unsubscribe_page)
        self.write(f"UNSUBSCRIBE_SECRET={SECRET}\nUNSUBSCRIBE_URL=https://u.example.workers.dev/\n")
        page = load_settings(self.env, require_smtp=False).unsubscribe_page
        self.assertEqual(page, UnsubscribePage("https://u.example.workers.dev", SECRET))
        self.assertNotIn(SECRET, repr(page))

    def test_bad_settings_are_refused(self):
        for url in ("http://u.example.com", "u.example.com", "https://me:pw@u.example.com", "https://u.example.com/u/abc",
                    "https://u.example.com?x=1", "https://u.example.com:port", "https://"):
            self.write(f"UNSUBSCRIBE_SECRET={SECRET}\nUNSUBSCRIBE_URL={url}\n")
            with self.assertRaises(ConfigError, msg=url):
                load_unsubscribe_page(self.env)
        for secret in ("", "short"):
            self.write(f"UNSUBSCRIBE_SECRET={secret}\nUNSUBSCRIBE_URL=https://u.example.com\n")
            with self.assertRaisesRegex(ConfigError, "unsubscribe-key"):
                load_unsubscribe_page(self.env)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_key_command_creates_the_secret_once(self):
        self.assertEqual(self.run_cli("unsubscribe-key", "--env-file", str(self.env))[0], 1)  # no .env yet
        self.env.write_bytes(b"SENDER_EMAIL=team@example.com\r\nSENDER_NAME=Team")
        code, first, err = self.run_cli("unsubscribe-key", "--env-file", str(self.env))
        self.assertEqual(code, 0, err)
        raw = self.env.read_bytes()
        self.assertTrue(raw.startswith(b"SENDER_EMAIL=team@example.com\r\nSENDER_NAME=Team\r\n"))
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))
        self.assertNotIn(first.strip().encode(), raw)
        self.assertEqual(self.run_cli("unsubscribe-key", "--env-file", str(self.env))[1], first)
        self.assertEqual(self.env.read_bytes(), raw)

    def test_command_line_send_respects_the_button_and_stops_if_the_page_is_unreachable(self):
        page = start_page(self)
        people, template = self.root / "p.csv", self.root / "t.txt"
        people.write_text("email\nana@example.com\nbo@example.com\n", encoding="utf-8")
        template.write_text("Subject: Hi\n\nHello\n", encoding="utf-8")
        smtp = "SMTP_HOST=s.example.com\nSMTP_USERNAME=u\nSMTP_PASSWORD=p\n"
        args = ("-t", str(template), "-r", str(people), "--send", "--yes", "--delay", "0",
                "--env-file", str(self.env), "--log", str(self.root / "state" / "log.csv"))
        server = FakeSMTP()
        with mock.patch("email_sender.cli.open_smtp", server):
            self.write(f"{smtp}UNSUBSCRIBE_SECRET={SECRET}\nUNSUBSCRIBE_URL=http://127.0.0.1:9\n")
            code, _, err = self.run_cli(*args)
            self.assertEqual((code, server.sent), (1, []))
            self.assertIn("can't be reached", err)
            click_unsubscribe(link_for(page, "ana@example.com"))
            self.write(f"{smtp}UNSUBSCRIBE_SECRET={SECRET}\nUNSUBSCRIBE_URL={page.url}\n")
            self.assertEqual(self.run_cli(*args)[0], 0)
        self.assertEqual([m["To"] for m in server.sent], ["bo@example.com"])


if __name__ == "__main__":
    unittest.main()
