# Usage

## 1. Settings (`.env`)

Copy `.env.example` to `.env` and fill it in. Any of these can also be set as real environment variables, which take priority over the file.

| Setting | Required | Notes |
| --- | --- | --- |
| `SENDER_EMAIL` | yes | The From address. |
| `SENDER_NAME` | no | Shown as the sender name, for example `Example App Team`. |
| `REPLY_TO` | no | Where replies go. |
| `UNSUBSCRIBE_EMAIL` | no | Where unsubscribe requests go (defaults to `SENDER_EMAIL`). |
| `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD` | to send | Not needed for previews. |
| `SMTP_PORT` | no | Defaults to 587 (`starttls`) or 465 (`ssl`). |
| `SMTP_SECURITY` | no | `starttls` (default) or `ssl`. Unencrypted connections are refused. |
| `IMAP_HOST` | no | Mail server to check for unsubscribe requests, for example `imap.gmail.com`. Leave it out to turn the check off. |
| `IMAP_USERNAME`, `IMAP_PASSWORD` | no | The mailbox's own login, if it's not the sending login. For example when you send through Brevo and replies are forwarded to a Gmail mailbox. |
| `UNSUBSCRIBE_URL`, `UNSUBSCRIBE_SECRET` | no | The online page behind the Unsubscribe button. See [Unsubscribe Page](Unsubscribe-Page). Without them, the button opens a ready-made email. |
| `SUBSCRIBERS_REPO` | no | Address of the private git repository with the team's shared list. Leave it out to use only your own list. |
| `SUBSCRIBERS_FILE`, `SUBSCRIBERS_BRANCH` | no | Where the list is in that repository. Defaults: `Automated-Email-Sender/email-newsletter-subscribers.json` and `main`. |

**Gmail / Google Workspace:** turn on 2-step verification, create an [App Password](https://myaccount.google.com/apppasswords), and use it as `SMTP_PASSWORD`. Gmail allows about 500 recipients a day (Workspace about 2,000). For bigger lists, use `--limit` to spread sending over several days, or switch to a transactional email provider.

## Using the web page

On Windows, double-click `start.bat` in the project folder (no install needed). Otherwise run `email-sender ui` from the project folder. Your browser opens the page. If it doesn't, copy the link printed in the terminal, which includes a one-time access key. Keep the terminal window open while you use the page.

| Tab | What you do there |
| --- | --- |
| **Contacts** | Add people (**+ Add person**, or **Import…** for many at once, see below), edit any cell, and use **Unsubscribe…** when someone opts out. Invalid or duplicate addresses are highlighted. Click **Save list**, or press Ctrl+S. A copy of the previous version is kept as `data/recipients.csv.bak`. |
| **Compose** | Choose a template or create one with **New template**. Insert personal details with the *First name / Full name / Email address* buttons, and click **Save template**. Pick a group, check the preview (you can choose who to preview it as), click **Send test to me**, then **Send to N people**. Under **Who gets it**, everyone in the group is ticked: untick people, or use **Select none** and tick just the ones you want. People who already got this campaign are marked *already got it*, and **Not sent yet** selects only the others. |
| **Outbox** | The page opens here. *Today's run* shows each send today as a block (its height is the number of people) and a red line for now. Below it, every campaign: when it last ran, how many people got it, and whether any addresses were refused. **New email** opens Compose. |

Good to know:

- **What's saved is what gets sent.** The send buttons stay disabled until the template and the list are saved.
- If the list changes between the preview and clicking Send, the send is refused, so you can check the new numbers first.
- If you edit the CSV in Excel while the page is open, the page won't overwrite those changes. It asks you to reload instead. If saving fails because the file is open in Excel, close the file in Excel and save again.
- **Stop** finishes the email in progress and then stops. To continue later, click **Not sent yet** and send again.
- Options: `email-sender ui --port 8765 --delay 1 --no-browser --recipients data/recipients.csv --templates templates`.

### The team's shared list

Set `SUBSCRIBERS_REPO` in `.env` to use a subscriber list kept in a private GitHub repository. You need git and access to that repository. The tool uses the GitHub sign-in already on your computer, so there is no extra password. To check it, run `git ls-remote <repository address>`.

```json
{
  "subscribers": [
    {
      "first_name": "Ana",
      "last_name": "Rossi",
      "email": "ana@example.com",
      "subscription_date": "2026-11-20"
    }
  ]
}
```

Only `email` is required.

- The list is loaded when you open the page and **again right before every send**. If it can't be loaded, nothing is sent.
- If it changed since your preview so that the number of people is different, the send stops and the page shows the new numbers.
- These people are the group **newsletter** in *Compose*. **Everyone** means the shared list and your own list together. Someone on both gets one email.
- **+ Add to team's list** adds someone to the file on GitHub, with today's date. **To team's list** next to a person in your own list moves them there. Their tags aren't kept.
- If someone unsubscribed earlier, the page asks before adding them again. Only do that if they signed up again themselves.
- To correct a name, edit the file on GitHub and click **Refresh**.
- The command line (`--send`) uses only the CSV you give it, not the shared list. It does respect the do-not-email list.

### When someone unsubscribes

With the [online page](Unsubscribe-Page) set up, the **Unsubscribe** button in your emails does all of this by itself, and the Contacts tab shows how many people used it.

For anyone who asks another way, click **Unsubscribe** next to the person, or **Unsubscribe…** and paste their address. The tool then:

1. adds them to the do-not-email list, so they get nothing more even if a later step fails
2. deletes them from the newest version of the shared list and pushes that change (one commit, without their name or address in the message)
3. deletes them from `data/recipients.csv` and its `.bak` copy
4. replaces their address in the sending history with a random label, so the totals stay right

If a step fails, for example because you're offline, the page tells you which one. Unsubscribe the same address again to finish.

If they sign up again themselves later, click **Allow again** next to them in the shared list.

### Unsubscribe requests by email

People can also reply to an email instead of using the button.

Set `IMAP_HOST` in `.env`, and the tool checks the mailbox you send from. It does this when you open the page, every 15 minutes while the page is open, and **right before every send**. If the mailbox can't be checked, nothing is sent. The command line checks it too, with `--send`.

| What they sent | What happens |
| --- | --- |
| **A clear request:** the subject is "unsubscribe" (the button does this when the online page isn't set up), or their reply starts with "unsubscribe" or similar | They get no more emails, straight away. Click **Delete** (or **Delete all**) to delete their details. |
| **Anything less certain**, such as "how do I unsubscribe?" or "please remove me", or the sender address looks faked | It's shown for you to read. They **still get emails** until you click **Unsubscribe**. |
| **A clear request from an address that isn't on any list** | It's shown so you can look for the address they signed up with. |

- **Not a request** removes a message from the list and lets the person get emails again. A newer request from them still counts.
- Only what the person wrote counts, not the quoted email below it.
- It looks back 180 days and includes archived mail and the spam folder.
- It recognises common wording in English and a few phrases in other languages, so it can miss a request. Keep reading your replies.
- Requests sent to a different `UNSUBSCRIBE_EMAIL` mailbox aren't found. The page warns you about this.

### Importing sign-ups (Google Forms, spreadsheets, pasted lists)

On the **Contacts** tab, click **Import…** and choose a file, or paste addresses.

- **Google Forms:** on the form's **Responses** tab, click **⋮** and then **Download responses (.csv)**. You can choose the downloaded `.zip` directly.
- **Google Sheets:** File > Download > Comma-separated values. **Excel:** File > Save As > CSV UTF-8. Excel `.xlsx` files can't be imported directly.
- **Pasting:** one address per line, or several separated by `,` or `;`. `Name <address>` also works.

The page guesses which column holds the email address, the name (or first and last name), the sign-up date and a consent question such as "I agree to receive emails". Check its choices and change them if needed. Then choose the tags the new people get (default `tester`) and where they signed up. The window shows what will happen before anything is saved:

| Shown as | What happens |
| --- | --- |
| **New people** | Added as *subscribed*, with your tags, `signed_up` (the form's timestamp, or today) and `source`. |
| **Get updated** | Already on the list. They get any of your tags they don't have yet, and a name if theirs was empty. Their status is never changed. |
| **Already on the list** | Nothing changes. This includes people who unsubscribed, were deleted or bounced: **importing never subscribes them again.** |
| **Skipped** | Invalid addresses, people who appear twice in the file, and, if you picked a consent column, people who left it empty or answered no. |

The import is saved straight to the list file, and the previous version is kept as `recipients.csv.bak`.

## 2. Recipient list (`data/recipients.csv`)

```csv
email,name,status,tags
ana.tester@example.com,Ana Rossi,subscribed,tester beta
dana@example.com,Dana Smith,unsubscribed,tester
```

- `email` is the only required column. Comma- or semicolon-separated files both work, so you can export straight from Excel or Google Sheets.
- `status`: blank or `subscribed` means the person can be emailed. Any other value (`unsubscribed`, `bounced`, `pending`...) blocks that address, **even if it appears in another row as subscribed**.
- `tags`: labels separated by spaces or `|`. Pick a group with `--tag tester` (repeat `--tag` to include several groups).
- Duplicates and invalid addresses are skipped and listed in the output.
- When someone asks to unsubscribe, use **Unsubscribe…** on the web page. Without the page, change their `status` to `unsubscribed` and keep the row, so they can't be re-added by accident.

## 3. Templates (`templates/`)

```text
Subject: Welcome to the beta, $first_name!

Hi $first_name,
...
```

- Placeholders: `$first_name`, `$name` (full name) and `$email`. `$first_name` is the person's first name. If there is none (no name at all, or only a last name), their address before the @ is used instead: ana.r@example.com becomes "Hi ana.r,". For your own list, which has one name column, the first word of the name counts as the first name.
- Write `$$` for a literal dollar sign.
- A typo such as `$frist_name` stops the run **before anything is sent**.
- Optionally add an HTML version and pass it with `--html templates/welcome-testers.html`. The plain-text file still provides the subject and the plain-text fallback.
- The unsubscribe footer and its **Unsubscribe** button are added for you at the end of the email. To choose the place and look yourself, put `<a href="$unsubscribe_url">Unsubscribe</a>` in the HTML version. Each person's own link is filled in there, and no extra button is added. Don't link to any other unsubscribe page, because the tool wouldn't know about it.
- If a template has no HTML version, the email is sent as **plain text only**. It ends with a written unsubscribe link instead of a button, and Gmail and other email programs still show their own Unsubscribe link next to the sender. Plain-text emails are less likely to land in Promotions or spam, and a mailing service such as Brevo can't add a tracking image to them.

## 4. Sending

| Option | What it does |
| --- | --- |
| *(no option)* | Preview only: shows the first email and the recipient list. |
| `--test-to ADDRESS` | Sends one copy, marked `[TEST]`, to `ADDRESS` only. It isn't logged. |
| `--send` | Sends for real, after you type `yes`. Add `--yes` to skip the prompt (for scripts). |
| `--tag TAG` | Only people with this tag. |
| `--limit N` | At most N people in this run. Run again for the next batch. |
| `--delay SECONDS` | Pause between emails (default 1). Helps avoid provider rate limits. |
| `--campaign NAME` | Name used for the "already sent" check. Defaults to the template file name. |

### Campaigns and resuming

Each successful delivery is written to `state/sent_log.csv` as soon as it happens. Re-running the same command skips everyone already emailed in that campaign. This means:

- If a run is interrupted (network drop, Ctrl+C, provider limit), run the same command again to continue.
- New people added to the CSV later get the email the next time you run it.
- To send the same template again as a new mailing, give it a new name, for example `--campaign welcome-testers-2027-01`.
- Addresses the server refused are logged as `failed` and retried on the next run.
