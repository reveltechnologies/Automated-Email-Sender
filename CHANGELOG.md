# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--- To add private notes or comments in this changelog that won't show in the rendered release, use markdown comments like this. -->

## [Unreleased]
<!-- New work goes here. Rename it to "## [x.y.z] - YYYY-MM-DD" only on main: every version heading becomes a GitHub release. -->

### Added
- **Today's run** on the new **Outbox** tab (where the page now opens): a timeline of today's sends, each a block as tall as the number of people, with a red line for now. The table shows each campaign's last send, number of people and status.

### Changed
- New look for the web page: a navy sidebar with the tabs **Outbox**, **Compose** and **Contacts** (was History, Compose & send, Recipients), flat white surfaces, and the fonts Bricolage Grotesque and Public Sans. The fonts are bundled (SIL Open Font License), so the page still loads nothing from the internet. The email preview has a red and blue airmail border. It no longer switches to dark mode.

## [1.1.0] - 2026-12-20

### Added
- `email-sender` command-line tool (`src/email_sender/`) for emailing testers and subscribers. Each person gets their own personalised copy, so recipients never see each other's addresses.
- Subscriber list from CSV (comma or semicolon) with `status` and `tags`. Unsubscribed addresses are blocked everywhere in the file, duplicates and invalid addresses are skipped, and `--tag` picks a group.
- Plain-text templates with an optional HTML version, using `$first_name`, `$name` and `$email` placeholders. Unknown placeholders stop the run before anything is sent.
- Preview by default, `--test-to` for a single test copy, and `--send` with a typed confirmation.
- Resumable delivery log (`state/sent_log.csv`) per campaign, plus `--limit` and `--delay` for working within provider sending limits.
- Automatic unsubscribe footer and `List-Unsubscribe` header.
- Encrypted SMTP only (STARTTLS or SSL), with settings read from `.env` or environment variables (`.env.example` provided).
- Example recipient list and welcome template, unit tests, and `pyproject.toml`.
- Wiki pages `docs/Usage.md` and `docs/Privacy-and-Security.md`.
- Web page (`email-sender ui`) that runs only on your own computer, with three tabs:
  - **Recipients:** edit the list in a table, with validation, duplicate highlighting, a backup copy on every save, and protection against overwriting changes made in Excel.
  - **Compose & send:** template editor with placeholder buttons, group picker, live preview as any recipient, a test send, and sending with live progress and Stop.
  - **History:** per-campaign totals.
- **Shared subscriber list:** set `SUBSCRIBERS_REPO` in `.env` to use a JSON list in a private git repository. It's loaded when the page opens and again before every send, and nothing is sent if it can't be loaded.
- **Online unsubscribe page** (`unsubscribe-page/worker.js`, runs on Cloudflare's free plan): people unsubscribe in two clicks without sending an email, and are then blocked and deleted from all lists automatically. Gmail's own Unsubscribe link works too. The page never gets a name or address. Set it up with `docs/Unsubscribe-Page.md`.
- **Unsubscribe button** in every designed (HTML) email. Without the online page it opens a ready-made unsubscribe email. Templates without an HTML version are sent as plain text only, with a written unsubscribe link, so they look like a personal email to Gmail.
- `IMAP_USERNAME` and `IMAP_PASSWORD`: check a mailbox with its own login, so you can send through a service such as Brevo and still find unsubscribe replies.
- **Choose who gets it** in *Compose & send*: everyone in the group is ticked, and you can untick people or pick just one or a few. People who already got the campaign are marked, and **Not sent yet** selects only the others.
- `$unsubscribe_url` in the HTML version of a template: puts the unsubscribe link where the design wants it, instead of the button at the end. The *Closed beta invitation* template uses it.
- **Add to team's list** on the Recipients tab: adds a person to the shared list on GitHub, or moves them there from your own list.
- **Unsubscribe requests by email:** set `IMAP_HOST` in `.env` to check the sending mailbox (read-only) when the page opens and before every send. People who clearly asked get no more emails straight away, and one click deletes their details. Unclear messages are shown for you to decide.
- **Unsubscribe…** on the Recipients tab: stops all emails to someone and deletes them from the shared list, your own list, its backup and the sending history. A do-not-email list without readable addresses keeps them from being added back.
- **Import…** on the Recipients tab: add sign-ups from a CSV, the `.zip` that Google Forms downloads, or pasted addresses. It finds the email, name, date and consent columns, and shows new, updated and skipped people before saving. It never adds anyone twice and never re-subscribes someone who unsubscribed. New people get `signed_up` and `source` columns as a consent record.
- `start.bat`: double-click launcher for the web page on Windows. It runs from the project folder without installing anything.
- The page is protected by a per-start access key, host and origin checks, and a strict Content-Security-Policy, and it never receives the SMTP password.

### Fixed
- Lists separated by `;` that contain quoted values are now read correctly.
- When Gmail hangs up during login (as it does for a wrong password), this is now reported as a login problem with a hint about app passwords, instead of "Connection unexpectedly closed".
- The docs sync workflow no longer wipes other branches (`rsync --delete` on the repository root), and it skips Dependabot branches.

### Changed
- Licensed under the MIT License (replaces the template's license guide).
- Release workflow from the updated template: it only runs on `main`, and deletes GitHub releases whose version was removed from this changelog. The template's example versions are gone.
- Workflows use `actions/checkout@v7`. The docs sync across branches is turned off in `config.yaml`, and the workflow now obeys that switch and only runs when documentation files change.
- `README.md` now describes the email sender instead of the repository template.
- `.gitignore` now excludes subscriber data (`data/*`), the delivery log and Python build artifacts.
- People without a first name are greeted by their address before the @ instead of "there". For the team's list, `$first_name` is now its `first_name` field exactly, so someone with only a last name no longer gets "Hi Rossi" and "Mary Ann" stays whole.

## [1.0.0] - 2026-10-24

### Added
- Universal CodeQL security workflow (`codeql.yml`) using `codeql-action@v4` with dynamic multi-language detection.
- Automated repository visibility check skipping CodeQL on private repositories to avoid Advanced Security license errors.
- Automated release workflow (`release-from-changelog.yml`) syncing GitHub releases and comparison links.
- Automated `SECURITY.md` management tracking the latest major release.
- Wiki synchronization workflow (`wiki-sync.yml`) mirroring `docs/` to GitHub Wiki.
- Multi-branch documentation, workflow, and metadata sync (`sync-documentation.yml`).
- Centralized configuration file (`config.yaml`).
- Default documentation landing page (`docs/Home.md`) and navigation (`docs/_Sidebar.md`).
- Issue templates for bug reports and feature requests (`.github/ISSUE_TEMPLATE/`).
- Pull request template (`.github/pull_request_template.md`).
- Dependabot configuration for GitHub Actions (`.github/dependabot.yml`).
- Contributor Covenant Code of Conduct (`CODE_OF_CONDUCT.md`).
- Universal contribution guide (`CONTRIBUTING.md`).
- Template license guide (`LICENSE`).
- Universal `.gitattributes` and expanded `.gitignore`.
- Template setup and quickstart guide (`README.md`).
