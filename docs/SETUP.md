# Setup checklist

A step-by-step path from nothing to "someone comments a keyword, gets a public reply and a
DM". Every step ends with a **Check**. Don't move on until it passes.
[Troubleshooting](#troubleshooting) at the end covers the usual failures, and
[Appendix: every `.env` setting](#appendix-every-env-setting) lists all configuration.

Plan on 1–2 hours the first time, most of it waiting for DNS and clicking through Meta's
dashboard.

> **For AI assistants walking someone through this:** go one step at a time, and have
> the person run each **Check** and tell you the result before you continue. Never ask them
> to paste secrets (tokens, API keys, passwords, app secrets) into the chat. Tell them
> which line of `.env` to edit on their server instead. Meta's dashboard menus get renamed
> now and then: if a menu name here doesn't match, help them find the same thing under the
> app's **Instagram** product. Architecture notes for working on the code are in `CLAUDE.md`.

---

## Step 0 — What you need (accounts and costs)

| Thing | Why | Cost |
|---|---|---|
| Instagram **professional** account (Business or Creator) | The account the bot runs | Free |
| Facebook account | To sign in to Meta for Developers | Free |
| A **second** Instagram account (any kind) | To test comments and DMs: the bot ignores its own account | Free |
| A domain name (or a subdomain of one you own) | Meta only talks to a public HTTPS address | ~$10/year, or free if you have one |
| A small Linux server (VPS), Ubuntu 22.04/24.04 | Runs the bot 24/7 | ~$5/month; 1 GB RAM is enough |
| OpenAI account with API billing | Smart Replies, moderation, AI keyword detection. **Optional**: keyword replies and DMs work without it | Usually cents to a few dollars a month; prepaid credit (minimum around $5) |
| GitHub access to this repo | To download the code onto the server | Free |
| Google account + Google Cloud project | "Sign in with Google" for the dashboard (Step 5b). Optional: password logins also work | Free |
| Optional: Google Drive (or any [rclone](https://rclone.org) remote) | Daily backups | Free |

**Check:** you can log in to Instagram on both accounts, you know which domain you'll
use, and you have a payment method for the VPS (and for OpenAI, if you want AI replies).

---

## Step 1 — Prepare the Instagram account

1. Make sure the account is **professional**: Instagram app → Settings → *Account type and
   tools* → switch to a professional account (Creator or Business) if it isn't already.
2. **Allow apps to access messages:** Instagram app → Settings → *Messages and story
   replies* → *Message controls* (or *Connected tools*) → turn on **Allow access to
   messages**. Without this, the DM part fails even though comments work.

**Check:** the profile shows a category (e.g. "Creator") and the setting above is on.

---

## Step 2 — Get a server and point your domain at it

1. Create a VPS with any provider (Hetzner, DigitalOcean, Linode, Vultr, …). Choose Ubuntu
   24.04 and add your SSH key during creation. Note its **public IPv4 address**.
2. At your domain's DNS provider, add an **A record**: name `bot` (giving
   `bot.yourdomain.com`), value = the server's IPv4 address. If you use Cloudflare, set it
   to **DNS only** (grey cloud) for now, so certbot can get a certificate in Step 5.
3. Log in and install the basics:

   ```bash
   ssh root@<server-ip>
   apt update && apt upgrade -y
   apt install -y python3 python3-venv python3-pip git nginx certbot python3-certbot-nginx
   ufw allow OpenSSH && ufw allow 'Nginx Full' && ufw --force enable
   ```

   Only ports 22, 80 and 443 are open. The bot itself listens on `127.0.0.1:5050`, which
   isn't reachable from outside.

**Check:** `dig +short bot.yourdomain.com` (or `nslookup bot.yourdomain.com`) prints the
server's IP, and `python3 --version` on the server shows 3.10 or newer. DNS can take a few
minutes, occasionally a few hours.

---

## Step 3 — Install the app

1. Create a service user and get the code. This repo is private, so the server needs
   access. The simplest way is a GitHub **deploy key**:

   ```bash
   useradd --system --create-home --home-dir /opt/replybot --shell /bin/bash replybot
   sudo -u replybot ssh-keygen -t ed25519 -N "" -f /opt/replybot/.ssh/id_ed25519
   cat /opt/replybot/.ssh/id_ed25519.pub
   ```

   Add that public key on GitHub: repo → Settings → *Deploy keys* → Add (read-only is
   fine). Then:

   ```bash
   sudo -u replybot git clone git@github.com:<owner>/ig-reply-bot-starter.git /opt/replybot/app
   cd /opt/replybot/app
   sudo -u replybot python3 -m venv venv
   sudo -u replybot venv/bin/pip install -r requirements.txt
   sudo -u replybot cp .env.example .env
   sudo -u replybot chmod 600 .env
   ```

   (Instead of a deploy key, `git clone https://…` with a personal access token, or
   copying the folder up with `scp`, also work.)

**Check:** `ls /opt/replybot/app` shows `web_app.py`, and
`sudo -u replybot /opt/replybot/app/venv/bin/python -c "import flask, openai"` prints nothing
(no error).

---

## Step 4 — Fill in the first secrets

Edit `/opt/replybot/app/.env` (`sudo -u replybot nano /opt/replybot/app/.env`). For now,
set these. The rest come in later steps.

| Key | What to put |
|---|---|
| `FLASK_SECRET_KEY` | Output of `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `WEBHOOK_VERIFY_TOKEN` | Another random string from the same command. You'll type it into Meta in Step 8 |
| `AUTH_USERS` | Your dashboard login, `yourname:a-long-password`. More people: comma-separated |
| `BOT_PUBLIC_URL` | `https://bot.yourdomain.com` (no trailing slash) |
| `TIMEZONE` | Your time zone, e.g. `Europe/London`, `America/New_York` |

**OpenAI key** (skip if you don't want AI features):
1. Sign in at <https://platform.openai.com>, open **Settings → Billing**, and add credit.
   API usage is billed separately from a ChatGPT subscription.
2. Recommended: under **Limits**, set a monthly budget, e.g. $10.
3. **API keys → Create new secret key**. Copy it once (it isn't shown again) into
   `OPENAI_API_KEY`. Leave `FEATURE_AI_REPLIES=true`.

**Check:** `sudo -u replybot grep -c '=.' /opt/replybot/app/.env` counts at least 5–6 filled
lines. Don't print the file in a shared terminal or chat.

---

## Step 5 — Run it as a service behind HTTPS

1. Create `/etc/systemd/system/replybot.service`:

   ```ini
   [Unit]
   Description=Instagram Reply Bot
   After=network-online.target
   Wants=network-online.target

   [Service]
   User=replybot
   WorkingDirectory=/opt/replybot/app
   ExecStart=/opt/replybot/app/venv/bin/gunicorn --workers 1 --threads 16 --bind 127.0.0.1:5050 wsgi:app
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   ```

   **Keep `--workers 1`.** A second worker would run the bot twice and send duplicate replies.

2. Create `/etc/nginx/sites-available/replybot`:

   ```nginx
   server {
       listen 80;
       server_name bot.yourdomain.com;

       location / {
           proxy_pass http://127.0.0.1:5050;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-Proto $scheme;
           proxy_set_header X-Forwarded-Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_read_timeout 120s;
           client_max_body_size 10m;
       }
   }
   ```

3. Enable everything and get the certificate:

   ```bash
   ln -s /etc/nginx/sites-available/replybot /etc/nginx/sites-enabled/
   nginx -t && systemctl reload nginx
   certbot --nginx -d bot.yourdomain.com     # choose "redirect" when asked
   systemctl daemon-reload
   systemctl enable --now replybot
   ```

**Check:** `https://bot.yourdomain.com/login` shows the login page with a valid padlock,
and you can log in with your `AUTH_USERS` password. `journalctl -u replybot -n 30` shows
no tracebacks. Some Instagram errors are expected until Step 7.

---

## Step 5b — Dashboard sign-in with Google (recommended)

The dashboard is protected by a login. Passwords from `AUTH_USERS` work out of the box.
**Sign in with Google** is nicer for daily use: no shared password, and you control who
gets in by email address. You can use both at once, and keep a password login as a fallback.

1. Go to <https://console.cloud.google.com> and create a project (e.g. "Reply Bot").
2. **APIs & Services → OAuth consent screen** (called *Google Auth Platform → Branding /
   Audience* in newer consoles):
   - User type **External**, app name e.g. "Reply Bot", your email as support and
     developer contact.
   - Scopes: nothing extra. The bot only asks for `openid email profile`.
   - Audience / publishing status: either leave it in **Testing** and add every Google
     account that should sign in as a **test user**, or click **Publish app**. With only
     these basic scopes, Google doesn't require verification.
3. **APIs & Services → Credentials → Create credentials → OAuth client ID**:
   - Application type **Web application**
   - **Authorized redirect URI:** `https://bot.yourdomain.com/auth/google/callback`
     (exactly: https, no trailing slash)
   - Create, then copy the **Client ID** and **Client secret**.
4. In `.env`:
   - `GOOGLE_CLIENT_ID=<client id>`
   - `GOOGLE_CLIENT_SECRET=<client secret>`
   - `GOOGLE_ALLOWED_EMAILS=you@gmail.com,partner@gmail.com`. Only these accounts get
     in; anyone else sees "Access denied". While it's empty, nobody can sign in with Google.
5. `systemctl restart replybot`

**Check:** the login page shows **Sign in with Google**, an allowed account gets in, and
a Google account that isn't on the list is refused. Sessions last 30 days.

Who can see what: everyone who logs in sees the whole dashboard, except usernames listed
in `REVIEWER_USERS` (password logins only), which get a read-only view.

---

## Step 6 — Create the Meta app

1. Go to <https://developers.facebook.com/apps> and log in with Facebook. Register as a
   developer if asked.
2. **Create app**. When it asks for a use case, pick the one for **managing messaging and
   content on Instagram** (the *Instagram API with Instagram Login*). You do **not** need a
   Facebook Page or a Business portfolio for your own account.
3. In the app, open **Instagram → API setup with Instagram login**:
   - Copy the **Instagram app ID** into `IG_APP_ID` and the **Instagram app secret** into
     `IG_APP_SECRET` in `.env`. These are the *Instagram* ones on that page, not the
     Facebook app ID from the top bar.
   - Under **Set up Instagram business login → Business login settings**, add the redirect
     URL `https://bot.yourdomain.com/auth/instagram/callback`, and save.
4. **App roles → Roles → Instagram testers**: add your Instagram account, then accept the
   invite in Instagram (on the web: instagram.com → Settings → *Website permissions /
   Apps and websites* → *Tester invites*).
5. Leave the app in **Development** mode. For your own account that's enough, including
   DMs to anyone who comments (see the README). Don't submit anything for App Review.
6. Restart the bot so it reads the new values: `systemctl restart replybot`.

**Check:** the tester invite shows as accepted in the Meta dashboard, and `IG_APP_ID` /
`IG_APP_SECRET` are filled in `.env`.

---

## Step 7 — Connect the Instagram account

On a **computer** (not a phone: there the Instagram app opens and the sign-in breaks):

1. Open `https://bot.yourdomain.com/settings` → **Connect Instagram Account**.
2. Log in as the business account and approve all the permissions.
3. You land back on Settings with "Instagram connected! Account ID: …". The bot saved a
   long-lived token (`IGAA…`) and your account ID to `.env` and `config.json`, and renews
   the token daily from now on.

The manual alternative: in Meta's **API setup with Instagram login → Generate access
tokens**, add the account, generate a token, and put it in `IG_ACCESS_TOKEN`. Put the
account's ID shown there in `IG_ACCOUNT_ID`, then restart.

**Check:** Settings → **Test Connection** shows your username. The Dashboard shows your
follower count, and after a few minutes **Content** lists your posts (they're synced every
30 minutes; **Sync** fetches them now).

---

## Step 8 — Subscribe to webhooks

1. Meta app → **Instagram → API setup with Instagram login → Configure webhooks**:
   - **Callback URL:** `https://bot.yourdomain.com/webhooks/instagram`
   - **Verify token:** exactly the `WEBHOOK_VERIFY_TOKEN` from `.env`
   - **Verify and save**
2. In the list of webhook fields, **Subscribe** to `comments` and `messages`.
3. Under **Generate access tokens**, make sure webhook subscription is turned on for your
   account (a toggle next to it).

**Check:**
- Meta accepted the callback (no red error), and `journalctl -u replybot -n 50` shows
  `[WEBHOOK] Verified successfully`.
- From your second account, comment anything on one of your posts. Within seconds,
  dashboard **Logs** shows a `WEBHOOK` line "Comment from @…". If nothing arrives after a
  minute, see [Troubleshooting](#troubleshooting).
- The server log then shows `signature check passed`. Once it does, set
  `WEBHOOK_SIGNATURE_MODE=enforce` in `.env` and restart, so forged webhooks are rejected.

---

## Step 9 — Set up replies and DMs, then test end to end

In the dashboard:

1. **Smart Replies → Persona:** your name, Instagram username, what the account is about,
   your voice, your audience. This shapes every AI reply. Save.
2. **Keyword Rules:** add 3–5 public reply variants for keyword comments, e.g. "Sent! Check
   your DMs 💌". **Generate Suggestions** drafts some in your style.
3. **DM Scratch Pad:**
   - Add a template for each thing you give away (link, guide, discount code), with the
     keyword as its **tag** (e.g. `GUIDE`).
   - Adjust the **DM conversation texts** (the opening message, the follow question and the
     buttons) if you like.
4. **Content:** posts whose caption says something like *comment GUIDE* get the keyword
   detected automatically. Open a post to check the keyword, or to add your own rule.
5. In `.env`, set `DM_TEST_USERNAMES=<your second account's username>` and restart. Until
   you switch DMs on for everyone, only this account gets automatic DMs.

**Check (the real test):** from the second account, comment the keyword (e.g. `GUIDE`) on
that post.
- [ ] A public reply appears under the comment within seconds.
- [ ] The second account gets a DM with a button. Tap it.
- [ ] It asks whether you follow. Answer yes (follow first if needed).
- [ ] The template with the `GUIDE` tag arrives.
- [ ] Dashboard → Keywords shows the comment, and Logs shows `REPLIED` and `DM_FLOW` lines.

Then comment something without a keyword. If Smart Replies are on (Smart Replies page →
**Enable Smart Replies**), an AI reply appears after 30–120 seconds.

When everything works: **Settings → DM automation → Send DMs to everyone**. That switch is
also your off switch.

---

## Step 10 — Optional extras

**Backups to Google Drive (recommended).** The server has no browser, so authorize on your
own computer:
1. Install rclone on both machines (`curl https://rclone.org/install.sh | sudo bash` on the server).
2. On your **computer**: `rclone authorize "drive"`. It opens a browser. Sign in, then copy
   the token it prints.
3. On the **server**, as `replybot`: `rclone config` → new remote named `gdrive`, type
   `drive`. Answer "No" to auto config, then paste the token.
4. Save the config where the bot looks for it:
   `cp ~/.config/rclone/rclone.conf /opt/replybot/app/rclone.conf`. Set
   `BACKUP_REMOTE=gdrive:ReplyBotBackups` in `.env` and restart.

**Check:** Settings → **Backup Now** reports the uploaded files, and they appear in Drive.

**Privacy page and data deletion.** If you have a privacy policy, set `PRIVACY_POLICY_URL`
and `CONTACT_EMAIL`. In the Meta app (**App settings → Basic**) you can enter
`https://bot.yourdomain.com/data-deletion` as the data deletion instructions URL, or
`https://bot.yourdomain.com/meta/data-deletion` as the data deletion callback.

**Friends.** Smart Replies → **Friends List**: usernames that get warmer, personal replies.

---

## Day-to-day operation

- **Is it working?** The Dashboard's live feed and **Logs**. Server output:
  `journalctl -u replybot -f`.
- **Update the code:**
  `cd /opt/replybot/app && sudo -u replybot git pull && sudo -u replybot venv/bin/pip install -r requirements.txt && systemctl restart replybot`.
- **Token:** renewed daily. An `ALERT` in Logs means renewal failed. Run Connect
  Instagram again on a computer.
- **Costs:** Logs → **OpenAI Usage** shows tokens per call. Keep a monthly limit set in OpenAI.
- **Stop all automatic DMs at once:** Settings → DM automation → untick *Send DMs to
  everyone*. **Pause keyword replies:** the pause button on the Dashboard.

---

## Troubleshooting

| Symptom | Likely cause → fix |
|---|---|
| `certbot` fails | DNS doesn't point at the server yet (`dig +short`), port 80 is blocked (`ufw status`), or Cloudflare proxy is on (set DNS only) |
| Login page says "No login is configured" | `AUTH_USERS` is empty. Set it and restart |
| You get logged out at every restart | `FLASK_SECRET_KEY` is empty |
| Google: "redirect_uri_mismatch" | The authorized redirect URI in Google Cloud must be exactly `https://bot.yourdomain.com/auth/google/callback` |
| Google: "Access denied for …" | That email isn't in `GOOGLE_ALLOWED_EMAILS` (or the list is empty) |
| Google: "access blocked / app not verified" | The consent screen is in Testing and that account isn't a test user. Add it, or publish the app |
| Connect Instagram: "Set IG_APP_ID and IG_APP_SECRET…" | Fill them in `.env` and restart |
| Instagram says "Invalid redirect_uri" | The redirect URL in Meta must be exactly `https://bot.yourdomain.com/auth/instagram/callback` (https, no trailing slash) |
| Instagram sign-in errors on a phone | Do Connect Instagram on a computer |
| Meta: "The URL couldn't be validated" for the webhook | The bot isn't reachable over HTTPS, or the verify token differs from `WEBHOOK_VERIFY_TOKEN` (watch for spaces). Check `curl -I https://bot.yourdomain.com/login` from your computer |
| Webhook verified, but comments never show in Logs | Fields `comments` / `messages` not subscribed, webhooks not turned on for the account, or the account isn't an accepted tester on the app. Comments from the bot's own account are ignored, so test from another account |
| `signature check FAILED` in the server log | `IG_APP_SECRET` isn't the Instagram app secret from the same app. Keep `WEBHOOK_SIGNATURE_MODE=log` until it passes |
| Public reply works but no DM | DMs go only to `DM_TEST_USERNAMES` / `DM_TEST_GSIDS` until *Send DMs to everyone* is on. Also check that **Allow access to messages** is on (Step 1). Logs shows `ERROR … Opening DM … FAILED` with Instagram's reason |
| DM arrives but the template never does | No template has a tag matching the keyword, so the fallback text is sent. Add the keyword as a tag in the DM Scratch Pad |
| No keyword detected for a post | The caption has no clear "comment WORD". Add a per-post rule on the post's page in Content, or wait for the 30-minute sync after editing the caption |
| Smart Replies never appear | Smart Replies not enabled on its page, `FEATURE_AI_REPLIES` isn't `true`, or OpenAI is failing: `journalctl -u replybot \| grep AI_ERROR` (often `insufficient_quota` = add credit) |
| Duplicate replies | More than one gunicorn worker, or two copies of the bot running. Use `--workers 1` and one service |
| Token errors after ~60 days | Daily renewal stopped (check Logs for `ALERT`). Run Connect Instagram again |

---

## Appendix: every `.env` setting

**R** = required, **O** = optional. `.env.example` has the same list with comments.

| Key | | Where it comes from / what it does |
|---|---|---|
| `IG_APP_ID` | R | Meta app → Instagram → API setup with Instagram login → Instagram app ID |
| `IG_APP_SECRET` | R | Same page → Instagram app secret. Also checks webhook signatures |
| `IG_ACCESS_TOKEN` | R | Filled in by Settings → Connect Instagram (or generated by hand). Starts with `IGAA`, renewed daily |
| `IG_ACCOUNT_ID` | R | Filled in by Connect Instagram, or shown next to the account in Meta's token generator |
| `META_APP_SECRET` | O | A second secret also accepted for signatures (the Facebook app secret, if Meta signs with it) |
| `WEBHOOK_VERIFY_TOKEN` | R | A random string you invent. The same value goes into Meta's webhook setup |
| `WEBHOOK_SIGNATURE_MODE` | O | `log` (default: warn about bad signatures) or `enforce` (reject them). Switch to `enforce` after the first `signature check passed` |
| `BOT_PUBLIC_URL` | R | `https://bot.yourdomain.com`. Used in links the bot gives to Meta |
| `FLASK_SECRET_KEY` | R | A random string that keeps dashboard sessions valid across restarts |
| `AUTH_USERS` | R* | `user:password,…` dashboard logins. *Required unless Google sign-in is set up; with neither, the dashboard refuses to load |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | O | Google Cloud OAuth client (Web application) |
| `GOOGLE_ALLOWED_EMAILS` | O | Comma-separated Google accounts allowed in. Empty = nobody can sign in with Google |
| `REVIEWER_USERS` | O | Usernames from `AUTH_USERS` that get a read-only view (for Meta App Review) |
| `REVIEWER_REPLIES_SINCE` | O | `YYYY-MM-DDTHH:MM` (UTC): reviewers only see keyword replies from then on |
| `OPENAI_API_KEY` | O | platform.openai.com → API keys. Needed for Smart Replies, moderation, AI keyword detection |
| `FEATURE_AI_REPLIES` | O | `true` lets Smart Replies run (they must also be enabled on the Smart Replies page) |
| `DM_TEST_USERNAMES` | O | Usernames (no @) that get automatic DMs while *Send DMs to everyone* is off |
| `DM_TEST_GSIDS` | O | Same, by Instagram-scoped user ID (shown as `DM from <id>` in Logs once that account messages you). Usernames are easier |
| `PRIVACY_POLICY_URL`, `CONTACT_EMAIL` | O | Shown on the public data deletion pages |
| `RETENTION_DAYS` | O | Days to keep logs and raw webhook payloads (default 183) |
| `TIMEZONE` | O | IANA time zone for dashboard times (default `America/Los_Angeles`) |
| `BACKUP_REMOTE` | O | rclone remote and folder, e.g. `gdrive:ReplyBotBackups`. Empty = backups off |
| `RCLONE_PATH`, `RCLONE_CONFIG` | O | Where rclone and its config are, if not on `PATH` / not `rclone.conf` next to `web_app.py` |
| `BOT_AUTOSTART` | O | `0` = dashboard only (local testing): no bot thread, no token renewal |

`config.json` (created on first start, edited from the dashboard) is described in the
README under *Configure*. Saving the Connection section in Settings writes the values into
both `config.json` and `.env`.
