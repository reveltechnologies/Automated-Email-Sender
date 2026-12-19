"""The team's subscriber list: one JSON file in a private git repository.

Expected file::

    {"subscribers": [{"first_name": "Ana", "last_name": "Rossi",
                      "email": "ana@example.com", "subscription_date": "2026-11-20"}]}

How the repository is treated:

* Every operation uses a fresh, temporary, history-less download that is
  deleted afterwards. Nothing is checked out and only the subscriber file's
  content is requested, so other files in the repository never reach this
  computer.
* The only changes ever pushed are adding or removing people in that one
  file. The new version is checked before the push, and pushes are never forced, so a
  teammate's change can't be overwritten.
* Commit messages never contain names or addresses. Old versions stay in the
  repository's git history (see docs/Privacy-and-Security.md).

Access uses the git sign-in already set up on this computer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from .config import SharedSettings
from .recipients import Recipient, is_valid_email

SHARED_TAG = "newsletter"  # lets the page and --tag pick just these people
COMMIT_MESSAGE = "Remove an unsubscribed person from the newsletter list"
COMMIT_MESSAGE_MANY = "Remove unsubscribed people from the newsletter list"
ADD_MESSAGE = "Add a person to the newsletter list"
GIT_TIMEOUT = 60
PUSH_ATTEMPTS = 3


class SharedListError(Exception):
    """The shared list can't be read or changed. Nothing should be sent until it can."""


class _PushRejected(Exception):
    """Someone else pushed in the meantime; start again from their version."""


@dataclass(frozen=True)
class SharedPerson:
    email: str
    name: str = ""
    signed_up: str = ""
    first_name: str = ""

    def to_recipient(self) -> Recipient:
        return Recipient(self.email, self.name, frozenset({SHARED_TAG}), first_name=self.first_name)


@dataclass
class SharedPeople:
    people: list[SharedPerson] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- the JSON file
def _clean(value: object) -> str:
    # Collapsing whitespace also removes line breaks (no header injection).
    return " ".join(value.split()) if isinstance(value, str) else ""


def _email_of(entry: dict) -> str:
    return _clean(entry.get("email")).lower()


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("a field appears twice in one entry")
    return result


def _parse(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_no_duplicate_keys)
    except ValueError as exc:  # includes bad JSON and bad encoding
        where = f" (line {exc.lineno})" if isinstance(exc, json.JSONDecodeError) else ""
        raise SharedListError(f"The shared subscriber file isn't valid JSON{where}. "
                              "Fix it on GitHub, then refresh.") from None
    if not isinstance(data, dict) or not isinstance(data.get("subscribers"), list) \
            or not all(isinstance(entry, dict) for entry in data["subscribers"]):
        raise SharedListError('The shared subscriber file doesn\'t have the expected form: {"subscribers": [...]}.')
    return data


def parse_people(raw: bytes) -> SharedPeople:
    result = SharedPeople()
    seen: set[str] = set()
    for number, entry in enumerate(_parse(raw)["subscribers"], start=1):
        email = _email_of(entry)
        if not is_valid_email(email):
            result.skipped.append(f"shared list, entry {number}: missing or invalid email address")
        elif email in seen:
            result.skipped.append(f"shared list, entry {number}: duplicate of {email}")
        else:
            seen.add(email)
            first = _clean(entry.get("first_name"))
            name = " ".join(v for v in (first, _clean(entry.get("last_name"))) if v)
            result.people.append(SharedPerson(email, name, _clean(entry.get("subscription_date")), first))
    return result


def without_person(raw: bytes, *emails: str) -> bytes | None:
    """The file without these people, keeping its layout. None if none of them are in it."""
    gone = {email.strip().lower() for email in emails}
    data = _parse(raw)
    before = data["subscribers"]
    keep = [entry for entry in before if _email_of(entry) not in gone]
    return None if len(keep) == len(before) else _rewrite(raw, data, keep)


def with_person(raw: bytes, email: str, first_name: str = "", last_name: str = "", day: date | None = None) -> bytes | None:
    """The file with one more person at the end, keeping its layout. None if they are already in it."""
    email = email.strip().lower()
    data = _parse(raw)
    if any(_email_of(entry) == email for entry in data["subscribers"]):
        return None
    names = {"first_name": _clean(first_name), "last_name": _clean(last_name)}
    person = {**{key: value for key, value in names.items() if value},
              "email": email, "subscription_date": (day or date.today()).isoformat()}
    return _rewrite(raw, data, [*data["subscribers"], person])


def _rewrite(raw: bytes, data: dict, subscribers: list[dict]) -> bytes:
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    body = text.replace("\r\n", "\n")
    ending = body[len(body.rstrip()):]
    # Reproduce the file's own formatting so the commit shows only the person who was added or removed.
    layouts = [{"indent": indent, "ensure_ascii": ascii_only} for indent in (2, 4, "\t", None)
               for ascii_only in (False, True)]
    layout = next((o for o in layouts if json.dumps(data, **o) == body.rstrip()), layouts[0])
    result = json.dumps({**data, "subscribers": subscribers}, **layout) + ending
    new_raw = (b"\xef\xbb\xbf" if bom else b"") + result.replace("\n", newline).encode("utf-8")

    if _parse(new_raw) != {**data, "subscribers": subscribers}:
        raise SharedListError("Stopped before changing the shared list: the new version didn't pass the safety check.")
    return new_raw


# ---------------------------------------------------------------- git
def _git_env() -> dict[str, str]:
    # Ignore any GIT_DIR etc. inherited from the shell; they would point git at another repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith(("GIT_SSH", "GIT_CONFIG"))}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", LC_ALL="C", GIT_ALLOW_PROTOCOL="https:ssh:file")
    return env


class SharedList:
    def __init__(self, settings: SharedSettings):
        self.settings = settings

    # ---- plumbing ------------------------------------------------------
    def _run(self, args: list[str], *, cwd: str | None = None, data: bytes | None = None) -> bytes:
        try:
            done = subprocess.run(
                ["git", *args], cwd=cwd, env=_git_env(), capture_output=True, timeout=GIT_TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}),
            )
        except FileNotFoundError:
            raise SharedListError("Git isn't installed on this computer. It's needed for the shared "
                                  "subscriber list: https://git-scm.com/downloads") from None
        except subprocess.TimeoutExpired:
            raise SharedListError("GitHub took too long to answer. Check your internet connection "
                                  "and try again.") from None
        if done.returncode != 0:
            self._fail(args[0], done.stderr.decode("utf-8", errors="replace"))
        return done.stdout

    def _fail(self, command: str, stderr: str) -> None:
        low = stderr.lower()
        if "could not resolve host" in low or "failed to connect" in low or "unable to access" in low and "403" not in low:
            raise SharedListError("Can't reach GitHub. Check your internet connection and try again.")
        if command == "push" and ("protected branch" in low or "gh006" in low or "gh013" in low):
            raise SharedListError(f"GitHub doesn't allow direct changes to the '{self.settings.branch}' branch, so the "
                                  "shared list couldn't be updated. Ask the repository owner.")
        if command == "push" and re.search(r"fetch first|non-fast-forward|cannot lock ref|failed to update ref|stale info", low):
            raise _PushRejected
        if any(s in low for s in ("authentication failed", "could not read username", "permission denied",
                                  "repository not found", "403", "access denied", "not appear to be a git repository",
                                  "does not exist")):
            raise SharedListError("No access to the shared subscriber repository. Check SUBSCRIBERS_REPO in .env, and that "
                                  f"you're signed in: run  git ls-remote {self.settings.repo}  in a terminal.")
        if "remote branch" in low and "not found" in low:
            raise SharedListError(f"The shared repository has no '{self.settings.branch}' branch. Check SUBSCRIBERS_BRANCH in .env.")
        if "tell me who you are" in low or "empty ident" in low or "auto-detect email" in low:
            raise SharedListError("Git doesn't know your name yet. Set it once in a terminal: "
                                  'git config --global user.name "Your Name"  and  git config --global user.email you@example.com')
        last = next((line for line in reversed(stderr.strip().splitlines()) if line.strip()), "unknown error")
        raise SharedListError(f"Git problem with the shared list ({command}): {last.strip()}")

    def _download(self, folder: str) -> tuple[str, bytes]:
        """Fetch the newest commit without its files, then just the subscriber file. Returns (mode, content)."""
        s = self.settings
        self._run(["clone", "--quiet", "--bare", "--depth", "1", "--no-tags", "--filter=blob:none",
                   "--branch", s.branch, "--", s.repo, folder])
        entry = self._run(["ls-tree", "-z", "HEAD", "--", s.file], cwd=folder).decode("utf-8").rstrip("\0")
        if not entry:
            raise SharedListError(f"The shared repository has no file '{s.file}'. Check SUBSCRIBERS_FILE in .env.")
        mode, kind, blob = entry.split("\t", 1)[0].split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise SharedListError(f"'{s.file}' in the shared repository isn't a normal file.")
        return mode, self._run(["cat-file", "blob", blob], cwd=folder)

    # ---- operations ----------------------------------------------------
    def pull(self) -> SharedPeople:
        with tempfile.TemporaryDirectory(prefix="email-sender-", ignore_cleanup_errors=True) as tmp:
            return parse_people(self._download(os.path.join(tmp, "repo"))[1])

    def remove(self, *emails: str) -> tuple[bool, SharedPeople]:
        """Delete people from the newest version and push once. Returns (was anyone in it, the list now)."""
        return self._change(lambda raw: without_person(raw, *emails), COMMIT_MESSAGE if len(emails) == 1 else COMMIT_MESSAGE_MANY)

    def add(self, email: str, first_name: str = "", last_name: str = "") -> tuple[bool, SharedPeople]:
        """Add one person to the newest version and push. Returns (were they new, the list now)."""
        if not is_valid_email(email):
            raise SharedListError("That isn't a valid email address.")
        return self._change(lambda raw: with_person(raw, email, first_name, last_name), ADD_MESSAGE)

    def _change(self, edit: Callable[[bytes], bytes | None], message: str) -> tuple[bool, SharedPeople]:
        for _ in range(PUSH_ATTEMPTS):
            with tempfile.TemporaryDirectory(prefix="email-sender-", ignore_cleanup_errors=True) as tmp:
                folder = os.path.join(tmp, "repo")
                mode, raw = self._download(folder)
                new_raw = edit(raw)
                if new_raw is None:
                    return False, parse_people(raw)
                try:
                    self._push(folder, mode, new_raw, message)
                except _PushRejected:
                    continue
                return True, parse_people(new_raw)
        raise SharedListError("The shared list kept changing at the same time. Try again in a moment.")

    def _push(self, folder: str, mode: str, content: bytes, message: str) -> None:
        def git(*args: str, data: bytes | None = None) -> str:
            return self._run(list(args), cwd=folder, data=data).decode("utf-8").strip()

        path = self.settings.file
        blob = git("hash-object", "-w", "--stdin", data=content)
        git("read-tree", "HEAD")
        git("update-index", "--cacheinfo", f"{mode},{blob},{path}")
        tree = git("write-tree", "--missing-ok")  # the other files' contents were never downloaded
        commit = git("commit-tree", tree, "-p", "HEAD", "-m", message)
        changed = git("diff-tree", "-r", "-z", "--no-commit-id", "--no-renames", "--name-status", "HEAD", commit)
        if changed.strip("\0").split("\0") != ["M", path]:
            raise SharedListError("Stopped before changing the shared list: more than the subscriber file would change.")
        git("push", "--quiet", "origin", f"{commit}:refs/heads/{self.settings.branch}")
