import base64
import http.client
import json
import os
import re
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from email_sender.config import KEYS
from email_sender.inbox import InboxError
from email_sender.shared_list import SharedListError
from email_sender.unsubscribe_page import link_for
from email_sender.web.server import App, make_server

from .fake_inbox import QUOTED, FakeInbox, mail
from .fake_page import click_unsubscribe, start_page
from .fake_remote import LIST_FILE, SECRET_FILE, PEOPLE as SHARED_PEOPLE, FakeRemoteTestCase, as_file
from .helpers import FakeSMTP

ENV = (
    "SENDER_EMAIL=team@example.com\n"
    "SENDER_NAME=Example Team\n"
    "SMTP_HOST=smtp.example.com\n"
    "SMTP_USERNAME=team@example.com\n"
    "SMTP_PASSWORD=secret\n"
)
PEOPLE = (
    "email,name,status,tags\n"
    "ana@example.com,Ana Rossi,subscribed,tester\n"
    "bo@example.com,<b>Bo</b>,,tester beta\n"
    "cy@example.com,Cy,,newsletter\n"
    "di@example.com,Di,unsubscribed,tester\n"
)


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clean_env = {k: v for k, v in os.environ.items() if k not in KEYS}
        patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        root = Path(self.tmp.name)
        self.root = root
        (root / ".env").write_text(ENV, encoding="utf-8")
        (root / "data").mkdir()
        (root / "data" / "recipients.csv").write_text(PEOPLE, encoding="utf-8")
        (root / "templates").mkdir()
        (root / "templates" / "welcome.txt").write_text("Subject: Hi $first_name\n\nHello $name\n", encoding="utf-8")

        self.app = App(recipients_path=root / "data" / "recipients.csv", templates_dir=root / "templates",
                       env_file=root / ".env", log_path=root / "state" / "log.csv", delay=0)
        self.smtp = FakeSMTP()
        self.app.connect = self.smtp
        self.server = make_server(self.app, 0)
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, *, token=True, host=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        all_headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if token:
            all_headers["X-Auth-Token"] = self.app.token
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        conn.request(method, path, body=data, headers=all_headers)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        try:
            parsed = json.loads(payload)
        except ValueError:
            parsed = payload
        return resp.status, parsed, resp

    def wait_for_job(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, job, _ = self.request("GET", "/api/job")
            if job["state"] != "running":
                return job
            time.sleep(0.02)
        self.fail("job did not finish")


class SecurityTests(ServerTestCase):
    def test_api_requires_token(self):
        status, body, _ = self.request("GET", "/api/status", token=False)
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/api/status", headers={"X-Auth-Token": "wrong"})
        self.assertEqual(status, 401)
        # Rejected requests that carry a body must still get a readable reply.
        status, body, _ = self.request("PUT", "/api/recipients", {"rows": [["x"] * 4] * 500}, token=False)
        self.assertEqual(status, 401)
        self.assertIn("access key", body["error"])

    def test_rejects_foreign_host_and_origin(self):
        self.assertEqual(self.request("GET", "/api/status", host="evil.example.com")[0], 403)
        self.assertEqual(self.request("GET", "/", host=f"evil.example.com:{self.port}")[0], 403)
        self.assertEqual(self.request("GET", "/api/status", headers={"Origin": "https://evil.example.com"})[0], 403)
        self.assertEqual(self.request("GET", "/api/status", headers={"Origin": f"http://localhost:{self.port}"})[0], 200)

    def test_post_must_be_json(self):
        status, _, _ = self.request("POST", "/api/preview", raw=b"subject=x",
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)
        status, _, _ = self.request("POST", "/api/preview", raw=b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_security_headers(self):
        _, _, resp = self.request("GET", "/api/status")
        self.assertIn("script-src 'self'", resp.getheader("Content-Security-Policy"))
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")

    def test_template_path_traversal_blocked(self):
        status, body, _ = self.request("GET", "/api/templates/..%2F.env")
        self.assertEqual(status, 400)
        self.assertNotIn("secret", json.dumps(body))

    def test_unknown_route(self):
        self.assertEqual(self.request("GET", "/api/nope")[0], 404)
        self.assertEqual(self.request("GET", "/etc/passwd")[0], 404)


class ApiTests(ServerTestCase):
    def test_status_hides_password(self):
        status, body, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["sender"]["email"], "team@example.com")
        self.assertTrue(body["smtp_ready"])
        self.assertNotIn("secret", json.dumps(body))

    def test_status_reports_missing_smtp(self):
        (self.root / ".env").write_text("SENDER_EMAIL=team@example.com\n", encoding="utf-8")
        body = self.request("GET", "/api/status")[1]
        self.assertFalse(body["smtp_ready"])
        self.assertIn("SMTP_HOST", body["smtp_error"])

    def test_recipients_round_trip_and_row_errors(self):
        _, data, _ = self.request("GET", "/api/recipients")
        self.assertEqual(len(data["rows"]), 4)
        data["rows"].append(["eve@example.com", "Eve", "subscribed", "tester"])
        status, saved, _ = self.request("PUT", "/api/recipients", data)
        self.assertEqual(status, 200)
        self.assertEqual(len(saved["rows"]), 5)

        saved["rows"].append(["broken", "", "", ""])
        status, body, _ = self.request("PUT", "/api/recipients", saved)
        self.assertEqual(status, 400)
        self.assertEqual(body["details"][0]["row"], 5)

        status, _, _ = self.request("PUT", "/api/recipients", data)  # stale version
        self.assertEqual(status, 409)

    def test_tags(self):
        self.assertEqual(self.request("GET", "/api/tags")[1], {"tags": ["beta", "newsletter", "tester"]})

    def test_templates(self):
        self.assertEqual(self.request("GET", "/api/templates")[1], {"templates": [{"name": "welcome", "has_html": False}]})
        status, body, _ = self.request("PUT", "/api/templates/launch",
                                       {"subject": "Launch!", "text": "Hi $first_name", "html": "", "create": True})
        self.assertEqual((status, body["subject"]), (200, "Launch!"))
        status, _, _ = self.request("PUT", "/api/templates/launch",
                                    {"subject": "x", "text": "y", "html": "", "create": True})
        self.assertEqual(status, 409)
        status, body, _ = self.request("PUT", "/api/templates/launch", {"subject": "x", "text": "$oops", "html": ""})
        self.assertEqual(status, 400)
        self.assertIn("$oops", body["error"])

    def test_preview_unsaved_content(self):
        status, body, _ = self.request("POST", "/api/preview", {
            "template": "welcome", "subject": "Hey $first_name", "text": "Unsaved $name",
            "html": "<p>$name</p>", "tags": ["tester"], "preview_email": "bo@example.com",
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["summary"], {"eligible": 2, "already_sent": 0, "to_send": 2, "from_shared": 0})
        self.assertEqual([p["email"] for p in body["pending"]], ["ana@example.com", "bo@example.com"])
        self.assertTrue(any("di@example.com" in s for s in body["skipped"]))
        msg = body["message"]
        self.assertEqual((msg["recipient"], msg["subject"]), ("bo@example.com", "Hey <b>Bo</b>"))
        self.assertTrue(msg["text"].startswith("Unsaved <b>Bo</b>"))
        self.assertIn("&lt;b&gt;Bo&lt;/b&gt;", msg["html"])
        self.assertIn("unsubscribe", msg["text"])

    def test_preview_template_error(self):
        status, body, _ = self.request("POST", "/api/preview", {"subject": "Hi", "text": "Hi $frist_name"})
        self.assertEqual(status, 400)
        self.assertIn("$frist_name", body["error"])

    def test_preview_without_list(self):
        (self.root / "data" / "recipients.csv").unlink()
        status, body, _ = self.request("POST", "/api/preview", {"subject": "Hi", "text": "Hi $first_name"})
        self.assertEqual(status, 200)
        self.assertIn("doesn't exist yet", body["list_error"])
        self.assertEqual(body["summary"]["to_send"], 0)

    def test_send_test(self):
        status, body, _ = self.request("POST", "/api/test", {"template": "welcome", "to": "me@example.com"})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.smtp.sent), 1)
        self.assertEqual(self.smtp.sent[0]["To"], "me@example.com")
        self.assertEqual(self.smtp.sent[0]["Subject"], "[TEST] Hi Ana")
        self.assertEqual(self.request("GET", "/api/history")[1], {"campaigns": []})  # tests aren't logged

    def test_send_test_needs_valid_address(self):
        self.assertEqual(self.request("POST", "/api/test", {"template": "welcome", "to": "nope"})[0], 400)


class SendJobTests(ServerTestCase):
    def test_send_whole_group_then_nothing_left(self):
        status, body, _ = self.request("POST", "/api/send", {"template": "welcome", "tags": ["tester"], "expected": 5})
        self.assertEqual(status, 409)  # count doesn't match the preview
        self.assertEqual(self.smtp.sent, [])

        status, job, _ = self.request("POST", "/api/send", {"template": "welcome", "tags": ["tester"], "expected": 2})
        self.assertEqual(status, 200, job)
        job = self.wait_for_job()
        self.assertEqual((job["state"], job["sent"], job["total"]), ("done", 2, 2))
        self.assertEqual(sorted(m["To"].addresses[0].addr_spec for m in self.smtp.sent),
                         ["ana@example.com", "bo@example.com"])

        history = self.request("GET", "/api/history")[1]["campaigns"]
        self.assertEqual([(c["campaign"], c["sent"]) for c in history], [("welcome", 2)])
        status, body, _ = self.request("POST", "/api/send", {"template": "welcome", "tags": ["tester"], "expected": 0})
        self.assertEqual(status, 400)
        self.assertIn("already received", body["error"])

    def test_send_to_the_people_ticked(self):
        def preview(tags=()):
            return self.request("POST", "/api/preview", {"template": "welcome", "subject": "S", "text": "T", "tags": list(tags)})[1]

        def send(emails, tags=()):
            status, job, _ = self.request("POST", "/api/send", {"template": "welcome", "tags": list(tags), "emails": emails,
                                                                 "expected": len(emails)})
            if status == 200:
                self.wait_for_job()
            return status

        def sent():
            return [m["To"].addresses[0].addr_spec for m in self.smtp.sent]

        self.assertEqual([(p["email"], p["already"]) for p in preview()["people"]],
                         [("ana@example.com", False), ("bo@example.com", False), ("cy@example.com", False)])
        self.assertEqual(send(["Bo@example.com"]), 200)  # just one
        self.assertEqual(sent(), ["bo@example.com"])
        self.assertEqual([p["already"] for p in preview()["people"]], [False, True, False])
        self.assertEqual(send(["ana@example.com", "bo@example.com", "cy@example.com"]), 200)  # everyone, also again
        self.assertEqual(sorted(sent()[1:]), ["ana@example.com", "bo@example.com", "cy@example.com"])
        # Never anyone who unsubscribed, isn't on the list or isn't in the chosen group, and never more than ticked.
        for emails, tags in ((["ana@example.com", "di@example.com"], ()), (["new@example.com"], ()), (["cy@example.com"], ["tester"])):
            self.assertEqual(send(emails, tags), 409, emails)
        self.assertEqual(self.request("POST", "/api/send", {"template": "welcome", "emails": ["ana@example.com"], "expected": 2})[0], 409)
        for bad in ([], "ana@example.com", [1]):
            self.assertEqual(self.request("POST", "/api/send", {"template": "welcome", "emails": bad, "expected": 1})[0], 400)
        self.assertEqual(len(self.smtp.sent), 4)
        self.assertEqual(self.request("GET", "/api/history")[1]["campaigns"][0]["sent"], 3)

    def test_refused_and_connection_errors_reported(self):
        self.smtp.refuse = {"bo@example.com"}
        self.request("POST", "/api/send", {"template": "welcome", "tags": ["tester"], "expected": 2})
        job = self.wait_for_job()
        self.assertEqual((job["state"], job["sent"]), ("done", 1))
        self.assertEqual(job["failed"][0]["email"], "bo@example.com")

        self.smtp.refuse = set()
        self.smtp.disconnect_after = len(self.smtp.sent)  # next send drops the connection
        self.request("POST", "/api/send", {"template": "welcome", "campaign": "second", "expected": 3})
        job = self.wait_for_job()
        self.assertEqual(job["state"], "error")
        self.assertIn("Press Send again", job["message"])

    def test_stop(self):
        self.app.delay = 0.3
        self.request("POST", "/api/send", {"template": "welcome", "expected": 3})
        self.request("POST", "/api/job/stop", {})
        job = self.wait_for_job()
        self.assertEqual(job["state"], "stopped")
        self.assertLess(job["sent"], 3)

    def test_send_requires_saved_template(self):
        status, body, _ = self.request("POST", "/api/send", {"template": "unsaved", "expected": 3})
        self.assertEqual(status, 404)
        self.assertIn("Save it first", body["error"])


class ImportTests(ServerTestCase):
    FORM = ("Timestamp,Email address,Name\n"
            "2026/11/20 9:15,new@example.com,New Person\n"
            "2026/11/21 9:15,di@example.com,Di\n"
            "2026/11/22 9:15,cy@example.com,Cy\n"
            "2026/11/23 9:15,oops,Oops\n")

    def file_body(self, text, **extra):
        return {"file": base64.b64encode(text.encode("utf-8")).decode(), "tags": "tester", "source": "Form", **extra}

    def test_preview_changes_nothing_and_apply_merges(self):
        before = (self.root / "data" / "recipients.csv").read_bytes()
        status, preview, _ = self.request("POST", "/api/import/preview", self.file_body(self.FORM))
        self.assertEqual(status, 200)
        self.assertTrue(preview["has_header"])
        self.assertEqual(preview["mapping"], {"email": 1, "name": [2], "date": 0, "consent": None})
        self.assertEqual([p["email"] for p in preview["add"]], ["new@example.com"])
        self.assertEqual(preview["blocked"], [{"email": "di@example.com", "status": "unsubscribed"}])
        self.assertEqual(preview["update"], [{"email": "cy@example.com", "row": 2, "tags": ["tester"], "name": ""}])
        self.assertEqual(len(preview["skipped"]), 1)
        self.assertEqual((self.root / "data" / "recipients.csv").read_bytes(), before)

        status, result, _ = self.request("POST", "/api/import/apply",
                                         self.file_body(self.FORM, version=preview["version"]))
        self.assertEqual(status, 200, result)
        self.assertEqual((result["added"], result["updated"]), (1, 1))
        listing = result["list"]
        self.assertEqual(listing["columns"], ["email", "name", "status", "tags", "signed_up", "source"])
        self.assertIn(["new@example.com", "New Person", "subscribed", "tester", "2026/11/20 9:15", "Form"],
                      listing["rows"])
        self.assertIn(["di@example.com", "Di", "unsubscribed", "tester", "", ""], listing["rows"])
        self.assertTrue((self.root / "data" / "recipients.csv.bak").is_file())

    def test_apply_refuses_when_the_list_changed(self):
        _, preview, _ = self.request("POST", "/api/import/preview", {"text": "x@example.com"})
        with (self.root / "data" / "recipients.csv").open("a", encoding="utf-8") as fh:
            fh.write("zed@example.com,Zed,,\n")
        status, body, _ = self.request("POST", "/api/import/apply", {"text": "x@example.com", "version": preview["version"]})
        self.assertEqual(status, 409)
        self.assertIn("changed", body["error"])

    def test_chosen_columns_and_errors(self):
        status, body, _ = self.request("POST", "/api/import/preview",
                                       self.file_body(self.FORM, mapping={"email": 1, "name": [], "date": None}))
        self.assertEqual(status, 200)
        self.assertEqual(body["add"][0]["name"], "")
        status, body, _ = self.request("POST", "/api/import/preview", self.file_body(self.FORM, mapping={"email": 9}))
        self.assertEqual(status, 400)
        status, body, _ = self.request("POST", "/api/import/preview", {"file": "not base64!"})
        self.assertEqual(status, 400)
        status, body, _ = self.request("POST", "/api/import/preview", {"text": "  "})
        self.assertEqual(status, 400)
        status, body, _ = self.request("POST", "/api/import/apply", {"text": "ana@example.com", "version": "x"})
        self.assertEqual(status, 400)  # nothing to do is reported before the version check
        self.assertIn("nobody new", body["error"])

    def test_import_into_a_new_list(self):
        (self.root / "data" / "recipients.csv").unlink()
        _, preview, _ = self.request("POST", "/api/import/preview", {"text": "ana@example.com"})
        status, result, _ = self.request("POST", "/api/import/apply", {"text": "ana@example.com", "version": preview["version"]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["list"]["rows"][0][:3], ["ana@example.com", "", "subscribed"])


class SharedListTests(FakeRemoteTestCase, ServerTestCase):
    """The whole flow against a throwaway repository. Shared: ana, bo, yi. Local: ana, bo, cy, di (unsubscribed)."""

    def setUp(self):
        super().setUp()
        self.env = self.root / ".env"
        self.env.write_text(ENV + f"SUBSCRIBERS_REPO={self.settings.repo}\nSUBSCRIBERS_FILE={LIST_FILE}\n", encoding="utf-8")

    def post(self, path, **body):
        status, result, _ = self.request("POST", path, body)
        return status, result

    def send(self, expected, tags=()):
        return self.post("/api/send", template="welcome", campaign="c", tags=list(tags), expected=expected)

    def preview(self):
        return self.post("/api/preview", template="welcome", subject="S", text="Hi $name", campaign="c")[1]

    def sent_to(self):
        return [m["To"] for m in self.smtp.sent]

    def test_pull_and_preview(self):
        self.assertIn("still loading", self.preview()["list_error"])
        status, view = self.post("/api/shared/pull")
        self.assertEqual((status, view["error"], len(view["people"])), (200, "", 3))
        self.assertEqual(view["people"][2], {"email": "yi@example.com", "name": "Yiğit Öz", "signed_up": "2026-12-06", "blocked": False})
        self.assertEqual(self.preview()["summary"], {"eligible": 4, "already_sent": 0, "to_send": 4, "from_shared": 3})
        self.assertIn("newsletter", self.request("GET", "/api/tags")[1]["tags"])

    def test_sending_uses_the_newest_shared_list(self):
        self.post("/api/shared/pull")
        self.teammate_writes(as_file(SHARED_PEOPLE[:2]))  # yi was deleted by a teammate after the preview
        status, body = self.send(4)
        self.assertEqual(status, 409, body)
        self.assertEqual(self.smtp.sent, [])
        self.assertEqual(self.send(3)[0], 200)
        self.assertEqual(self.wait_for_job()["sent"], 3)
        self.assertNotIn("yi@example.com", " ".join(self.sent_to()))

    def test_nothing_is_sent_when_the_shared_list_cannot_be_loaded(self):
        self.post("/api/shared/pull")
        self.teammate_writes(b"not json")
        status, body = self.send(4)
        self.assertEqual(status, 502, body)
        self.assertEqual(self.smtp.sent, [])
        view = self.post("/api/shared/pull")[1]
        self.assertIn("isn't valid JSON", view["error"])
        self.assertEqual(len(view["people"]), 3)  # the last list that did load is still shown

    def test_test_email_never_contains_a_subscribers_details(self):
        self.post("/api/shared/pull")
        self.assertEqual(self.post("/api/test", template="welcome", to="me@example.com", tags=["newsletter"])[0], 200)
        self.assertNotIn("Ana", self.smtp.sent[0].as_string())

    def test_unsubscribe_deletes_everywhere_and_keeps_them_out(self):
        self.post("/api/shared/pull")
        self.send(4)
        self.wait_for_job()
        listing = self.request("GET", "/api/recipients")[1]
        self.request("PUT", "/api/recipients", {k: listing[k] for k in ("columns", "rows", "version")})  # makes a .bak
        status, body = self.post("/api/unsubscribe", email="Ana Rossi <Ana@Example.com>")
        self.assertEqual((status, body["complete"], body["problems"]), (200, True, []), body)
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE[1:]))
        for path in [*(self.root / "data").iterdir(), *(self.root / "state").iterdir()]:
            self.assertNotIn("ana@example.com", path.read_text(encoding="utf-8-sig").lower(), path.name)
        self.assertNotIn("ana@example.com", json.dumps(self.request("GET", "/api/job")[1]))
        self.assertEqual(self.request("GET", "/api/history")[1]["campaigns"][0]["sent"], 4)

        # A teammate adds them back by mistake, and they're in an import: still no email.
        self.teammate_writes(as_file(SHARED_PEOPLE))
        self.assertTrue(self.post("/api/shared/pull")[1]["people"][0]["blocked"])
        self.assertEqual(self.preview()["summary"]["to_send"], 0)
        self.assertEqual(self.post("/api/import/preview", text="ana@example.com")[1]["add"], [])
        # They signed up again themselves.
        self.assertTrue(self.post("/api/unsubscribe/undo", email="ana@example.com")[1]["found"])
        self.assertEqual(self.preview()["summary"]["to_send"], 1)

    def test_add_then_unsubscribe_then_add_again(self):
        status, body = self.post("/api/shared/add", email="New@example.com", first_name="New", last_name="Person")
        self.assertEqual((status, body["added"]), (200, True), body)
        self.assertEqual(body["shared"]["people"][-1]["name"], "New Person")
        self.assertIn(b"new@example.com", self.remote_file())
        self.assertFalse(self.post("/api/shared/add", email="new@example.com")[1]["added"])

        self.assertTrue(self.post("/api/unsubscribe", email="new@example.com")[1]["complete"])
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE))
        status, body = self.post("/api/shared/add", email="new@example.com")
        self.assertEqual((status, body["details"]), (409, [{"unsubscribed": True}]))
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE))
        body = self.post("/api/shared/add", email="new@example.com", allow=True)[1]
        self.assertFalse(body["shared"]["people"][-1]["blocked"])

    def test_move_from_own_list(self):
        self.assertTrue(self.post("/api/shared/add", email="cy@example.com", first_name="Cy", move=True)[1]["added"])
        self.assertIn(b"cy@example.com", self.remote_file())
        self.assertNotIn("cy@example.com", (self.root / "data" / "recipients.csv").read_text(encoding="utf-8-sig"))
        with mock.patch("email_sender.web.server.SharedList.add", side_effect=SharedListError("offline")):
            self.assertEqual(self.post("/api/shared/add", email="bo@example.com", move=True)[0], 502)
        self.assertIn("bo@example.com", (self.root / "data" / "recipients.csv").read_text(encoding="utf-8-sig"))

    def test_add_refuses_bad_addresses_and_needs_a_shared_list(self):
        before = self.commit_count()
        self.assertEqual(self.post("/api/shared/add", email="nope")[0], 400)
        self.env.write_text(ENV, encoding="utf-8")
        self.assertEqual(self.post("/api/shared/add", email="new@example.com")[0], 400)
        self.assertEqual(self.commit_count(), before)

    def test_unsubscribe_still_blocks_when_github_fails_and_can_be_finished_later(self):
        self.post("/api/shared/pull")
        good = self.env.read_text(encoding="utf-8")
        with mock.patch("email_sender.web.server.SharedList.remove", side_effect=SharedListError("offline")):
            status, body = self.post("/api/unsubscribe", email="yi@example.com")
        self.assertEqual((status, body["complete"]), (200, False))
        self.assertIn("offline", body["problems"][0])
        self.assertEqual(self.preview()["summary"]["to_send"], 3)
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE))
        self.assertTrue(self.post("/api/unsubscribe", email="yi@example.com")[1]["complete"])
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE[:2]))
        self.assertEqual(self.env.read_text(encoding="utf-8"), good)

    def test_unsubscribe_is_refused_while_sending_and_for_bad_addresses(self):
        before = self.commit_count()
        self.app.job.state = "running"
        self.assertEqual(self.post("/api/unsubscribe", email="ana@example.com")[0], 409)
        self.app.job.state = "idle"
        self.assertEqual(self.post("/api/unsubscribe", email="nope")[0], 400)
        self.assertEqual(self.request("POST", "/api/unsubscribe", {"email": "ana@example.com"}, token=False)[0], 401)
        self.assertEqual(self.commit_count(), before)

    def test_works_without_a_shared_list(self):
        self.env.write_text(ENV, encoding="utf-8")
        self.assertFalse(self.post("/api/shared/pull")[1]["enabled"])
        self.assertFalse(self.request("GET", "/api/status")[1]["shared_enabled"])
        self.assertTrue(self.post("/api/unsubscribe", email="bo@example.com")[1]["complete"])
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE))
        self.assertEqual(self.preview()["summary"]["to_send"], 2)


class InboxTests(SharedListTests):
    """Unsubscribe requests arriving by email. Also runs every shared list test again with the mailbox check on."""

    def setUp(self):
        super().setUp()
        self.env.write_text(self.env.read_text(encoding="utf-8") + "IMAP_HOST=imap.example.com\n", encoding="utf-8")
        self.inbox = FakeInbox()
        self.app.open_inbox = self.inbox

    def check(self):
        status, view = self.post("/api/inbox/check")
        self.assertEqual(status, 200, view)
        return view

    def test_clear_request_is_blocked_at_once_and_deleted_on_click(self):
        self.post("/api/shared/pull")
        self.inbox.add(mail("Yi <yi@example.com>", text="unsubscribe" + QUOTED))
        self.inbox.add(mail("bo@example.com", text="Love it, thanks!" + QUOTED))
        before = self.commit_count()
        view = self.check()
        self.assertEqual([(r["email"], r["kind"], r["blocked"], r["excerpt"]) for r in view["requests"]],
                         [("yi@example.com", "clear", True, "unsubscribe")])
        self.assertTrue(view["shared"]["people"][2]["blocked"])
        self.assertEqual(self.preview()["summary"]["to_send"], 3)
        self.assertEqual(self.commit_count(), before)  # reading the mailbox never deletes anything

        body = self.post("/api/unsubscribe", email="yi@example.com")[1]
        self.assertTrue(body["complete"], body)
        self.assertEqual(body["inbox"]["requests"], [])
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE[:2]))
        self.assertEqual(self.check()["requests"], [])

    def test_a_request_that_arrives_just_before_sending_is_respected(self):
        self.post("/api/shared/pull")
        self.assertEqual(self.preview()["summary"]["to_send"], 4)
        self.inbox.add(mail("cy@example.com", "unsubscribe"))
        self.assertEqual(self.send(4)[0], 409)
        self.assertEqual(self.smtp.sent, [])
        self.assertEqual(self.send(3)[0], 200)
        self.wait_for_job()
        self.assertNotIn("cy@example.com", " ".join(self.sent_to()))

    def test_nothing_is_sent_when_the_mailbox_cannot_be_checked(self):
        self.post("/api/shared/pull")
        self.inbox.error = InboxError("mailbox offline")
        self.assertEqual(self.send(4)[0], 502)
        self.assertEqual(self.smtp.sent, [])
        self.assertIn("mailbox offline", self.check()["error"])

    def test_unclear_messages_wait_for_a_person_and_can_be_dismissed(self):
        self.post("/api/shared/pull")
        self.inbox.add(mail("bo@example.com", text="please don't unsubscribe me" + QUOTED))
        view = self.check()
        self.assertEqual([(r["kind"], r["blocked"]) for r in view["requests"]], [("review", False)])
        self.assertEqual(self.preview()["summary"]["to_send"], 4)
        self.assertEqual(self.post("/api/unsubscribe/undo", email="bo@example.com")[1]["inbox"]["requests"], [])
        self.assertEqual(self.check()["requests"], [])

    def test_wrong_mailbox_is_pointed_out(self):
        self.assertEqual(self.check()["warning"], "")
        self.env.write_text(self.env.read_text(encoding="utf-8") + "UNSUBSCRIBE_EMAIL=other@example.com\n", encoding="utf-8")
        self.assertIn("other@example.com", self.check()["warning"])

    def test_mailbox_with_its_own_login(self):
        self.env.write_text(self.env.read_text(encoding="utf-8") + "UNSUBSCRIBE_EMAIL=hello@example.com\n"
                            "IMAP_USERNAME=inbox@example.com\nIMAP_PASSWORD=other-secret\n", encoding="utf-8")
        used = []
        self.app.open_inbox = lambda settings: used.append((settings.username, settings.password)) or self.inbox
        view = self.check()
        self.assertEqual((view["error"], view["warning"], used), ("", "", [("inbox@example.com", "other-secret")]))
        self.env.write_text(self.env.read_text(encoding="utf-8").replace("IMAP_PASSWORD=other-secret\n", ""), encoding="utf-8")
        self.assertIn("IMAP_PASSWORD", self.check()["error"])

    def test_works_without_a_shared_list(self):
        self.env.write_text(ENV, encoding="utf-8")
        self.assertFalse(self.check()["enabled"])
        self.assertFalse(self.request("GET", "/api/status")[1]["inbox_enabled"])


class UnsubscribeButtonTests(SharedListTests):
    """People using the online unsubscribe page. Also runs every shared list test again with the page on."""

    def setUp(self):
        super().setUp()
        self.page = start_page(self)
        self.with_page = (self.env.read_text(encoding="utf-8")
                          + f"UNSUBSCRIBE_URL={self.page.url}\nUNSUBSCRIBE_SECRET={self.page.secret}\n")
        self.env.write_text(self.with_page, encoding="utf-8")

    def click(self, *emails):
        for email in emails:
            click_unsubscribe(link_for(self.page, email))

    def check(self, **body):
        status, view = self.post("/api/inbox/check", **body)
        self.assertEqual(status, 200, view)
        return view

    def own_list(self):
        return (self.root / "data" / "recipients.csv").read_text(encoding="utf-8-sig")

    def test_button_in_the_sent_email_deletes_the_person_everywhere(self):
        self.post("/api/shared/pull")
        self.send(4)
        self.wait_for_job()
        text = next(m for m in self.smtp.sent if "ana@" in m["To"]).get_body(("plain",)).get_content()
        click_unsubscribe(re.search(r"To unsubscribe, open (\S+)", text)[1])  # the test template is plain text only
        self.click("yi@example.com")
        before = self.commit_count()
        view = self.check()
        self.assertEqual((view["page"]["deleted"], view["page"]["waiting"], view["page"]["problems"], view["page"]["error"]), (2, 0, [], ""))
        self.assertEqual([p["email"] for p in view["shared"]["people"]], ["bo@example.com"])
        self.assertEqual(self.remote_file(), as_file(SHARED_PEOPLE[1:2]))
        self.assertEqual(self.commit_count(), before + 1)  # one change for both
        self.assertEqual(self.remote_file(SECRET_FILE), b"top-secret\n")
        for path in [*(self.root / "data").iterdir(), *(self.root / "state").iterdir()]:
            for email in ("ana@example.com", "yi@example.com"):
                self.assertNotIn(email, path.read_text(encoding="utf-8-sig").lower(), path.name)
        self.assertIn("bo@example.com", self.own_list())

        self.assertEqual(self.check()["page"]["deleted"], 2)  # nothing left to do
        self.assertEqual(self.commit_count(), before + 1)
        self.teammate_writes(as_file(SHARED_PEOPLE))  # added back by mistake: no email
        self.assertEqual(self.post("/api/shared/pull")[1]["people"][0]["blocked"], True)

    def test_click_just_before_sending_is_respected_and_deletion_waits(self):
        self.post("/api/shared/pull")
        self.click("cy@example.com")
        before = self.own_list()
        self.assertEqual(self.send(4)[0], 409)
        self.assertEqual((self.smtp.sent, self.own_list()), ([], before))
        self.assertEqual(self.send(3)[0], 200)
        self.wait_for_job()
        self.assertNotIn("cy@example.com", " ".join(self.sent_to()))
        self.assertEqual(self.check()["page"]["deleted"], 1)
        self.assertNotIn("cy@example.com", self.own_list())

    def test_unsaved_edits_or_a_running_send_only_block(self):
        self.post("/api/shared/pull")
        self.click("ana@example.com")
        before = self.commit_count()
        self.assertEqual(self.check(delete=False)["page"]["waiting"], 1)
        self.app.job.state = "running"
        self.assertEqual(self.check()["page"]["waiting"], 1)
        self.app.job.state = "idle"
        self.assertEqual(self.commit_count(), before)
        self.assertIn("ana@example.com", self.own_list())
        self.assertEqual(self.preview()["summary"]["to_send"], 3)
        self.assertEqual((self.check()["page"]["waiting"], self.commit_count()), (0, before + 1))

    def test_nothing_is_sent_when_the_page_cannot_be_reached(self):
        self.post("/api/shared/pull")
        self.env.write_text(self.with_page.replace(self.page.url, "http://127.0.0.1:9"), encoding="utf-8")
        self.assertEqual(self.send(4)[0], 502)
        self.assertEqual(self.smtp.sent, [])
        self.assertIn("can't be reached", self.check()["page"]["error"])

    def test_failed_deletion_is_tried_again(self):
        self.post("/api/shared/pull")
        self.click("yi@example.com")
        with mock.patch("email_sender.web.server.SharedList.remove", side_effect=SharedListError("offline")):
            page = self.check()["page"]
        self.assertEqual((page["deleted"], page["waiting"]), (0, 1))
        self.assertIn("offline", page["problems"][0])
        self.assertEqual(self.preview()["summary"]["to_send"], 3)
        self.assertEqual((self.check()["page"]["deleted"], self.remote_file()), (1, as_file(SHARED_PEOPLE[:2])))

    def test_people_who_signed_up_again_are_kept(self):
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        people = [{**SHARED_PEOPLE[0], "subscription_date": tomorrow}, *SHARED_PEOPLE[1:]]
        self.teammate_writes(as_file(people))
        self.click("ana@example.com", "yi@example.com")
        self.assertEqual(self.check()["page"]["deleted"], 0)  # the list isn't loaded, so this can't be known yet
        self.post("/api/shared/pull")
        self.assertEqual(self.check()["page"]["deleted"], 1)
        self.assertEqual(self.remote_file(), as_file(people[:2]))

        # Someone this tool didn't know used the button, and is added later.
        self.click("new@example.com")
        self.check()
        self.assertEqual(self.post("/api/shared/add", email="new@example.com")[0], 409)
        self.assertEqual(self.post("/api/shared/add", email="new@example.com", allow=True)[0], 200)
        self.assertEqual(self.check()["page"]["deleted"], 1)
        self.assertIn(b"new@example.com", self.remote_file())

    def test_status_and_bad_settings(self):
        self.assertTrue(self.request("GET", "/api/status")[1]["page_enabled"])
        self.env.write_text(ENV + "UNSUBSCRIBE_URL=https://u.example.com\n", encoding="utf-8")
        self.assertIn("unsubscribe-key", self.check()["page"]["error"])
        self.env.write_text(ENV, encoding="utf-8")
        self.assertFalse(self.request("GET", "/api/status")[1]["page_enabled"])
        self.assertFalse(self.check()["page"]["enabled"])


class CliEntryTests(unittest.TestCase):
    def test_ui_subcommand_dispatches(self):
        from email_sender import cli

        with mock.patch("email_sender.web.server.main", return_value=0) as ui_main:
            self.assertEqual(cli.main(["ui", "--port", "9999"]), 0)
        ui_main.assert_called_once_with(["--port", "9999"])


if __name__ == "__main__":
    unittest.main()
