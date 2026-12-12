"""SMTP connection and sender identity settings.

Values come from environment variables, optionally pre-loaded from a
``.env`` file. Real environment variables win over the file, so secrets
can be injected by a password manager or CI without being written to disk.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .recipients import is_valid_email

KEYS = (
    "SENDER_EMAIL",
    "SENDER_NAME",
    "REPLY_TO",
    "UNSUBSCRIBE_EMAIL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_SECURITY",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "IMAP_HOST",
    "SUBSCRIBERS_REPO",
    "SUBSCRIBERS_FILE",
    "SUBSCRIBERS_BRANCH",
)
SECURITY_MODES = ("starttls", "ssl")
DEFAULT_PORTS = {"starttls": 587, "ssl": 465}
DEFAULT_SUBSCRIBERS_FILE = "Automated-Email-Sender/email-newsletter-subscribers.json"


class ConfigError(Exception):
    """Raised when required settings are missing or invalid."""


@dataclass(frozen=True)
class Settings:
    sender_email: str
    sender_name: str
    reply_to: str | None
    unsubscribe_email: str
    smtp_host: str
    smtp_port: int
    smtp_security: str
    smtp_username: str
    smtp_password: str = field(repr=False)

    @property
    def display_name(self) -> str:
        return self.sender_name or self.sender_email


@dataclass(frozen=True)
class SharedSettings:
    """Where the team's shared subscriber list is kept (a JSON file in a private git repository)."""

    repo: str
    file: str
    branch: str


@dataclass(frozen=True)
class InboxSettings:
    """The mailbox to check for unsubscribe requests. Uses the same login as sending."""

    host: str
    username: str
    password: str = field(repr=False)
    unsubscribe_email: str = ""


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            raise ConfigError(f"{path}:{lineno}: expected KEY=VALUE")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _read_values(env_file: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        values.update(parse_env_file(env_file))
    values.update({key: os.environ[key] for key in KEYS if key in os.environ})
    return values


def load_shared_settings(env_file: Path | None = Path(".env")) -> SharedSettings | None:
    """The shared list's location, or None if SUBSCRIBERS_REPO isn't set."""
    values = _read_values(env_file)
    repo = values.get("SUBSCRIBERS_REPO", "").strip()
    if not repo:
        return None
    if not repo.startswith(("https://", "ssh://", "git@", "file://")) or any(c.isspace() for c in repo):
        raise ConfigError("SUBSCRIBERS_REPO must be a repository address such as https://github.com/your-org/your-repo.git")
    if repo.startswith("https://") and "@" in repo:
        raise ConfigError("SUBSCRIBERS_REPO must not contain a username, password or token. "
                          "The git sign-in on this computer is used instead.")
    file = values.get("SUBSCRIBERS_FILE", "").strip() or DEFAULT_SUBSCRIBERS_FILE
    if file.startswith(("/", "-", ":")) or "\\" in file or ".." in file.split("/"):
        raise ConfigError("SUBSCRIBERS_FILE must be a path inside the repository, such as folder/subscribers.json")
    branch = values.get("SUBSCRIBERS_BRANCH", "").strip() or "main"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]*", branch):
        raise ConfigError("SUBSCRIBERS_BRANCH isn't a valid branch name")
    return SharedSettings(repo, file, branch)


def load_inbox_settings(env_file: Path | None = Path(".env")) -> InboxSettings | None:
    """The mailbox to check, or None if IMAP_HOST isn't set."""
    host = _read_values(env_file).get("IMAP_HOST", "").strip()
    if not host:
        return None
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?", host):
        raise ConfigError("IMAP_HOST must be a server name such as imap.gmail.com")
    settings = load_settings(env_file, require_smtp=True)
    return InboxSettings(host, settings.smtp_username, settings.smtp_password, settings.unsubscribe_email)


def load_settings(env_file: Path | None = Path(".env"), *, require_smtp: bool = True) -> Settings:
    """Load settings. With ``require_smtp=False`` (previews) no login details are needed."""
    values = _read_values(env_file)

    def get(key: str) -> str:
        return values.get(key, "").strip()

    required = ["SENDER_EMAIL"]
    if require_smtp:
        required += ["SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD"]
    missing = [key for key in required if not get(key)]
    if missing:
        where = f" (looked in the environment and {env_file})" if env_file else ""
        raise ConfigError(f"missing setting(s): {', '.join(missing)}{where}")

    security = (get("SMTP_SECURITY") or "starttls").lower()
    if security not in SECURITY_MODES:
        raise ConfigError(f"SMTP_SECURITY must be one of {', '.join(SECURITY_MODES)}, not {security!r}")

    port_text = get("SMTP_PORT")
    try:
        port = int(port_text) if port_text else DEFAULT_PORTS[security]
    except ValueError:
        raise ConfigError(f"SMTP_PORT must be a number, not {port_text!r}") from None

    sender_email = get("SENDER_EMAIL")
    unsubscribe_email = get("UNSUBSCRIBE_EMAIL") or sender_email
    reply_to = get("REPLY_TO") or None
    for key, value in (("SENDER_EMAIL", sender_email), ("UNSUBSCRIBE_EMAIL", unsubscribe_email), ("REPLY_TO", reply_to)):
        if value is not None and not is_valid_email(value):
            raise ConfigError(f"{key} is not a valid email address: {value!r}")

    return Settings(
        sender_email=sender_email,
        sender_name=" ".join(get("SENDER_NAME").split()),
        reply_to=reply_to,
        unsubscribe_email=unsubscribe_email,
        smtp_host=get("SMTP_HOST"),
        smtp_port=port,
        smtp_security=security,
        smtp_username=get("SMTP_USERNAME"),
        smtp_password=values.get("SMTP_PASSWORD", ""),
    )
