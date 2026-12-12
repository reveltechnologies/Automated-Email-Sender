# Privacy and Security

This tool handles people's personal data (names and email addresses) and an email account password. These rules apply to everyone working on or running it.

## Never commit

| File | Why | Protected by |
| --- | --- | --- |
| `.env` | SMTP password, and the secret behind the unsubscribe links | `.gitignore` |
| `data/*.csv` (except the example) | Subscriber names and addresses | `.gitignore` |
| `state/` | Delivery log containing addresses, and the do-not-email list | `.gitignore` |

If one of these is ever committed or pushed, **change the SMTP password straight away** and remove the file from git history. Deleting the file in a new commit is not enough.

Use only made-up `@example.com` addresses in tests, examples, issues and pull requests. Don't paste real subscriber data or `sent_log.csv` contents into an issue.

## Built-in protections

- **One message per recipient.** Addresses are never grouped in To, Cc or Bcc, so no subscriber sees another subscriber's address.
- **Encrypted SMTP only** (STARTTLS or SSL, with certificate verification). The tool refuses to connect without encryption.
- **Header-injection safe.** Line breaks are removed from CSV values, addresses are validated, and Python's email library rejects headers containing line breaks.
- **HTML-escaped placeholders.** A name like `<script>` is shown as text, not run as markup.
- **The password is hidden from logs.** It is never printed and is left out of any debug output of the settings.
- **Preview by default.** On the command line, sending needs `--send` and a typed `yes`. On the page, it needs a confirmation click.

## The web page (`email-sender ui`)

- It listens only on `127.0.0.1`, so other computers on your network can't reach it.
- Every data request needs a random access key that is created each time the page is started. The key is in the link the terminal prints. It sits after the `#`, so browsers never send it to any server or save it in logs.
- Requests from other websites are refused (the server checks where each request comes from), and the page is protected by a strict Content-Security-Policy. Email HTML previews are shown in a fully sandboxed frame.
- The page never receives the SMTP password. It only learns whether sending is configured.
- Anyone who can use your Windows account while the page is running could use it, just as they could open your files. Stop it with Ctrl+C when you're done.

## Consent and unsubscribing

Only email people who **signed up** to test or to receive updates. Laws such as GDPR (EU/UK) and CAN-SPAM (US) require consent and a working way to opt out:

- Every email includes an unsubscribe footer and a `List-Unsubscribe` header. They point to the [online page](Unsubscribe-Page) if it's set up, and to `UNSUBSCRIBE_EMAIL`. Someone must read that inbox.
- When someone asks to unsubscribe without using the button, use **Unsubscribe…** on the web page before the next mailing. It deletes their details, as described below.
- Keep a note of when and how each person signed up. **Import…** on the web page does this for you: it fills the `signed_up` and `source` columns. If your form asks for consent, pick that question in the import window so people who didn't agree are skipped.
- Importing never re-subscribes anyone whose status is `unsubscribed`, `bounced` or anything else that blocks them.
- The import file stays on your computer. The page reads it and passes it to the local server only.

## The online unsubscribe page

Only this small page is on the internet. The email sender itself, the lists and the passwords stay on your computer.

- The page stores codes and times, never names or addresses. Cloudflare does see the IP address of people who open the page, like any web host.
- Someone who breaks into the Cloudflare account could block real unsubscribes or send visitors somewhere else, but finds no personal data there. Turn on two-factor login for that account.
- A link's code can't be guessed, and it's only in that person's email. That's why using it deletes them without a click from you. If they forward the email, whoever gets it could unsubscribe them.
- With `READ_KEY`, someone could read the codes but not tell whose they are. `UNSUBSCRIBE_SECRET` can make anyone's link, so it stays in `.env`.

## Reading the mailbox

With `IMAP_HOST` set, the tool looks for unsubscribe requests in the mailbox it sends from.

- The mailbox is opened **read-only**. Nothing is marked as read, moved or deleted.
- It opens only replies and unsubscribe messages from people on your lists. For other messages with "unsubscribe" in the subject it reads just the sender and subject. Nothing from the mailbox is saved on disk.
- A sender address can be faked, so an email alone never deletes anyone. It can only stop emails to them, which you can undo. Deleting after an email always takes a click.

## What "unsubscribe and delete" removes, and what it doesn't

**Removed:** their entry in the current shared list, their row in your own list and its `.bak` copy, and their address in the sending history.

**Kept on purpose:** a keyed fingerprint of their address in `state/do_not_email.json`, so they can't be added back by accident. The address can't be read from it, but someone who has the file can test whether a given address is in it. The file is only on this computer, so a teammate who sends from another computer has their own. Don't delete it. If it's damaged, the tool refuses to send.

**Not removed. Delete these yourself if someone asks for full erasure:**

- **Old versions in the shared repository's git history.** Removing them means rewriting the history and asking GitHub Support to clear its copies. Copies on teammates' computers keep them too.
- Emails to and from them in the mailbox you send from.
- Form responses, and exported files you imported from.
- Older versions kept by a backup or sync service such as OneDrive, if the project folder is in one.

## The shared list's repository

- The tool downloads only the subscriber file, never the contents of other files in that repository, and deletes the download straight away. The list itself is only kept in memory.
- The only changes it ever pushes are adding or removing people in that file: when you click the button here, or when they used the Unsubscribe button in an email. It checks this before pushing, and never force-pushes.
- Repository access is all or nothing: everyone who can read the subscriber list can read everything else in that repository. Keep the list in a repository of its own, without passwords or signing keys. Do this before running the tool anywhere other than your own computer.

## Reporting a vulnerability

Follow [SECURITY.md](https://github.com/reveltechnologies/automatedEmail_sender/blob/main/SECURITY.md): use GitHub Private Vulnerability Reporting, not a public issue.
