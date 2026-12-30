"""Build one message per recipient and deliver them over a single SMTP session.

Every message is addressed to exactly one person. Recipients are never put
together in To/Cc/Bcc, so no subscriber can see another subscriber's address.
"""

from __future__ import annotations

import csv
import html
import os
import secrets
import smtplib
import ssl
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import EmailPolicy
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from urllib.parse import quote

from .config import Settings
from .recipients import Recipient
from .templates import UNSUBSCRIBE_MARK, RenderedEmail
from .unsubscribe_page import link_for

LOG_FIELDS = ("timestamp", "campaign", "email", "result", "detail")


class _MailPolicy(EmailPolicy):
    """Python's standard rules, except that long List-Unsubscribe links aren't encoded, which would break them."""

    def fold(self, name, value):
        if name.lower() != "list-unsubscribe":
            return super().fold(name, value)
        return f"{name}: {str(value).replace(', ', f',{self.linesep} ')}{self.linesep}"

    def fold_binary(self, name, value):
        return self.fold(name, value).encode("ascii") if name.lower() == "list-unsubscribe" else super().fold_binary(name, value)


def footer_text(settings: Settings, link: str | None = None) -> str:
    how = (f'To unsubscribe, open {link}\nYou can also reply with "unsubscribe" or write to {settings.unsubscribe_email}.\n'
           if link else f'To unsubscribe, reply with "unsubscribe" or write to {settings.unsubscribe_email}.\n')
    return f"\n--\nYou are receiving this email because you signed up for updates from {settings.display_name}.\n{how}"


def unsubscribe_href(settings: Settings, link: str | None = None) -> str:
    """Where the unsubscribe button goes, ready for an HTML attribute: the online page or, without one, a ready-made
    email that the mailbox check recognises."""
    return html.escape(link or f"mailto:{quote(settings.unsubscribe_email, safe='@')}?subject=unsubscribe&body=unsubscribe")


def footer_html(settings: Settings, link: str | None = None) -> str:
    name = html.escape(settings.display_name)
    addr = html.escape(settings.unsubscribe_email)
    # The button comes after the sentence above it, because inbox.py uses that sentence to spot our own footer in quoted replies.
    how = (f'To unsubscribe, use the button, or reply with "unsubscribe" to {addr}.' if link else
           f'To unsubscribe, use the button and send the email it opens, or reply with "unsubscribe" to {addr}.')
    href = unsubscribe_href(settings, link)
    return (
        '<hr><p style="font-size:12px;color:#666">'
        f"You are receiving this email because you signed up for updates from {name}. {how}</p>"
        f'<p><a href="{href}" style="display:inline-block;padding:8px 16px;border:1px solid #bbb;border-radius:6px;'
        'background:#f5f5f5;color:#333;font-family:Arial,Helvetica,sans-serif;font-size:13px;'
        'text-decoration:none">Unsubscribe</a></p>'
    )


def _append_html_footer(body: str, footer: str) -> str:
    index = body.lower().rfind("</body>")
    if index == -1:
        return body + footer
    return body[:index] + footer + body[index:]


def build_message(settings: Settings, recipient: Recipient, rendered: RenderedEmail) -> EmailMessage:
    page = settings.unsubscribe_page
    link = link_for(page, recipient.email) if page else None
    msg = EmailMessage(policy=_MailPolicy())
    msg["From"] = formataddr((settings.sender_name, settings.sender_email))
    msg["To"] = formataddr((recipient.name, recipient.email))
    msg["Subject"] = rendered.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=settings.sender_email.rpartition("@")[2])
    if settings.reply_to:
        msg["Reply-To"] = settings.reply_to
    mailto = f"<mailto:{settings.unsubscribe_email}?subject=unsubscribe>"
    msg["List-Unsubscribe"] = f"<{link}>, {mailto}" if link else mailto
    if link:
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"  # lets Gmail and others show their own Unsubscribe link
    msg.set_content(rendered.text + footer_text(settings, link))
    if rendered.html is None:
        # Plain text only: no HTML part means nothing for a mailing service to put a tracking image in, and
        # Gmail treats it more like a personal email. The written link and List-Unsubscribe cover unsubscribing.
        return msg
    body_html = rendered.html
    if UNSUBSCRIBE_MARK in body_html:  # the template has its own place for the link
        body_html = body_html.replace(UNSUBSCRIBE_MARK, unsubscribe_href(settings, link))
    else:
        body_html = _append_html_footer(body_html, footer_html(settings, link))
    msg.add_alternative(body_html, subtype="html")
    return msg


class SendLog:
    """Append-only CSV of every delivery attempt, used to resume interrupted runs.

    It contains subscriber addresses, so it lives in ``state/`` (git-ignored).
    """

    def __init__(self, path: Path):
        self.path = path

    def sent_to(self, campaign: str) -> set[str]:
        if not self.path.is_file():
            return set()
        with self.path.open(newline="", encoding="utf-8") as fh:
            return {
                row["email"]
                for row in csv.DictReader(fh)
                if row.get("campaign") == campaign and row.get("result") == "sent"
            }

    def addresses(self) -> set[str]:
        """Everyone in the log who can still be identified."""
        if not self.path.is_file():
            return set()
        with self.path.open(newline="", encoding="utf-8") as fh:
            return {email for row in csv.DictReader(fh) if "@" in (email := (row.get("email") or "").strip().lower())}

    def summary(self) -> list[dict]:
        """Per campaign: how many people got it, how many still failed, and when it last ran."""
        if not self.path.is_file():
            return []
        campaigns: dict[str, dict] = {}
        with self.path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                entry = campaigns.setdefault(row.get("campaign", ""), {"sent": set(), "failed": set(), "last": ""})
                (entry["sent"] if row.get("result") == "sent" else entry["failed"]).add(row.get("email", ""))
                entry["last"] = max(entry["last"], row.get("timestamp", ""))
        result = [
            {"campaign": name, "sent": len(e["sent"]), "failed": len(e["failed"] - e["sent"]), "last": e["last"]}
            for name, e in campaigns.items()
        ]
        return sorted(result, key=lambda item: item["last"], reverse=True)

    def runs(self, since: datetime, gap: timedelta = timedelta(minutes=20)) -> list[dict]:
        """Sends since ``since`` grouped into runs: one campaign without a pause longer than ``gap``.

        Only times and counts, no addresses, for the page's timeline.
        """
        if not self.path.is_file():
            return []
        rows = []
        with self.path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                try:
                    when = datetime.fromisoformat(row.get("timestamp", ""))
                except ValueError:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when >= since:
                    rows.append((when, row.get("campaign", ""), row.get("result") == "sent", row.get("email", "")))
        runs: list[dict] = []
        for when, campaign, ok, email in sorted(rows, key=lambda r: r[0]):
            last = runs[-1] if runs else None
            if last is None or last["campaign"] != campaign or when - last["end"] > gap:
                last = {"campaign": campaign, "start": when, "end": when, "sent": set(), "failed": set()}
                runs.append(last)
            last["end"] = when
            (last["sent"] if ok else last["failed"]).add(email)
        return [{"campaign": r["campaign"], "start": r["start"].isoformat(timespec="seconds"),
                 "end": r["end"].isoformat(timespec="seconds"), "sent": len(r["sent"]),
                 "failed": len(r["failed"] - r["sent"])} for r in runs]

    def record(self, campaign: str, email: str, result: str, detail: str = "") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.path.exists()
        with self.path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if is_new:
                writer.writerow(LOG_FIELDS)
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            writer.writerow([timestamp, campaign, email, result, detail])

    def forget(self, email: str) -> bool:
        """Replace a person's address with a random label, so the totals stay right but they can't be identified."""
        email = email.strip().lower()
        if not self.path.is_file():
            return False
        with self.path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        label = f"deleted-{secrets.token_hex(6)}"
        column = LOG_FIELDS.index("email")
        found = False
        for row in rows[1:]:
            if len(row) > column and row[column].strip().lower() == email:
                row[column:] = [label, *row[column + 1:column + 2], ""]  # the detail text can contain the address
                found = True
        if found:
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                with tmp.open("w", newline="", encoding="utf-8") as fh:
                    csv.writer(fh).writerows(rows)
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)
        return found


def open_smtp(settings: Settings, timeout: float = 30.0) -> smtplib.SMTP:
    """Connect and log in. Only encrypted connections are supported."""
    context = ssl.create_default_context()
    if settings.smtp_security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=timeout, context=context
        )
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout)
    try:
        if settings.smtp_security == "starttls":
            server.ehlo()
            server.starttls(context=context)  # raises if the server can't encrypt
            server.ehlo()
        try:
            server.login(settings.smtp_username, settings.smtp_password)
        except smtplib.SMTPServerDisconnected as exc:
            # Gmail sometimes hangs up on a bad password instead of answering 535.
            raise smtplib.SMTPAuthenticationError(535, b"server closed the connection during login") from exc
    except BaseException:
        server.close()
        raise
    return server


def _quit(server: smtplib.SMTP) -> None:
    try:
        server.quit()
    except (smtplib.SMTPException, OSError):
        server.close()


def send_test(settings: Settings, msg: EmailMessage, connect: Callable[[Settings], smtplib.SMTP] = open_smtp) -> None:
    server = connect(settings)
    try:
        server.send_message(msg)
    finally:
        _quit(server)


@dataclass
class SendReport:
    sent: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    stopped: bool = False


def send_all(
    settings: Settings,
    messages: Sequence[tuple[Recipient, EmailMessage]],
    *,
    campaign: str,
    log: SendLog,
    delay: float = 1.0,
    connect: Callable[[Settings], smtplib.SMTP] = open_smtp,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] = print,
    on_result: Callable[[Recipient, str, str], None] | None = None,
    should_stop: Callable[[], bool] = lambda: False,
) -> SendReport:
    """Send each message, logging every attempt as it happens.

    A refused recipient is logged and skipped. Any other SMTP or network
    error stops the run (after logging), because it usually means every
    following message would fail too; re-running resumes where it stopped.
    ``should_stop`` is checked before each message so a run can be stopped
    cleanly between two emails.
    """
    report = SendReport()
    total = len(messages)

    def finish(recipient: Recipient, result: str, detail: str = "") -> None:
        log.record(campaign, recipient.email, result, detail)
        if result == "sent":
            report.sent += 1
        else:
            report.failed.append((recipient.email, detail))
        if on_result is not None:
            on_result(recipient, result, detail)

    server = connect(settings)
    try:
        for index, (recipient, msg) in enumerate(messages, start=1):
            if index > 1 and delay > 0 and not should_stop():
                sleep(delay)
            if should_stop():
                report.stopped = True
                progress(f"Stopped after {index - 1} of {total}.")
                break
            try:
                server.send_message(msg)
            except smtplib.SMTPRecipientsRefused as exc:
                detail = "; ".join(f"{code} {reason.decode(errors='replace')}" for code, reason in exc.recipients.values())
                finish(recipient, "failed", detail)
                progress(f"[{index}/{total}] refused {recipient.email}: {detail}")
                continue
            except (smtplib.SMTPException, OSError) as exc:
                finish(recipient, "failed", str(exc))
                raise
            finish(recipient, "sent")
            progress(f"[{index}/{total}] sent to {recipient.email}")
    finally:
        _quit(server)
    return report
