"""Find unsubscribe requests in the mailbox the emails are sent from.

* The mailbox is opened read-only. Nothing is marked as read, moved or deleted.
* Only two kinds of message are looked at: ones from people on our lists that
  mention unsubscribing, and ones with the subject "unsubscribe" (what the
  unsubscribe link in our emails creates). Other mail is never downloaded.
* Every reply quotes our own footer, which contains the word "unsubscribe".
  So only what the person wrote themselves counts, not the quoted part.

Requests come in three kinds: ``clear`` (safe to block at once), ``review``
(a person should read it), and ``unknown`` (a clear request from an address
that isn't on any list, for example because they signed up with another one).
"""

from __future__ import annotations

import html
import imaplib
import re
import ssl
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr

from .blocklist import DoNotEmail
from .config import InboxSettings

LOOK_BACK_DAYS = 180
IMAP_TIMEOUT = 30
MAX_BYTES = 64 * 1024  # enough for the text; skips attachments
SENDERS_PER_SEARCH = 20
MESSAGES_PER_FETCH = 100
EXCERPT_LENGTH = 200

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_CLEAR = frozenset({
    "unsubscribe", "unsubscribe me", "please unsubscribe", "please unsubscribe me", "unsubscribe please",
    "unsubscribe me please", "i want to unsubscribe", "i would like to unsubscribe",
})
_MAYBE_RE = re.compile(
    r"unsubscri|opt(ing)?[ -]?out|(remove|delete|erase) (me|my)\b|take me off|stop (sending|emailing|mailing|contacting)"
    r"|(don'?t|do not) (email|mail|contact|send)|no (more|longer) .{0,20}(email|mail)|\bgdpr\b"
    r"|abmelden|abbestellen|austragen|abonelikten|aboneliğimi|désabonner|disiscri|cancelar.{0,20}suscripci",
    re.IGNORECASE)
# The unsubscribe link in our own emails, in case a reply quotes it without marking it as a quote.
_OUR_LINK = r"/u/[0-9a-f]{48}\b"
_OUR_HTML_LINK_RE = re.compile(
    rf"<a\b[^>]*href\s*=\s*[\"'][^\"']*({_OUR_LINK}|\?subject=unsubscribe\b)[^>]*>.*?</a\s*>", re.IGNORECASE | re.DOTALL)
# Where the quoted message starts. The last three catch our own footer if the quote line isn't recognised.
_QUOTE_RE = re.compile(
    r"^\s*>|^\s*-{2,}\s*(original|forwarded|ursprüngliche)|^\s*_{10,}\s*$|^\s*\*?(from|von|de|kimden|da)\s*:\*?\s.*@"
    r"|<[^<>\s]+@[^<>\s]+>.{0,80}:\s*$"
    r"|^\s*you are receiving this email because|^\s*to unsubscribe, reply with|" + _OUR_LINK,
    re.IGNORECASE)
# "On Mon, 1 Dec 2026, Team <team@x.com> wrote:", which is often wrapped over two or three lines.
_INTRO_START_RE = re.compile(r"^\s*(on|am|le|el|il|op)\b.*\d", re.IGNORECASE)
_INTRO_END_RE = re.compile(r"\b(wrote|schrieb|écrit|escribió|scritto|schreef)\b.{0,120}:\s*$", re.IGNORECASE)
_HTML_QUOTE_RE = re.compile(
    r"<blockquote|<[^>]+(class|id)\s*=\s*[\"']?[^\"'>]*(gmail_quote|gmail_attr|yahoo_quoted|divRplyFwdMsg|moz-cite|appendonsend)",
    re.IGNORECASE)


class InboxError(Exception):
    """The mailbox can't be checked."""


@dataclass(frozen=True)
class Request:
    email: str
    received: float  # when the mail server got it (seconds since 1970)
    kind: str        # clear | review | unknown
    excerpt: str = ""


# ---------------------------------------------------------------- understanding a message
def _plain(text: str) -> str:
    return re.sub(r"[^\w\s]", "", " ".join(text.split())).strip().lower()


def own_words(msg: EmailMessage) -> str:
    """What the sender typed: the text above the quoted message."""
    part = msg.get_body(("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, UnicodeError, ValueError):
        text = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
    if not isinstance(text, str):
        return ""
    if part.get_content_type() == "text/html":
        quote = _HTML_QUOTE_RE.search(text)
        text = text[:quote.start()] if quote else text
        text = _OUR_HTML_LINK_RE.sub(" ", text)
        text = re.sub(r"(?is)<(style|script|head)\b.*?</\1\s*>", " ", text)
        text = re.sub(r"(?i)<(br|/p|/div|/li|/tr)\b[^>]*>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]*>", "", text))
    lines = text.replace("\xa0", " ").splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        if _QUOTE_RE.search(line):
            break
        if _INTRO_START_RE.search(line) and any(_INTRO_END_RE.search(l) for l in lines[index:index + 3]):
            break
        if line.rstrip() == "--":
            break  # signature
        kept.append(line)
    return "\n".join(kept).strip()


def classify(msg: EmailMessage) -> tuple[str, str]:
    """``("clear" | "review" | "", what they wrote)``."""
    if str(msg.get("Auto-Submitted", "no")).strip().lower() not in ("", "no"):
        return "", ""  # out-of-office replies and the like
    words = own_words(msg)
    excerpt = " ".join(words.split())
    excerpt = excerpt[:EXCERPT_LENGTH] + ("…" if len(excerpt) > EXCERPT_LENGTH else "")
    first_line = next((line for line in words.splitlines() if line.strip()), "")
    if _plain(str(msg.get("Subject", ""))) == "unsubscribe" or _plain(first_line) in _CLEAR:
        # The receiving server found that the sender address was probably faked.
        checks = msg.get_all("Authentication-Results") or [""]
        return ("review" if "dmarc=fail" in str(checks[0]).lower() else "clear"), excerpt
    return ("review", excerpt) if _MAYBE_RE.search(words) else ("", "")


# ---------------------------------------------------------------- the mailbox
def open_inbox(settings: InboxSettings) -> imaplib.IMAP4:
    conn = imaplib.IMAP4_SSL(settings.host, ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT)
    try:
        conn.login(settings.username, settings.password)
    except imaplib.IMAP4.error as exc:
        conn.shutdown()
        if isinstance(exc, imaplib.IMAP4.abort):
            raise
        raise InboxError("The mailbox rejected the login. Check SMTP_USERNAME and SMTP_PASSWORD in .env, and that "
                         "IMAP is turned on for this account.") from None
    return conn


def _ok(reply) -> list:
    status, data = reply
    if status != "OK":
        raise InboxError("The mail server refused to search the mailbox. Try again later.")
    return data


def _folders(conn) -> list[str]:
    """Gmail's "All Mail" (so archived mail counts too) or else the inbox, plus the spam folder."""
    everything, junk = "INBOX", None
    for item in _ok(conn.list()):
        match = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', item) if isinstance(item, bytes) else None
        if match:
            flags = match["flags"].lower().split()
            if rb"\all" in flags:
                everything = match["name"].decode("ascii", "replace")
            elif rb"\junk" in flags:
                junk = match["name"].decode("ascii", "replace")
    return [everything, *([junk] if junk else [])]


def _search(conn, *criteria: str) -> list[str]:
    data = _ok(conn.uid("SEARCH", *criteria))
    return data[0].decode("ascii").split() if data and data[0] else []


def _fetch(conn, uids: list[str], what: str) -> Iterable[tuple[str, float, EmailMessage]]:
    """Yield ``(uid, received, message)``. ``what`` must be a BODY.PEEK section, so nothing is marked as read."""
    for start in range(0, len(uids), MESSAGES_PER_FETCH):
        data = _ok(conn.uid("FETCH", ",".join(uids[start:start + MESSAGES_PER_FETCH]), f"(UID INTERNALDATE {what})"))
        for index, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            after = data[index + 1] if index + 1 < len(data) and isinstance(data[index + 1], bytes) else b""
            info = item[0] + b" " + after  # some servers put the details after the message
            uid = re.search(rb"\bUID (\d+)", info)
            received = imaplib.Internaldate2tuple(info)
            if uid and received:
                yield uid[1].decode(), time.mktime(received), message_from_bytes(item[1], policy=policy.default)


def _sender(msg: EmailMessage) -> str:
    return parseaddr(str(msg.get("From", "")))[1].strip().lower()


def _imap_date(day: date) -> str:
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"  # always English, whatever the computer's language


def _any_of(senders: list[str]) -> list[str]:
    terms = [["FROM", f'"{sender}"'] for sender in senders]
    result = terms.pop()
    while terms:
        result = ["OR", *terms.pop(), *result]
    return result


def find_requests(settings: InboxSettings, known: set[str],
                  connect: Callable[[InboxSettings], imaplib.IMAP4] | None = None) -> list[Request]:
    """Every unsubscribe request of the last months, from ``known`` people and from strangers."""
    own = settings.username.lower()
    senders = sorted(e for e in known if e != own and e.isascii() and not set(e) & set('"\\'))
    since = ["SINCE", _imap_date(date.today() - timedelta(days=LOOK_BACK_DAYS))]
    header = "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)]"
    found: list[Request] = []
    conn = None
    try:
        conn = (connect or open_inbox)(settings)
        for folder in _folders(conn):
            _ok(conn.select(folder, readonly=True))
            uids = set(_search(conn, *since, "SUBJECT", '"unsubscribe"'))
            for start in range(0, len(senders), SENDERS_PER_SEARCH):
                uids.update(_search(conn, *since, "TEXT", '"unsubscribe"', *_any_of(senders[start:start + SENDERS_PER_SEARCH])))
                # Replies in which they deleted the quoted part don't contain that word.
                uids.update(_search(conn, *since, "SUBJECT", '"Re:"', *_any_of(senders[start:start + SENDERS_PER_SEARCH])))
            read: list[str] = []
            for uid, received, msg in _fetch(conn, sorted(uids, key=int), header):
                sender = _sender(msg)
                if not sender or sender == own:
                    continue
                if sender in known:
                    read.append(uid)
                elif _plain(str(msg.get("Subject", ""))) == "unsubscribe":
                    found.append(Request(sender, received, "unknown"))
            for _, received, msg in _fetch(conn, read, f"BODY.PEEK[]<0.{MAX_BYTES}>"):
                kind, excerpt = classify(msg)
                if kind and _sender(msg) in known:
                    found.append(Request(_sender(msg), received, kind, excerpt))
    except (imaplib.IMAP4.error, OSError) as exc:
        raise InboxError(f"The mailbox couldn't be checked for unsubscribe requests ({exc or type(exc).__name__}). "
                         "Check your internet connection and IMAP_HOST in .env.") from None
    finally:
        if conn is not None:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    return found


def check_requests(settings: InboxSettings, known: set[str], blocklist: DoNotEmail,
                   connect: Callable[[InboxSettings], imaplib.IMAP4] | None = None) -> list[Request]:
    """Find open requests (one per person, newest first) and stop emails to everyone who clearly asked.

    Blocking is all this does: it can be undone, because a sender address can
    be faked. Deleting someone's details stays a person's decision. Requests
    from before someone was allowed again (or the request was dismissed) are left out.
    """
    best: dict[str, Request] = {}
    for request in find_requests(settings, known, connect):
        if request.received <= blocklist.allowed_at(request.email):
            continue
        if request.kind == "unknown" and blocklist.matching([request.email]):
            continue  # handled before: their details are already gone
        current = best.get(request.email)
        if current is None or (request.kind == "clear", request.received) > (current.kind == "clear", current.received):
            best[request.email] = request
    for request in best.values():
        if request.kind == "clear":
            blocklist.add(request.email)
    return sorted(best.values(), key=lambda r: r.received, reverse=True)
