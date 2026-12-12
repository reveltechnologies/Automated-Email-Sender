# Unsubscribe Page

A small online page that makes the **Unsubscribe** button in your emails work in two clicks: the button opens the page, the person confirms, and they're done. They don't have to send an email.

Without it, the button opens a ready-made email instead, which the person has to send.

## How it works

1. Every email has its own link with a code in it. The code is made from the person's address and a secret in your `.env`. The page can't turn it back into an address.
2. When someone confirms, the page saves their code and the time. It has no names, no addresses, no passwords and no access to GitHub.
3. The email sender asks the page for the codes when you open it, every 15 minutes while it's open, and **right before every send**. If the page can't be reached, nothing is sent.
4. Those people are put on the do-not-email list and **deleted automatically** from the team's shared list, your own list and the sending history.

Opening the link doesn't unsubscribe anyone by itself, because some email programs open every link to check it for viruses. Gmail and others may also show their own *Unsubscribe* link next to your name. It works with the same page.

The page runs on [Cloudflare Workers](https://developers.cloudflare.com/workers/). The free plan is enough, and you don't need a website or a domain.

## Set it up (once, about 10 minutes)

Cloudflare changes its menus now and then, so a name may look slightly different.

**1. Account.** Sign up at [dash.cloudflare.com](https://dash.cloudflare.com/sign-up) with your team's email address, and confirm it. If it offers to add a website or domain, skip that.

**2. Create the Worker.** Go to **Workers & Pages** > **Create application** > **Start with Hello World!**. Name it `unsubscribe` and click **Deploy**. If it asks for a subdomain, choose a name people will recognise, such as your team's name. It becomes part of the link.

**3. Paste the code.** Open the Worker and click **Edit code** (`</>`). Delete everything in `worker.js`, paste all of [`unsubscribe-page/worker.js`](https://github.com/reveltechnologies/automatedEmail_sender/blob/main/unsubscribe-page/worker.js), and click **Deploy** (or **Save**).

**4. Create the database.** Go to **D1 SQL database** > **Create Database**, name it `unsubscribe`, and click **Create**. Leave it empty. The page creates its own table.

**5. Connect the database.** Go back to the Worker > **Bindings** > **Add binding** > **D1 database**. The variable name must be exactly `DB`. Choose the `unsubscribe` database and click **Add binding**.

**6. Add the key.** In a PowerShell window in the project folder, run this. It copies the key to your clipboard, and adds `UNSUBSCRIBE_SECRET` to `.env` the first time:

```powershell
$env:PYTHONPATH = "src"; python -m email_sender unsubscribe-key | Set-Clipboard
```

In the Worker, go to **Settings** > **Variables and Secrets** > **Add** and add these two, then click **Deploy**:

| Type | Variable name | Value |
| --- | --- | --- |
| Secret | `READ_KEY` | paste the key |
| Text | `SENDER_NAME` | the name shown on the page, for example your app's name |

**7. Tell the email sender.** Copy the Worker's address, which looks like `https://unsubscribe.your-name.workers.dev`, and add it to `.env`:

```ini
UNSUBSCRIBE_URL=https://unsubscribe.your-name.workers.dev
```

Restart the email sender. Under **Unsubscribe requests** on the Recipients tab there should be no error.

**8. Try it.** Add your own address to a list, send yourself a test, and click **Unsubscribe** in the email. Then click **Check now** on the Recipients tab. You should be gone from the list. To get emails again, add yourself back and confirm that you signed up again.

## Good to know

- **Keep `UNSUBSCRIBE_SECRET` private and don't change it.** With a new secret, the buttons in emails you already sent stop working. Keep a copy in your password manager. Never put it in Cloudflare, only the `READ_KEY`.
- **Several computers:** use the same `UNSUBSCRIBE_URL` and `UNSUBSCRIBE_SECRET` on each, so all of them see every unsubscribe.
- **Signing up again:** someone whose `subscription_date` in the shared list is later than the day they unsubscribed is not deleted.
- **Unsaved changes:** while your own list has unsaved changes, or while a send is running, people are only blocked. They are deleted at the next check.
- **Test emails** contain the link of the address you send the test to, never a subscriber's.
- The command line checks the page too, with `--send`. It only blocks people. The web page does the deleting.

## If something goes wrong

| Message | What to do |
| --- | --- |
| *READ_KEY doesn't belong to the UNSUBSCRIBE_SECRET* | Do step 6 again and replace `READ_KEY` in Cloudflare. |
| *its DB or READ_KEY setting in Cloudflare is missing or wrong*, or the page says *Not set up yet* | Check steps 5 and 6. The names must be exactly `DB` and `READ_KEY`. |
| *there is no unsubscribe page at UNSUBSCRIBE_URL* | Check the address in `.env`, and that you pasted the code in step 3. |
| *can't be reached* | Check your internet connection and the address in `.env`. |
