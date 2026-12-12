"""Links to the online unsubscribe page, and asking that page who used theirs.

The page (``unsubscribe-page/worker.js``) runs on Cloudflare, so it is told as
little as possible: each link holds a code made from the person's address with
a secret that never leaves this computer. The page only remembers which codes
were used. Matching codes to people happens here.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import secrets
import urllib.error
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlencode

from . import __version__
from .config import ConfigError, UnsubscribePage, load_unsubscribe_secret

TIMEOUT = 20
MAX_ANSWER = 1024 * 1024  # one answer holds at most 1,000 codes, about 70 KB
MAX_ANSWERS = 1000
_CODE = re.compile(r"[0-9a-f]{32}")


class PageError(Exception):
    """The unsubscribe page can't be checked. Nothing should be sent until it can."""


def _sign(key: str, text: str) -> str:
    return hmac.new(key.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def read_key(secret: str) -> str:
    """What the page needs (READ_KEY): enough to check links and to answer us, not enough to make a person's code."""
    return _sign(secret, "email-sender read v1")


def code_for(page: UnsubscribePage, email: str) -> str:
    return _sign(_sign(page.secret, "email-sender link v1"), email.strip().lower())[:32]


def link_for(page: UnsubscribePage, email: str) -> str:
    code = code_for(page, email)
    return f"{page.url}/u/{code}{_sign(read_key(page.secret), code)[:16]}"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never pass the key on to another address


def _ask(page: UnsubscribePage, after: str) -> dict:
    request = urllib.request.Request(
        f"{page.url}/api/unsubscribed?{urlencode({'after': after})}",
        headers={"Authorization": f"Bearer {read_key(page.secret)}", "User-Agent": f"email-sender/{__version__}"},
    )
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=TIMEOUT) as answer:
            raw = answer.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        reason = {401: "its READ_KEY doesn't belong to the UNSUBSCRIBE_SECRET in .env",
                  404: "there is no unsubscribe page at UNSUBSCRIBE_URL",
                  500: "its DB or READ_KEY setting in Cloudflare is missing or wrong"}.get(exc.code, f"it answered with error {exc.code}")
        raise PageError(f"The unsubscribe page couldn't be checked: {reason}.") from None
    except (OSError, http.client.HTTPException):
        raise PageError("The unsubscribe page can't be reached. Check your internet connection and UNSUBSCRIBE_URL in .env.") from None
    try:
        data = json.loads(raw) if len(raw) <= MAX_ANSWER else None
        if not isinstance(data["more"], bool) or not all(
                _CODE.fullmatch(entry["code"]) and type(entry["at"]) in (int, float) for entry in data["unsubscribed"]):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise PageError("The unsubscribe page gave an answer that makes no sense. Check UNSUBSCRIBE_URL in .env.") from None
    return data


def fetch_used_codes(page: UnsubscribePage) -> dict[str, float]:
    """Every code that was used to unsubscribe, and when (seconds since 1970)."""
    used: dict[str, float] = {}
    after = ""
    for _ in range(MAX_ANSWERS):
        data = _ask(page, after)
        used.update((entry["code"], entry["at"] / 1000) for entry in data["unsubscribed"])
        if not data["more"]:
            return used
        last = max((entry["code"] for entry in data["unsubscribed"]), default="")
        if last <= after:
            break
        after = last
    raise PageError("The unsubscribe page gave an answer that makes no sense. Check UNSUBSCRIBE_URL in .env.")


def used_by(page: UnsubscribePage, used: dict[str, float], emails: Iterable[str]) -> dict[str, float]:
    """Which of these addresses unsubscribed, and when."""
    return {email: used[code] for email in emails if (code := code_for(page, email)) in used} if used else {}


def key_for_cloudflare(env_file: Path) -> tuple[str, bool]:
    """The READ_KEY value, and whether a new UNSUBSCRIBE_SECRET had to be added to ``env_file`` for it."""
    secret = load_unsubscribe_secret(env_file)
    if secret:
        return read_key(secret), False
    if not env_file.is_file():
        raise ConfigError(f"{env_file} doesn't exist yet. Copy .env.example to .env and fill it in first.")
    secret = secrets.token_hex(32)
    raw = env_file.read_bytes()
    lines = ["", "# Makes the personal unsubscribe links. Never share or change it: links in emails already sent would stop working.",
             f"UNSUBSCRIBE_SECRET={secret}", ""]
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    with env_file.open("ab") as fh:
        fh.write((b"" if raw.endswith(b"\n") or not raw else newline) + newline.join(line.encode() for line in lines))
    if load_unsubscribe_secret(env_file) != secret:
        raise ConfigError(f"UNSUBSCRIBE_SECRET couldn't be saved. Check {env_file}.")
    return read_key(secret), True
