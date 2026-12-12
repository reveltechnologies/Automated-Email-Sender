"""Runs the real online unsubscribe page on this computer. Tests never contact Cloudflare."""

import os
import shutil
import subprocess
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from email_sender.config import UnsubscribePage
from email_sender.unsubscribe_page import read_key

ROOT = Path(__file__).resolve().parent.parent
SECRET = "0123456789abcdef" * 4  # only for tests


def start_page(test: unittest.TestCase, **env) -> UnsubscribePage:
    node = shutil.which("node")
    if node is None:
        test.skipTest("Node.js is not installed")
    process = subprocess.Popen(
        [node, "--experimental-sqlite", "--no-warnings", str(ROOT / "tests" / "run_worker.mjs"),
         str(ROOT / "unsubscribe-page" / "worker.js")],
        env={**os.environ, "SENDER_NAME": "Example <Team>", "READ_KEY": read_key(SECRET) + "\n", **env},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def stop():
        process.kill()
        process.communicate()

    port = process.stdout.readline().strip()
    if not port:
        _, error = process.communicate()
        if "bad option" in error:
            test.skipTest("this Node.js is too old (22.5 or newer is needed)")
        test.fail(error)
    test.addCleanup(stop)
    return UnsubscribePage(f"http://127.0.0.1:{port}", SECRET)


def visit(url: str, method="GET", data=None, headers=None):
    """Open a link like a browser would. Returns (status, text, headers)."""
    request = urllib.request.Request(url, method=method, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.read().decode("utf-8"), answer.headers
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read().decode("utf-8"), exc.headers


def click_unsubscribe(link: str) -> None:
    status, text, _ = visit(link, "POST", b"")
    assert status == 200 and "You're unsubscribed" in text.replace("&#39;", "'"), text
