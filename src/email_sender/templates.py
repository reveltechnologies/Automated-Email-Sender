"""Email templates: a subject line plus a plain-text (and optional HTML) body.

A text template looks like::

    Subject: Welcome to the beta, $first_name!

    Hi $first_name,
    ...

Placeholders use ``$name`` / ``${name}`` syntax; write ``$$`` for a literal
dollar sign. Only the placeholders in ``PLACEHOLDERS`` are allowed, so a
typo fails before anything is sent instead of reaching subscribers.

The HTML version can also use ``$unsubscribe_url`` as a link's address, to choose
where the unsubscribe link goes. Without it, sender.py adds a button at the end.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path
from string import Template

from .recipients import Recipient

PLACEHOLDERS = ("name", "first_name", "email")
NAME_FALLBACK = "there"
UNSUBSCRIBE_URL = "unsubscribe_url"
# Stands for the unsubscribe address in a rendered email until sender.py, which knows the address, fills it in.
UNSUBSCRIBE_MARK = "{unsubscribe-address-goes-here}"
_UNSUBSCRIBE_LINK_RE = re.compile(r"<a\b[^>]*\shref\s*=\s*([\"'])\$(unsubscribe_url|\{unsubscribe_url\})\1", re.IGNORECASE)


class TemplateError(Exception):
    """Raised when a template file is malformed or uses unknown placeholders."""


@dataclass(frozen=True)
class EmailTemplate:
    subject: str
    text: str
    html: str | None = None


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str | None = None


def _check(source: str, label: str, allowed_names: tuple[str, ...] = PLACEHOLDERS) -> None:
    tmpl = Template(source)
    if not tmpl.is_valid():
        raise TemplateError(f"{label}: stray '$' - write '$$' for a literal dollar sign")
    unknown = sorted(set(tmpl.get_identifiers()) - set(allowed_names))
    if unknown:
        allowed = ", ".join(f"${p}" for p in allowed_names)
        raise TemplateError(f"{label}: unknown placeholder(s) {', '.join('$' + u for u in unknown)} (allowed: {allowed})")


def compose_template_text(subject: str, body: str) -> str:
    """The on-disk form of a text template."""
    body = body.replace("\r\n", "\n").strip("\n")
    return f"Subject: {subject.strip()}\n\n{body}\n"


def split_template_text(raw: str) -> tuple[str, str] | None:
    """Return (subject, body), or None if ``raw`` has no 'Subject:' header."""
    header, sep, body = raw.replace("\r\n", "\n").partition("\n\n")
    if not sep or not header.lower().startswith("subject:"):
        return None
    return header[len("subject:"):].strip(), body.strip("\n") + "\n"


def parse_template(raw: str, html_body: str | None = None, label: str = "template",
                   html_label: str = "HTML version") -> EmailTemplate:
    parts = split_template_text(raw)
    if parts is None:
        raise TemplateError(f"{label}: must start with a 'Subject: ...' line followed by a blank line")
    subject, body = parts
    if not subject or "\n" in subject:
        raise TemplateError(f"{label}: the subject must be a single, non-empty line")
    _check(subject, f"{label} (subject)")
    _check(body, label)
    if html_body is not None:
        _check(html_body, html_label, (*PLACEHOLDERS, UNSUBSCRIBE_URL))
        visible = re.sub(r"(?s)<!--.*?-->", "", html_body)
        if UNSUBSCRIBE_URL in Template(html_body).get_identifiers() and not _UNSUBSCRIBE_LINK_RE.search(visible):
            # Otherwise the email would go out without a working unsubscribe link.
            raise TemplateError(f'{html_label}: use $unsubscribe_url as the address of a link: <a href="$unsubscribe_url">Unsubscribe</a>')
    return EmailTemplate(subject=subject, text=body, html=html_body)


def load_template(text_path: Path, html_path: Path | None = None) -> EmailTemplate:
    raw = text_path.read_text(encoding="utf-8-sig")
    html_body = html_path.read_text(encoding="utf-8-sig") if html_path else None
    return parse_template(raw, html_body, str(text_path), str(html_path))


def nickname(email: str) -> str:
    """What to call someone without a name: their address before the @, without a +tag (ana.r+news@ -> ana.r)."""
    return email.rpartition("@")[0].split("+")[0].strip()


def placeholder_values(recipient: Recipient) -> dict[str, str]:
    """$first_name is the first name if there is one, otherwise the address before the @ (also with only a last name)."""
    first = recipient.first_name if recipient.first_name is not None else (recipient.name.split() or [""])[0]
    fallback = nickname(recipient.email) or NAME_FALLBACK
    return {
        "name": recipient.name or fallback,
        "first_name": first or fallback,
        "email": recipient.email,
    }


def render(template: EmailTemplate, recipient: Recipient) -> RenderedEmail:
    values = placeholder_values(recipient)
    html_body = None
    if template.html is not None:
        # Names come from a CSV that may contain anything; never let them become markup.
        escaped = {key: html.escape(value) for key, value in values.items()}
        html_body = Template(template.html).substitute(escaped, **{UNSUBSCRIBE_URL: UNSUBSCRIBE_MARK})
    return RenderedEmail(
        subject=Template(template.subject).substitute(values),
        text=Template(template.text).substitute(values),
        html=html_body,
    )
