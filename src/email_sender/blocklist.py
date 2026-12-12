"""People who asked to be removed, remembered without keeping their details.

Deleting someone everywhere would let the next import add them again. So a
keyed fingerprint (HMAC-SHA256) of their address is kept: enough to recognise
the address if it turns up again, but the address can't be read back from it.
Someone who has this file can still test whether a given address is in it,
so it stays in ``state/`` (git-ignored).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from datetime import date
from pathlib import Path

from .recipients import RecipientError

FILE_NAME = "do_not_email.json"


class DoNotEmail:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict:
        if not self.path.is_file():
            return {"key": secrets.token_hex(32), "blocked": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            bytes.fromhex(data["key"])
            if not data["key"] or not isinstance(data["blocked"], dict):
                raise ValueError
            return data
        except (ValueError, KeyError, TypeError):
            # Treating a damaged file as empty would email people who opted out.
            raise RecipientError(f"The do-not-email list ({self.path}) is damaged, so nothing can be sent. "
                                 "Restore it from a backup.") from None

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _fingerprint(key: str, email: str) -> str:
        return hmac.new(bytes.fromhex(key), email.strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()

    def matching(self, emails) -> set[str]:
        """Which of these addresses must not be emailed."""
        data = self._load()
        if not data["blocked"]:
            return set()
        return {email for email in emails if self._fingerprint(data["key"], email) in data["blocked"]}

    def add(self, email: str) -> None:
        data = self._load()
        data["blocked"].setdefault(self._fingerprint(data["key"], email), date.today().isoformat())
        self._save(data)

    def remove(self, email: str) -> bool:
        data = self._load()
        found = data["blocked"].pop(self._fingerprint(data["key"], email), None) is not None
        if found:
            self._save(data)
        return found
