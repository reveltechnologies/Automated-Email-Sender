"""An in-memory mailbox that answers like Gmail's IMAP server. Tests never log in anywhere."""

import re
import time
from email.message import EmailMessage

FOOTER = ('You are receiving this email because you signed up for updates from Example Team.\n'
          'To unsubscribe, reply with "unsubscribe" or write to team@example.com.\n')
QUOTED = "\nOn Mon, 1 Dec 2026 at 10:00, Example Team <team@example.com> wrote:\n" + \
         "".join(f"> {line}\n" for line in ("Hi Ana,", "", *FOOTER.splitlines()))


def mail(sender, subject="Re: Hello", text="", *, html=None, **headers) -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, "team@example.com", subject
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    msg.set_content(text)
    if html is not None:
        msg.set_content(html, subtype="html")
    return msg.as_bytes()


class FakeInbox:
    def __init__(self, gmail=True):
        self.folders = {'"[Gmail]/All Mail"' if gmail else "INBOX": [], '"[Gmail]/Spam"': []}
        self.gmail = gmail
        self.fetched = []  # (what, uid)
        self.error = None
        self.logged_out = False

    def add(self, raw, *, age=3600, folder=0):
        box = list(self.folders.values())[folder]
        box.append((str(len(box) + 1), time.time() - age, raw))

    # ---- the parts of imaplib.IMAP4 that are used
    def __call__(self, settings):
        if self.error:
            raise self.error
        return self

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
                      *([b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"'] if self.gmail else []),
                      b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"']

    def select(self, folder, readonly=False):
        assert readonly, "the mailbox must be opened read-only"
        self.current = self.folders[folder]
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [" ".join(uid for uid, _, raw in self.current if self.matches(raw, list(args))).encode()]
        assert command == "FETCH"
        uids, what = args
        assert "BODY.PEEK[" in what and "BODY[" not in what, "messages must not be marked as read"
        result = []
        for uid, when, raw in self.current:
            if uid in uids.split(","):
                self.fetched.append(("header" if "HEADER" in what else "whole", uid))
                content = raw.split(b"\n\n")[0] + b"\n\n" if "HEADER" in what else raw
                stamp = time.strftime("%d-%b-%Y %H:%M:%S +0000", time.gmtime(when))
                result += [(f'{uid} (UID {uid} INTERNALDATE "{stamp}" BODY[] {{{len(content)}}}'.encode(), content), b")"]
        return "OK", result

    def logout(self):
        self.logged_out = True

    def matches(self, raw, criteria):
        text = raw.decode().lower()
        subject = re.search(r"^subject: (.*)$", text, re.M)[1]
        sender = re.search(r"^from: (.*)$", text, re.M)[1]

        def term():
            key = criteria.pop(0)
            if key == "OR":
                return any([term(), term()])
            value = criteria.pop(0).strip('"').lower()
            return {"SINCE": lambda: bool(re.fullmatch(r"\d\d-[a-z]{3}-\d{4}", value)), "FROM": lambda: value in sender,
                    "SUBJECT": lambda: value in subject, "TEXT": lambda: value in text}[key]()

        results = []
        while criteria:
            results.append(term())
        return all(results)
