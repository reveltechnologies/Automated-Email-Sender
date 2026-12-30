"""Local web interface: ``email-sender ui``.

The server listens on 127.0.0.1 only. Every API call must carry a random
token generated at start-up and handed to the browser in the URL fragment,
so other websites open in the same browser cannot read or send anything.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import secrets
import smtplib
import sys
import threading
import traceback
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .. import __version__
from ..blocklist import FILE_NAME as BLOCKLIST_NAME
from ..blocklist import DoNotEmail
from ..campaign import Plan, build_messages, build_test_message, plan_campaign, sample_recipient
from ..config import (ConfigError, SharedSettings, load_inbox_settings, load_settings, load_shared_settings,
                      load_unsubscribe_page)
from ..importer import (MAX_SOURCE_LENGTH, ImportFileError, Mapping, apply_import, decode_upload, guess_mapping,
                        parse_tags, plan_import, read_table, split_address)
from ..inbox import InboxError, Request, check_requests
from ..recipients import Recipient, RecipientError, is_valid_email
from ..sender import SendLog, build_message, open_smtp, send_all, send_test
from ..shared_list import SHARED_TAG, SharedList, SharedListError, SharedPeople
from ..templates import TemplateError, compose_template_text, parse_template, render
from ..unsubscribe_page import PageError, fetch_used_codes, used_by
from .store import RecipientTable, StoreError, TemplateStore

STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    # Bundled fonts (SIL Open Font License, see static/fonts/OFL-*.txt), so the page never loads anything from outside.
    **{f"/fonts/{name}.woff2": (f"fonts/{name}.woff2", "font/woff2")
       for name in ("bricolage-grotesque", "bricolage-grotesque-ext", "public-sans", "public-sans-ext")},
}
MAX_BODY_BYTES = 5 * 1024 * 1024
AUTH_HINT = ("The email server rejected the login. Check SMTP_USERNAME and SMTP_PASSWORD in .env "
             "(Gmail and Outlook need an app password, not your normal password).")
SECURITY_HEADERS = {
    # Inline styles and https images are allowed only so email HTML previews look right;
    # scripts are limited to our own app.js and the preview iframe is fully sandboxed.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
        "img-src 'self' data: https:; connect-src 'self'; frame-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class Job:
    """One send run. Request threads read it while the worker thread updates it."""

    def __init__(self, campaign: str = "", total: int = 0):
        self.lock = threading.Lock()
        self.state = "running" if total else "idle"  # idle | running | done | stopped | error
        self.campaign = campaign
        self.total = total
        self.sent = 0
        self.failed: list[dict] = []
        self.lines: list[str] = []
        self.message = ""
        self.stop_requested = False
        self.thread: threading.Thread | None = None

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "state": self.state, "campaign": self.campaign, "total": self.total, "sent": self.sent,
                "failed": list(self.failed), "lines": self.lines[-200:], "message": self.message,
            }

    def add_line(self, line: str) -> None:
        with self.lock:
            self.lines.append(line)

    def on_result(self, recipient, result: str, detail: str) -> None:
        with self.lock:
            if result == "sent":
                self.sent += 1
            else:
                self.failed.append({"email": recipient.email, "detail": detail})

    def forget(self, email: str) -> None:
        with self.lock:
            self.lines = [line for line in self.lines if email not in line.lower()]
            self.failed = [f for f in self.failed if f["email"] != email]

    def finish(self, state: str, message: str) -> None:
        with self.lock:
            self.state, self.message = state, message


def _later_day(signed_up: str, when: float) -> bool:
    """Whether a sign-up date is after the day of ``when``: they unsubscribed first and then signed up again."""
    try:
        return date.fromisoformat(signed_up) > date.fromtimestamp(when)
    except ValueError:
        return False


class App:
    def __init__(self, *, recipients_path: Path, templates_dir: Path, env_file: Path, log_path: Path,
                 delay: float = 1.0):
        self.recipients_path = recipients_path
        self.table = RecipientTable(recipients_path)
        self.templates = TemplateStore(templates_dir)
        self.env_file = env_file
        self.log = SendLog(log_path)
        self.delay = delay
        self.token = secrets.token_urlsafe(32)
        self.job = Job()
        self.job_start_lock = threading.Lock()  # held while starting a send or deleting a person
        self.blocklist = DoNotEmail(log_path.with_name(BLOCKLIST_NAME))
        # The shared list is only kept in memory: (where it came from, the people, when).
        self.shared: tuple[SharedSettings, SharedPeople, str] | None = None
        self.shared_error = ""
        self.requests: list[Request] = []  # unsubscribe requests found in the mailbox
        self.inbox_error = ""
        self.inbox_checked: str | None = None
        self.used_codes: dict[str, float] = {}  # from the online unsubscribe page: code -> when
        self.page_error = ""
        self.page_checked: str | None = None
        self.page_deleted = 0  # people deleted since this program started
        self.page_waiting = 0  # blocked, but their details are not deleted yet
        self.page_problems: list[str] = []
        self.open_inbox = None  # tests swap this for a fake mailbox
        self.connect = open_smtp  # tests swap this for a fake server

    # ---- input helpers -------------------------------------------------
    @staticmethod
    def _text(body: dict, key: str) -> str:
        value = body.get(key, "")
        if value is None:
            return ""
        if not isinstance(value, str):
            raise StoreError(f"'{key}' must be text")
        return value

    @staticmethod
    def _tags(body: dict) -> set[str]:
        tags = body.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise StoreError("'tags' must be a list of text")
        return {t.strip().lower() for t in tags if t.strip()}

    def _campaign(self, body: dict, fallback: str) -> str:
        campaign = " ".join(self._text(body, "campaign").split()) or fallback
        if len(campaign) > 100:
            raise StoreError("The campaign name is too long (max 100 characters).")
        return campaign

    def _plan(self, body: dict, template_name: str) -> Plan:
        shared = self._shared_recipients()
        if shared is None and not self.recipients_path.is_file():
            raise StoreError("The recipient list doesn't exist yet. Add people on the Recipients tab.")
        return plan_campaign(self.recipients_path, self._tags(body), self._campaign(body, template_name), self.log,
                             shared=shared, blocklist=self.blocklist)

    # ---- shared list ---------------------------------------------------
    def _set_shared(self, settings: SharedSettings, people: SharedPeople) -> None:
        self.shared = (settings, people, datetime.now().astimezone().isoformat(timespec="seconds"))
        self.shared_error = ""

    def _pull_shared(self) -> None:
        """Get the newest shared list, if one is set up. Raises if that fails, so nothing is sent from an old list."""
        settings = load_shared_settings(self.env_file)
        if settings is None:
            return
        try:
            self._set_shared(settings, SharedList(settings).pull())
        except SharedListError as exc:
            self.shared_error = str(exc)
            raise

    def _shared_people(self) -> SharedPeople | None:
        """The last pulled list. None if no shared list is set up."""
        settings = load_shared_settings(self.env_file)
        if settings is None:
            return None
        if self.shared is None or self.shared[0] != settings:
            raise SharedListError(self.shared_error or "The shared subscriber list is still loading.")
        return self.shared[1]

    def _shared_recipients(self) -> list[Recipient] | None:
        found = self._shared_people()
        return None if found is None else [p.to_recipient() for p in found.people]

    def shared_view(self) -> dict:
        view = {"enabled": True, "error": "", "people": [], "skipped": [], "pulled_at": None}
        try:
            found = self._shared_people()
        except (ConfigError, SharedListError) as exc:
            return {**view, "error": str(exc)}
        if found is None:
            return {**view, "enabled": False}
        blocked = self.blocklist.matching(p.email for p in found.people)
        people = [{"email": p.email, "name": p.name, "signed_up": p.signed_up, "blocked": p.email in blocked}
                  for p in found.people]
        return {**view, "error": self.shared_error, "people": people, "skipped": found.skipped,
                "pulled_at": self.shared[2] if self.shared else None}

    def pull_shared(self) -> dict:
        try:
            self._pull_shared()
        except (ConfigError, SharedListError):
            pass  # the view carries the error, next to the last list that did load
        return self.shared_view()

    # ---- unsubscribe requests ------------------------------------------
    def _known_addresses(self) -> set[str]:
        """Everyone whose address this tool still has somewhere."""
        known = self.log.addresses()
        data = self.table.load()
        column = data["columns"].index("email")
        known.update(row[column].strip().lower() for row in data["rows"])
        if self.shared is not None:
            known.update(p.email for p in self.shared[1].people)
        return known - {""}

    def _check_inbox(self) -> None:
        """Read the mailbox, if that is set up, and block everyone who clearly asked. Raises if it can't be read."""
        settings = load_inbox_settings(self.env_file)
        if settings is None:
            return
        try:
            self.requests = check_requests(settings, self._known_addresses(), self.blocklist, self.open_inbox)
        except InboxError as exc:
            self.inbox_error = str(exc)
            raise
        self.inbox_error = ""
        self.inbox_checked = datetime.now().astimezone().isoformat(timespec="seconds")

    def _check_page(self, *, delete: bool) -> None:
        """Ask the online page, if there is one, who used their Unsubscribe button. Raises if it can't be
        reached, or if the shared list isn't loaded.

        They are blocked at once. With ``delete`` their details are deleted too;
        if that fails they stay blocked, and the next check tries again.
        The caller holds job_start_lock.
        """
        page = load_unsubscribe_page(self.env_file)
        if page is None:
            return
        try:
            self.used_codes = fetch_used_codes(page)
        except PageError as exc:
            self.page_error = str(exc)
            raise
        self.page_error = ""
        self.page_checked = datetime.now().astimezone().isoformat(timespec="seconds")

        # Without the shared list's sign-up dates, someone who signed up again could be deleted by mistake.
        shared = self._shared_people()
        signed_up = {p.email: p.signed_up for p in shared.people} if shared else {}
        gone = {email for email, when in used_by(page, self.used_codes, self._known_addresses()).items()
                if when > self.blocklist.allowed_at(email) and not _later_day(signed_up.get(email, ""), when)}
        for email in gone:
            self.blocklist.add(email)
        self.page_waiting, self.page_problems = len(gone), []
        if gone and delete:
            _, self.page_problems = self._delete_details(gone)
            if not self.page_problems:
                self.page_deleted += len(gone)
                self.page_waiting = 0

    def page_view(self) -> dict:
        view = {"enabled": True, "error": self.page_error, "checked_at": self.page_checked, "deleted": self.page_deleted,
                "waiting": self.page_waiting, "problems": self.page_problems}
        try:
            return {**view, "enabled": load_unsubscribe_page(self.env_file) is not None}
        except ConfigError as exc:
            return {**view, "error": str(exc)}

    def inbox_view(self) -> dict:
        view = {"enabled": True, "error": "", "warning": "", "checked_at": self.inbox_checked, "requests": [],
                "page": self.page_view()}
        try:
            settings = load_inbox_settings(self.env_file)
        except ConfigError as exc:
            return {**view, "error": str(exc)}
        if settings is None:
            return {**view, "enabled": False}
        warning = ""
        # With its own login the mailbox was chosen on purpose, for example one that the sending address forwards to.
        if not settings.own_login and settings.unsubscribe_email.lower() != settings.username.lower():
            warning = (f"Unsubscribe requests go to {settings.unsubscribe_email}, but this checks the mailbox of "
                       f"{settings.username}. Requests sent to the other address may not show up here.")
        known = self._known_addresses()
        blocked = self.blocklist.matching(r.email for r in self.requests)
        still_open = [r for r in self.requests if r.received > self.blocklist.allowed_at(r.email)
                      and (r.email in known or (r.kind == "unknown" and r.email not in blocked))]
        requests = [{"email": r.email, "kind": r.kind, "excerpt": r.excerpt, "blocked": r.email in blocked,
                     "received": datetime.fromtimestamp(r.received).astimezone().isoformat(timespec="seconds")}
                    for r in still_open]
        return {**view, "error": self.inbox_error, "warning": warning, "requests": requests}

    def check_inbox(self, body: dict) -> dict:
        """Check the mailbox and the online page. ``delete: false`` only blocks, for when the own list has unsaved edits."""
        try:
            self._check_inbox()
        except (ConfigError, InboxError):
            pass  # the view carries the error
        try:
            with self.job_start_lock:
                self._check_page(delete=body.get("delete") is not False and self.job.state != "running")
        except (ConfigError, PageError, SharedListError):
            pass  # same
        return {**self.inbox_view(), "shared": self.shared_view()}

    def unsubscribe(self, body: dict) -> dict:
        """Stop emailing someone and delete their details everywhere this tool keeps them.

        They are blocked first, so even if a later step fails they get no more emails.
        Running it again finishes whatever didn't work the first time.
        """
        email = split_address(" ".join(self._text(body, "email").split()))[1]
        if not email:
            raise StoreError("Enter the email address of the person who wants to unsubscribe.")
        with self.job_start_lock:
            if self.job.state == "running":
                raise StoreError("A send is in progress. Stop it or wait until it's finished, then try again.", status=409)
            try:
                self.blocklist.add(email)
            except OSError as exc:
                raise StoreError(f"Nothing was changed: the do-not-email list couldn't be saved ({exc}).") from None
            done, problems = self._delete_details({email})
        return {"complete": not problems, "done": ["They won't get any more emails from this tool.", *done],
                "problems": problems, "shared": self.shared_view(), "inbox": self.inbox_view()}

    def _delete_details(self, emails: set[str]) -> tuple[list[str], list[str]]:
        """Delete people everywhere this tool keeps them. Returns (what was done, what went wrong).

        The caller has blocked them and holds job_start_lock, with no send running.
        """
        done: list[str] = []
        problems: list[str] = []
        try:
            settings = load_shared_settings(self.env_file)
            if settings is not None:
                found, people = SharedList(settings).remove(*sorted(emails))
                self._set_shared(settings, people)
                done.append("Deleted from the shared list on GitHub." if found else "They weren't on the shared list.")
        except (ConfigError, SharedListError) as exc:
            problems.append(f"Not deleted from the shared list: {exc}")

        for label, forget in (("your own list", self.table.forget), ("the sending history", self.log.forget)):
            try:
                if any([forget(email) for email in emails]):
                    done.append(f"Deleted from {label}.")
            except (StoreError, OSError, ValueError) as exc:
                problems.append(f"Not deleted from {label}: {exc}")
        for email in emails:
            self.job.forget(email)
        return done, problems

    def add_shared(self, body: dict) -> dict:
        """Add someone to the shared list on GitHub. ``move`` also takes them off the local list afterwards."""
        email = split_address(" ".join(self._text(body, "email").split()))[1]
        if not email:
            raise StoreError("Enter a valid email address.")
        with self.job_start_lock:
            settings = load_shared_settings(self.env_file)
            if settings is None:
                raise StoreError("No shared list is set up (SUBSCRIBERS_REPO in .env).")
            page = load_unsubscribe_page(self.env_file)
            asked = used_by(page, self.used_codes, [email]).get(email, 0) if page else 0
            if body.get("allow") is not True and (self.blocklist.matching([email]) or asked > self.blocklist.allowed_at(email)):
                raise StoreError(f"{email} unsubscribed earlier.", status=409, details=[{"unsubscribed": True}])
            added, people = SharedList(settings).add(email, self._text(body, "first_name"), self._text(body, "last_name"))
            self._set_shared(settings, people)
            if body.get("allow") is True:
                self.blocklist.remove(email)
            message = f"{email} was added to the team's list on GitHub." if added else f"{email} is already on the team's list."
            if body.get("move") is True:
                try:
                    self.table.forget(email)
                except (StoreError, OSError, ValueError) as exc:
                    message += f" They are still on your own list too: {exc}"
        return {"added": added, "message": message, "shared": self.shared_view(), "inbox": self.inbox_view()}

    def allow_again(self, body: dict) -> dict:
        """Undo the block (they signed up again), or dismiss a message that wasn't an unsubscribe request."""
        email = split_address(" ".join(self._text(body, "email").split()))[1]
        if not email:
            raise StoreError("Enter a valid email address.")
        return {"found": self.blocklist.remove(email), "shared": self.shared_view(),
                "inbox": self.inbox_view()}

    # ---- endpoints -----------------------------------------------------
    def status(self) -> dict:
        sender, config_error, smtp_error = None, None, None
        try:
            settings = load_settings(self.env_file, require_smtp=False)
            sender = {"email": settings.sender_email, "name": settings.sender_name,
                      "reply_to": settings.reply_to, "unsubscribe_email": settings.unsubscribe_email}
        except ConfigError as exc:
            config_error = str(exc)
        try:
            load_settings(self.env_file, require_smtp=True)
        except ConfigError as exc:
            smtp_error = str(exc)
        try:
            shared_enabled = load_shared_settings(self.env_file) is not None
        except ConfigError:
            shared_enabled = True  # the shared list section shows what's wrong
        try:
            inbox_enabled = load_inbox_settings(self.env_file) is not None
        except ConfigError:
            inbox_enabled = True  # same for the unsubscribe requests section
        try:
            page_enabled = load_unsubscribe_page(self.env_file) is not None
        except ConfigError:
            page_enabled = True
        return {
            "shared_enabled": shared_enabled, "inbox_enabled": inbox_enabled, "page_enabled": page_enabled,
            "version": __version__, "sender": sender, "config_error": config_error,
            "smtp_ready": smtp_error is None, "smtp_error": smtp_error,
            "paths": {"recipients": str(self.recipients_path.resolve()),
                      "templates": str(self.templates.directory.resolve()),
                      "env": str(self.env_file.resolve()), "log": str(self.log.path.resolve())},
        }

    def tags(self) -> dict:
        data = self.table.load()
        index = data["columns"].index("tags")
        found: set[str] = set()
        for row in data["rows"]:
            for sep in "|,;":
                row[index] = row[index].replace(sep, " ")
            found.update(row[index].lower().split())
        if self.shared_view()["people"]:
            found.add(SHARED_TAG)
        return {"tags": sorted(found)}

    def preview(self, body: dict) -> dict:
        """Render the editor's current (possibly unsaved) content for one recipient."""
        name = self._text(body, "template") or "untitled"
        html_body = self._text(body, "html")
        template = parse_template(
            compose_template_text(self._text(body, "subject"), self._text(body, "text")),
            html_body if html_body.strip() else None, "Message", "HTML version",
        )
        settings = load_settings(self.env_file, require_smtp=False)
        plan, list_error = None, None
        try:
            plan = self._plan(body, name)
        except (StoreError, RecipientError, SharedListError) as exc:
            list_error = str(exc)

        wanted = self._text(body, "preview_email").strip().lower()
        candidates = (plan.pending + plan.eligible) if plan else []
        recipient = next((r for r in candidates if r.email == wanted), None) \
            or sample_recipient(plan, "someone@example.com")
        msg = build_message(settings, recipient, render(template, recipient))
        html_part = msg.get_body(("html",))
        shared = {r.email for r in (self._shared_recipients() or [])} if plan else set()
        sent = self.log.sent_to(plan.campaign) if plan else set()
        return {
            "campaign": plan.campaign if plan else self._campaign(body, name),
            "list_error": list_error,
            "summary": {"eligible": len(plan.eligible) if plan else 0,
                        "already_sent": plan.already_sent if plan else 0,
                        "to_send": len(plan.pending) if plan else 0,
                        "from_shared": sum(r.email in shared for r in plan.pending) if plan else 0},
            "skipped": plan.skipped if plan else [],
            "pending": [{"email": r.email, "name": r.name} for r in (plan.pending if plan else [])],
            # Everyone in the group who can be emailed, to choose from. "already": got this campaign before.
            "people": [{"email": r.email, "name": r.name, "already": r.email in sent} for r in (plan.eligible if plan else [])],
            "message": {
                "recipient": recipient.email, "from": str(msg["From"]), "to": str(msg["To"]),
                "subject": str(msg["Subject"]), "text": msg.get_body(("plain",)).get_content(),
                "html": html_part.get_content() if html_part is not None else None,
            },
        }

    def send_test(self, body: dict) -> dict:
        to = self._text(body, "to").strip()
        if not is_valid_email(to.lower()):
            raise StoreError("Enter a valid address to send the test to.")
        name = self._text(body, "template")
        template = self.templates.load(name)
        settings = load_settings(self.env_file, require_smtp=True)
        try:
            plan = self._plan(body, name)
            shared = {r.email for r in self._shared_recipients() or []}
        except (StoreError, RecipientError, SharedListError):
            plan, shared = None, set()
        sample = sample_recipient(plan, to)
        if sample.email in shared and sample.email != to.lower():
            sample = Recipient(to)  # never put a real subscriber's details in a test email
        send_test(settings, build_test_message(settings, template, sample, to), connect=self.connect)
        return {"message": f"Test sent to {to} (written as if for {sample.email}). Check your inbox and spam folder."}

    def start_send(self, body: dict) -> dict:
        name = self._text(body, "template")
        expected = body.get("expected")
        chosen = body.get("emails")  # the people ticked on the page; without it, everyone who hasn't had it yet
        if chosen is not None and (not isinstance(chosen, list) or not all(isinstance(e, str) for e in chosen)):
            raise StoreError("'emails' must be a list of addresses")
        wanted = {e.strip().lower() for e in chosen or []}
        if chosen is not None and not wanted:
            raise StoreError("Select at least one person to send to.")
        with self.job_start_lock:
            if self.job.state == "running":
                raise StoreError("A send is already running.", status=409)
            template = self.templates.load(name)
            settings = load_settings(self.env_file, require_smtp=True)
            self._pull_shared()  # always send from the newest list, or not at all
            self._check_inbox()  # and never to someone who asked to unsubscribe a minute ago
            self._check_page(delete=False)  # only blocks; the list must not change under the preview
            plan = self._plan(body, name)
            if chosen is not None:
                # Exactly the people ticked, also if they already got this campaign. Never anyone who
                # unsubscribed in the meantime: then nothing is sent and the page shows the new list.
                pending = [r for r in plan.eligible if r.email in wanted]
                if len(pending) != len(wanted):
                    raise StoreError("Some of the people you selected can't be emailed any more: they unsubscribed or were "
                                     "removed from the list. Check who is selected and try again.", status=409)
            else:
                pending = plan.pending
                if not pending:
                    raise StoreError("Everyone in this group has already received this campaign.")
            if expected != len(pending):
                raise StoreError("The list changed since the preview. Check the preview and try again.", status=409)
            messages = build_messages(settings, template, pending)

            job = Job(plan.campaign, len(messages))
            self.job = job

            def worker() -> None:
                try:
                    report = send_all(settings, messages, campaign=plan.campaign, log=self.log, delay=self.delay,
                                      connect=self.connect, progress=job.add_line, on_result=job.on_result,
                                      should_stop=lambda: job.stop_requested)
                    if report.stopped:
                        job.finish("stopped", f"Stopped after {report.sent} sent. Press Send again to continue.")
                    else:
                        refused = f", {len(report.failed)} refused" if report.failed else ""
                        job.finish("done", f"Finished: {report.sent} sent{refused}.")
                except smtplib.SMTPAuthenticationError:
                    job.finish("error", AUTH_HINT)
                except (smtplib.SMTPException, OSError) as exc:
                    job.finish("error", f"Sending stopped: {exc}. Press Send again to continue with "
                                        "the people not yet emailed.")
                except Exception as exc:  # never leave the job stuck in "running"
                    traceback.print_exc()
                    job.finish("error", f"Unexpected error: {exc}")

            job.thread = threading.Thread(target=worker, name="email-sender-job", daemon=True)
            job.thread.start()
        return job.snapshot()

    def stop_send(self) -> dict:
        self.job.stop_requested = True
        return self.job.snapshot()

    # ---- import --------------------------------------------------------
    def _import_plan(self, body: dict):
        """Read the uploaded file or pasted text and work out the merge against the saved list."""
        if body.get("file") is not None:
            try:
                data = base64.b64decode(self._text(body, "file"), validate=True)
            except (binascii.Error, ValueError):
                raise StoreError("The file couldn't be read. Choose it again.") from None
            text = decode_upload(data)
        else:
            text = self._text(body, "text")
            if not text.strip():
                raise StoreError("Choose a file or paste some addresses first.")
        table = read_table(text)
        if table.header is None:
            mapping = None
        elif body.get("mapping") is None:
            mapping = guess_mapping(table)
        else:
            mapping = Mapping.from_dict(body.get("mapping"), table.width)

        tags_value = body.get("tags", [])
        if not isinstance(tags_value, (list, str)) or (isinstance(tags_value, list)
                                                       and not all(isinstance(t, str) for t in tags_value)):
            raise StoreError("'tags' must be text")
        tags = parse_tags(tags_value)
        source = " ".join(self._text(body, "source").split())
        if len(source) > MAX_SOURCE_LENGTH:
            raise StoreError(f"“Where they signed up” is too long (max {MAX_SOURCE_LENGTH} characters).")

        current = self.table.load()
        plan = plan_import(table, mapping, current["columns"], current["rows"], tags=tags,
                           blocklist=self.blocklist)
        return table, mapping, tags, source, current, plan

    def import_preview(self, body: dict) -> dict:
        table, mapping, _, _, current, plan = self._import_plan(body)
        return {
            "has_header": table.header is not None,
            "columns": table.column_names() if table.header is not None else [],
            "mapping": mapping.to_dict() if mapping else None,
            "rows_read": len(table.rows),
            "version": current["version"],
            **plan.to_dict(),
        }

    def import_apply(self, body: dict) -> dict:
        table, mapping, tags, source, current, plan = self._import_plan(body)
        if not plan.add and not plan.update:
            raise StoreError("There is nobody new to add and nothing to update.")
        if body.get("version") != current["version"]:
            raise StoreError("The recipient list changed while the import window was open. "
                             "Close it, check the list and import again.", status=409)
        columns, rows = apply_import(plan, current["columns"], current["rows"], tags=tags, source=source)
        try:
            saved = self.table.save(columns, rows, current["version"])
        except StoreError as exc:
            if exc.details:  # the list itself has problems (e.g. edited in Excel)
                problems = "; ".join(f"row {d['row'] + 1}: {d['message']}" for d in exc.details[:5])
                raise StoreError(f"Your list has rows that need fixing first ({problems}). "
                                 "Fix them on the Recipients tab, save, and import again.") from None
            raise
        parts = [f"{len(plan.add)} added"]
        if plan.update:
            parts.append(f"{len(plan.update)} updated")
        return {"list": saved, "added": len(plan.add), "updated": len(plan.update),
                "message": f"Import done: {', '.join(parts)}."}


class Handler(BaseHTTPRequestHandler):
    server_version = "email-sender"
    app: App  # set on the bound subclass in make_server

    def log_message(self, format, *args):  # keep the terminal quiet
        pass

    # ---- plumbing ------------------------------------------------------
    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, message: str, details: list | None = None) -> None:
        payload: dict = {"error": message}
        if details:
            payload["details"] = details
        self._json(status, payload)

    def _read_body(self) -> bytes | None:
        """Read the whole request body before replying.

        Replying with unread data still in the socket makes Windows reset the
        connection, and the browser then never sees the error message.
        Returns None if the body is too large or its length is invalid.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            return None
        return self.rfile.read(length) if length else b""

    def _parse_json(self, raw: bytes | None) -> dict:
        if raw is None:
            raise StoreError("Request too large", status=413)
        if self.headers.get_content_type() != "application/json":
            raise StoreError("Expected JSON", status=415)
        try:
            body = json.loads(raw or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise StoreError("Invalid JSON") from None
        if not isinstance(body, dict):
            raise StoreError("Expected a JSON object")
        return body

    # ---- routing -------------------------------------------------------
    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def _handle(self, method: str) -> None:
        raw = self._read_body() if method in ("POST", "PUT") else b""
        # Rejecting unknown Host headers blocks DNS-rebinding attacks.
        if self.headers.get("Host", "") not in self._allowed_hosts():
            return self._error(HTTPStatus.FORBIDDEN, "Unexpected host")
        path = urlsplit(self.path).path
        if method == "GET" and path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            file = STATIC_DIR / filename
            if not file.is_file():
                return self._error(HTTPStatus.NOT_FOUND, f"{filename} is missing from the installation")
            return self._send(HTTPStatus.OK, file.read_bytes(), content_type)
        if not path.startswith("/api/"):
            return self._error(HTTPStatus.NOT_FOUND, "Not found")

        origin = self.headers.get("Origin")
        if origin is not None and origin not in {f"http://{h}" for h in self._allowed_hosts()}:
            return self._error(HTTPStatus.FORBIDDEN, "Cross-origin requests are not allowed")
        if not secrets.compare_digest(self.headers.get("X-Auth-Token", "").encode(), self.app.token.encode()):
            return self._error(HTTPStatus.UNAUTHORIZED,
                               "Missing or wrong access key. Open the page using the link shown in the terminal.")
        try:
            body = self._parse_json(raw) if method in ("POST", "PUT") else {}
            result = self._route(method, path, body)
            if result is None:
                return self._error(HTTPStatus.NOT_FOUND, "Not found")
            self._json(HTTPStatus.OK, result)
        except StoreError as exc:
            self._error(exc.status, str(exc), exc.details)
        except (ConfigError, RecipientError, TemplateError, ImportFileError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except (SharedListError, InboxError, PageError) as exc:
            self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        except smtplib.SMTPAuthenticationError:
            self._error(HTTPStatus.BAD_GATEWAY, AUTH_HINT)
        except (smtplib.SMTPException, OSError) as exc:
            self._error(HTTPStatus.BAD_GATEWAY, f"Couldn't send: {exc}")
        except Exception as exc:
            traceback.print_exc()
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Unexpected error: {exc}")

    def _route(self, method: str, path: str, body: dict) -> dict | None:
        app = self.app
        if path.startswith("/api/templates/"):
            name = unquote(path[len("/api/templates/"):])
            if method == "GET":
                return app.templates.get(name)
            if method == "PUT":
                return app.templates.save(name, body.get("subject"), body.get("text"), body.get("html", ""),
                                          create=bool(body.get("create")))
            return None
        routes = {
            ("GET", "/api/status"): app.status,
            ("GET", "/api/recipients"): app.table.load,
            ("PUT", "/api/recipients"): lambda: app.table.save(body.get("columns"), body.get("rows"),
                                                               body.get("version")),
            ("GET", "/api/tags"): app.tags,
            ("POST", "/api/shared/pull"): app.pull_shared,
            ("POST", "/api/shared/add"): lambda: app.add_shared(body),
            ("POST", "/api/inbox/check"): lambda: app.check_inbox(body),
            ("POST", "/api/unsubscribe"): lambda: app.unsubscribe(body),
            ("POST", "/api/unsubscribe/undo"): lambda: app.allow_again(body),
            ("POST", "/api/import/preview"): lambda: app.import_preview(body),
            ("POST", "/api/import/apply"): lambda: app.import_apply(body),
            ("GET", "/api/templates"): lambda: {"templates": app.templates.list()},
            ("POST", "/api/preview"): lambda: app.preview(body),
            ("POST", "/api/test"): lambda: app.send_test(body),
            ("POST", "/api/send"): lambda: app.start_send(body),
            ("GET", "/api/job"): lambda: app.job.snapshot(),
            ("POST", "/api/job/stop"): app.stop_send,
            # runs: the last 26 hours, enough for "today" in any time zone; the page picks its own day.
            ("GET", "/api/history"): lambda: {"campaigns": app.log.summary(),
                                              "runs": app.log.runs(datetime.now(timezone.utc) - timedelta(hours=26))},
        }
        handler = routes.get((method, path))
        return handler() if handler else None


class LocalServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR would let two programs share the port; don't.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def make_server(app: App, port: int) -> LocalServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    return LocalServer(("127.0.0.1", port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="email-sender ui",
                                     description="Open the email sender in your browser (runs only on this computer).")
    parser.add_argument("--recipients", type=Path, default=Path("data/recipients.csv"),
                        help="recipient list to edit and send to (default: data/recipients.csv)")
    parser.add_argument("--templates", type=Path, default=Path("templates"), help="templates folder (default: templates)")
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="settings file (default: .env)")
    parser.add_argument("--log", type=Path, default=Path("state/sent_log.csv"), help="delivery log")
    parser.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default: 8765)")
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between emails (default: 1)")
    parser.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    args = parser.parse_args(argv)

    app = App(recipients_path=args.recipients, templates_dir=args.templates, env_file=args.env_file,
              log_path=args.log, delay=max(args.delay, 0.0))
    try:
        httpd = make_server(app, args.port)
    except OSError:
        httpd = make_server(app, 0)  # port busy: let the OS pick a free one
    url = f"http://127.0.0.1:{httpd.server_address[1]}/#token={app.token}"
    print("Email sender is running. Open this link if the browser doesn't open by itself:")
    print(f"  {url}")
    print("Keep this window open while you use it. Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.job.state == "running":
            print("\nStopping the send in progress...")
            app.job.stop_requested = True
            if app.job.thread is not None:
                app.job.thread.join(timeout=10)
        httpd.server_close()
        print("Stopped.")
    return 0
