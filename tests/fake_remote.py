"""A throwaway git repository that stands in for the team's private one. Tests never use the network."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from email_sender.config import KEYS, SharedSettings

LIST_FILE = "Automated-Email-Sender/email-newsletter-subscribers.json"
SECRET_FILE = "Accounts/password.txt"
PEOPLE = [
    {"first_name": "Ana", "last_name": "Rossi", "email": "ana@example.com", "subscription_date": "2026-12-04"},
    {"email": "Bo@Example.com", "subscription_date": "2026-12-05"},
    {"first_name": "Yiğit", "last_name": "Öz", "email": "yi@example.com", "subscription_date": "2026-12-06"},
]


def as_file(people, newline="\r\n") -> bytes:
    text = json.dumps({"subscribers": people}, indent=2, ensure_ascii=False) + "\n"
    return text.replace("\n", newline).encode("utf-8")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class FakeRemoteTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        env = {k: v for k, v in os.environ.items() if k not in KEYS and not k.startswith("GIT_")}
        env.update(GIT_CONFIG_COUNT="3", GIT_CONFIG_KEY_0="user.name", GIT_CONFIG_VALUE_0="Test",
                   GIT_CONFIG_KEY_1="user.email", GIT_CONFIG_VALUE_1="test@example.com",
                   GIT_CONFIG_KEY_2="core.autocrlf", GIT_CONFIG_VALUE_2="false")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.remote = self.base / "remote.git"
        self.work = self.base / "teammate"
        self.git("init", "--quiet", "--bare", "--initial-branch=main", str(self.remote), cwd=self.base)
        self.git("config", "uploadpack.allowFilter", "true", cwd=self.remote)
        self.git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.remote)
        self.git("clone", "--quiet", str(self.remote), str(self.work), cwd=self.base)
        self.git("checkout", "--quiet", "-B", "main")
        self.teammate_writes(as_file(PEOPLE), extra={SECRET_FILE: b"top-secret\n"})
        self.settings = SharedSettings(self.remote.as_uri(), LIST_FILE, "main")

    def git(self, *args, cwd=None) -> bytes:
        return subprocess.run(["git", *args], cwd=cwd or self.work, check=True, capture_output=True).stdout

    def teammate_writes(self, content: bytes, extra=None):
        if self.git("ls-remote", "--heads", "origin"):
            self.git("pull", "--quiet", "origin", "main")
        for name, data in {LIST_FILE: content, **(extra or {})}.items():
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "teammate change")
        self.git("push", "--quiet", "origin", "main")

    def remote_file(self, name=LIST_FILE) -> bytes:
        return self.git("cat-file", "blob", f"main:{name}", cwd=self.remote)

    def commit_count(self) -> int:
        return int(self.git("rev-list", "--count", "main", cwd=self.remote))
