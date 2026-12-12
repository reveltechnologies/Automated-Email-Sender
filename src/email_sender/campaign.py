"""Work out who a campaign goes to and build the messages; shared by the CLI and the web page."""

from __future__ import annotations

from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

from .blocklist import DoNotEmail
from .config import Settings
from .recipients import LoadResult, Recipient, load_recipients
from .sender import SendLog, build_message
from .templates import EmailTemplate, render


@dataclass
class Plan:
    campaign: str
    eligible: list[Recipient] = field(default_factory=list)
    already_sent: int = 0
    pending: list[Recipient] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def plan_campaign(recipients_path: Path, tags: set[str] | None, campaign: str, log: SendLog,
                  limit: int | None = None, *, shared: list[Recipient] | None = None,
                  blocklist: DoNotEmail | None = None) -> Plan:
    """Combine the local list with the ``shared`` people (if any) and leave out everyone who opted out.

    Someone on both lists gets one email. A blocked status in the local list
    and the do-not-email list both apply to shared people too.
    """
    if shared is not None and not recipients_path.is_file():
        loaded = LoadResult()  # only using the shared list
    else:
        loaded = load_recipients(recipients_path, tags or None)
    if shared:
        wanted = {t.lower() for t in tags} if tags else None
        known = {r.email for r in loaded.recipients} | loaded.blocked
        loaded.recipients += [r for r in shared if r.email not in known and (wanted is None or r.tags & wanted)]
    if blocklist is not None:
        removed = blocklist.matching(r.email for r in loaded.recipients)
        loaded.skipped += [f"{r.email} is on the do-not-email list" for r in loaded.recipients if r.email in removed]
        loaded.recipients = [r for r in loaded.recipients if r.email not in removed]
    already = log.sent_to(campaign)
    pending = [r for r in loaded.recipients if r.email not in already]
    if limit is not None:
        pending = pending[:limit]
    return Plan(
        campaign=campaign,
        eligible=loaded.recipients,
        already_sent=len(already & {r.email for r in loaded.recipients}),
        pending=pending,
        skipped=loaded.skipped,
    )


def build_messages(settings: Settings, template: EmailTemplate,
                   recipients: list[Recipient]) -> list[tuple[Recipient, EmailMessage]]:
    """Render every message up front so a template problem shows before the first send."""
    return [(r, build_message(settings, r, render(template, r))) for r in recipients]


def sample_recipient(plan: Plan | None, fallback_email: str) -> Recipient:
    if plan is not None and (plan.pending or plan.eligible):
        return (plan.pending or plan.eligible)[0]
    return Recipient(email=fallback_email)


def build_test_message(settings: Settings, template: EmailTemplate, sample: Recipient, to: str) -> EmailMessage:
    """A copy rendered for ``sample`` but addressed only to ``to``, marked [TEST].

    Its unsubscribe link belongs to ``to`` too, so trying the button never unsubscribes the sample person.
    """
    rendered = render(template, sample)
    msg = build_message(settings, Recipient(to), rendered)
    msg.replace_header("Subject", f"[TEST] {rendered.subject}")
    return msg
