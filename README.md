# Instagram Reply Bot

A self-hosted bot plus web dashboard that answers comments and DMs on **your own**
Instagram professional (Business or Creator) account.

## What it does

- **Instant keyword replies.** When someone comments a keyword (e.g. "Comment GUIDE and
  I'll send it to you"), the bot replies publicly within seconds. Keywords are picked up
  automatically from your captions (AI detection with a regex fallback), or you set them
  per post.
- **Comment-to-DM.** The same keyword comment starts a DM conversation: an opening
  message with a button, a check that the person follows you, then the DM template whose
  tag matches the keyword (managed on the **DM Scratch Pad**). Typed answers like "yes",
  "done" or "I follow" are understood as well as button taps.
- **Smart Replies (optional, OpenAI).** Comments that don't match a keyword get a short
  AI reply in your voice. Friends on your friends list get a warmer, more personal style.
- **AI moderation.** Before any Smart Reply, comments are classified SAFE / SKIP / DELETE.
  Hateful or harassing comments can be deleted automatically. If OpenAI is down,
  everything is treated as SAFE: nothing is deleted.
- **Dashboard.** A live feed of replies, a content browser with per-post settings, keyword
  rules, logs, insights with a follower-growth chart, and settings. It can be installed
  as a phone app (PWA).
- **Housekeeping.** Daily Instagram token renewal, log retention, optional rclone backups,
  a public data-deletion page and Meta's data-deletion callback, plus read-only reviewer
  logins for Meta App Review.

The bot is **webhook-driven**: Meta POSTs every new comment and DM to your server, so
it needs a public HTTPS address (see [Requirements](#requirements)).

> **New here? Follow [`docs/SETUP.md`](docs/SETUP.md).** It's a step-by-step checklist
> from a blank server to a working bot: accounts and costs, server, domain and HTTPS,
> OpenAI key, Meta app, Google sign-in, webhooks, an end-to-end test, troubleshooting, and
> every `.env` setting explained. The sections below are a reference.

**Not included:** this is the Instagram bot only. There is no website, shop, lead
capture, email sending, push notifications or ManyChat integration. The bot doesn't
need a website. Its only public pages are the dashboard login and a data-deletion form.

## Requirements

- Python 3.10+
- An Instagram **professional** account (Business or Creator), with **Allow access to
  messages** turned on in the Instagram app (Settings → Messages and story replies →
  Message controls / Connected tools). Without it, DMs fail
- A Meta developer app (free, see below)
- A server reachable over **public HTTPS** with a valid certificate. Meta won't deliver
  webhooks to `http://` or self-signed addresses. For local testing, a tunnel such as
  `cloudflared tunnel --url http://localhost:5050` or `ngrok http 5050` works.
- An OpenAI API key, if you want Smart Replies, moderation and AI keyword detection
  (keyword replies work without it, using the regex fallback)

## 1. Create the Meta app

1. Go to <https://developers.facebook.com/apps>, **Create app**, and choose the use case
   for managing messaging and content on Instagram (the **Instagram API with Instagram
   Login**; you do **not** need a Facebook Page).
2. In the app, open **Instagram → API setup with Instagram login**.
   - Note the **Instagram app ID** and **Instagram app secret**. They go in `.env` as
     `IG_APP_ID` and `IG_APP_SECRET`.
   - Under **Business login settings**, add the OAuth redirect URL
     `https://<your-host>/auth/instagram/callback`.
   - Add your Instagram account under **App roles → Instagram testers** (or as an app
     admin), then accept the invite in Instagram (Settings → Website permissions →
     Apps and websites → Tester invites).
3. **Get a token.** Either:
   - **Easiest:** start the bot (section 3 below), open **Settings → Connect Instagram**,
     and approve. The bot exchanges the code for a long-lived token, saves it to `.env`
     and `config.json`, and fills in your account ID. Do this on a computer: on a phone
     the Instagram app opens and the sign-in fails.
   - **Or by hand:** in **API setup with Instagram login → Generate access tokens**, add
     your account and generate a token. It starts with `IGAA…` and is long-lived (60
     days). Put it in `IG_ACCESS_TOKEN`, and your account's ID in `IG_ACCOUNT_ID`.

   Either way, the bot renews the token automatically every day while it runs, so it
   never expires. If renewal fails twice in a row, or the token is within 7 days of
   expiring, an `ALERT` line appears in Logs.

Permissions used: `instagram_business_basic`, `instagram_business_manage_comments`,
`instagram_business_manage_messages`, `instagram_business_manage_insights`.

Meta's dashboard changes its menus from time to time; if a name above doesn't match,
look for the same thing under the Instagram product of your app.

## 2. Configure

```bash
git clone <this repo> ig-reply-bot && cd ig-reply-bot
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                # then edit .env
cp config.example.json config.json  # optional: created automatically on first start
```

### `.env`

`.env.example` lists every setting the code reads, with comments. You need at least:

| Key | What |
|---|---|
| `IG_APP_ID`, `IG_APP_SECRET` | From the Meta app (section 1) |
| `IG_ACCESS_TOKEN`, `IG_ACCOUNT_ID` | Filled in by Settings → Connect Instagram, or by hand |
| `WEBHOOK_VERIFY_TOKEN` | Any long random string you make up (also typed into Meta, section 4) |
| `AUTH_USERS` | Dashboard logins, `user:password,user2:password2`. With no login configured, the dashboard refuses to load |
| `FLASK_SECRET_KEY` | Random string: `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `OPENAI_API_KEY` | For Smart Replies, moderation and AI keyword detection |
| `BOT_PUBLIC_URL` | Your public HTTPS address, e.g. `https://bot.example.com` |

Optional settings: Google sign-in, reviewer logins, DM test accounts, the privacy URL and
contact email shown on the deletion pages, log retention days, time zone, and backups.

### `config.json`

Created from `config.example.json` on first start. You normally edit it through the
dashboard, not by hand:

| Block | Edited on | What |
|---|---|---|
| `instagram` | Settings | `${ENV_VAR}` placeholders, or literal values after Connect Instagram |
| `persona` | Smart Replies → Persona | Your name, Instagram username, niche, voice, audience, an optional partner/co-host, the languages friends write in. Fills the `{placeholders}` in the AI prompts |
| `keyword_replies` | Keyword Rules | Public reply variants for keyword comments (one is picked at random). "Generate Suggestions" drafts some for you |
| `reel_configs` | Content → a post | Per-post rules, on/off, and "handled by another tool" (if e.g. ManyChat handles that post's keyword) |
| `ai_replies` | Smart Replies | On/off, pacing, skip list, friends list, and custom prompts (a prompt left at the default isn't stored) |
| `features.dm_everyone` | Settings → DM automation | **Off by default**: only test accounts get automatic DMs. Turn it on when you're happy |
| `dm_texts` | DM Scratch Pad | The opening DM, the follow-check messages and the fallback message |
| `dm_delivery` | DM Scratch Pad | Which template a keyword sends when several match |

### Dashboard login

Two options, usable together:

- **Passwords:** `AUTH_USERS=name:password,name2:password2`.
- **Sign in with Google:** create an OAuth client (type *Web application*) in Google Cloud
  with the redirect URI `https://<your-host>/auth/google/callback`. Set
  `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, and list who may sign in in
  `GOOGLE_ALLOWED_EMAILS` (empty = nobody). Step 5b of [`docs/SETUP.md`](docs/SETUP.md)
  walks through the consent screen.

With neither configured, the dashboard refuses to load. Sessions last 30 days.

## 3. Run locally

```bash
python web_app.py                 # http://localhost:5050
python web_app.py --no-autostart  # dashboard only: no bot thread, no token renewal
```

Under gunicorn, `BOT_AUTOSTART=0` does the same as `--no-autostart`. Log in with a user
from `AUTH_USERS`, then:

1. **Settings → Connect Instagram** (if you didn't set a token by hand), then **Test Connection**.
2. **Smart Replies → Persona**: describe yourself so AI replies sound like you.
3. **Keyword Rules**: add a few public reply variants, e.g. "Sent! Check your DMs 💌".
4. **DM Scratch Pad**: add a template per freebie, tagged with its keyword (e.g. tag
   `GUIDE` for "Comment GUIDE"). Adjust the DM conversation texts at the top.
5. **Content**: posts whose caption says "comment X" are picked up automatically every
   30 minutes. Check that the keyword detected for each post is right.

## 4. Subscribe to webhooks

Meta must be able to reach `https://<your-host>/webhooks/instagram`.

1. In the Meta app: **Instagram → API setup with Instagram login → Configure webhooks**.
   - Callback URL: `https://<your-host>/webhooks/instagram`
   - Verify token: the value of `WEBHOOK_VERIFY_TOKEN`
   - Click **Verify and save**. The bot answers Meta's challenge.
2. Subscribe to the fields **`comments`** and **`messages`**.
3. Turn on webhook delivery for your account (the toggle next to it under **Generate
   access tokens**). Alternatively, while logged in to the dashboard, `POST
   /api/dm/subscribe-account` subscribes your account to `messages,comments` through the API.
4. Comment on one of your posts from another account and watch **Logs**.

Webhook signatures (`X-Hub-Signature-256`) are checked against `IG_APP_SECRET`
(and `META_APP_SECRET` if set). By default a bad signature is only logged
(`WEBHOOK_SIGNATURE_MODE=log`). Once the server log shows `signature check passed`,
set `WEBHOOK_SIGNATURE_MODE=enforce` so forged webhooks get a 403.

## DMs work at Standard Access for your own account

You do **not** need App Review or Advanced Access to DM people who comment on **your own**
business account. A Meta app that only serves the account of the business that owns it
works at Standard Access, and DMs reach any commenter, not just app testers.
You need App Review only if you plan to run this for other people's accounts;
[`docs/META_APP_REVIEW.md`](docs/META_APP_REVIEW.md) has notes for that case.

Automatic DMs start in a safe mode: only the accounts in `DM_TEST_GSIDS` /
`DM_TEST_USERNAMES` get them. Everyone else gets just the public reply until you turn on
**Settings → DM automation → Send DMs to everyone**. That switch is also your kill switch.

Instagram's rules apply: the opening DM is a "private reply" to the comment (one per
comment), and the rest of the conversation must happen within 24 hours of the person's
last message.

## 5. Deploy to production

Any Linux server with Python works. The essentials: run **gunicorn with exactly one
worker** behind nginx (or Caddy) with HTTPS, as a systemd service.

> **Keep `--workers 1`.** The bot thread, background jobs (token renewal, media sync, CTA
> detection, insights, backups, retention) and in-memory rate limits live inside the
> process. A second worker would run them all twice and send duplicate replies. Use
> `--threads` for concurrency instead.

Example layout: code in `/opt/igreplybot/app`, run as user `igreplybot`.

```bash
sudo useradd --system --create-home --home-dir /opt/igreplybot igreplybot
sudo -u igreplybot git clone <this repo> /opt/igreplybot/app
cd /opt/igreplybot/app
sudo -u igreplybot python3 -m venv venv
sudo -u igreplybot venv/bin/pip install -r requirements.txt
sudo -u igreplybot cp .env.example .env && sudo -u igreplybot chmod 600 .env   # then edit it
```

`/etc/systemd/system/igreplybot.service`:

```ini
[Unit]
Description=Instagram Reply Bot
After=network-online.target
Wants=network-online.target

[Service]
User=igreplybot
WorkingDirectory=/opt/igreplybot/app
ExecStart=/opt/igreplybot/app/venv/bin/gunicorn --workers 1 --threads 16 --bind 127.0.0.1:5050 wsgi:app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now igreplybot
journalctl -u igreplybot -f
```

nginx site (get a certificate with `sudo certbot --nginx -d bot.example.com`):

```nginx
server {
    server_name bot.example.com;

    location / {
        proxy_pass http://127.0.0.1:5050;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 120s;
        client_max_body_size 10m;
    }

    listen 80;   # certbot adds the 443/ssl lines and the redirect
}
```

The app trusts `X-Forwarded-Proto` and `X-Forwarded-Host` from the proxy, so OAuth
redirect URLs come out as `https://`. Keep gunicorn bound to `127.0.0.1` so the only way
in is through nginx.

**Updating:** `git pull && venv/bin/pip install -r requirements.txt && sudo systemctl restart igreplybot`.

**Backups (optional):** install [rclone](https://rclone.org), run `rclone config` to add a
remote (e.g. Google Drive named `gdrive`), save the config as `rclone.conf` next to
`web_app.py` (or point `RCLONE_CONFIG` at it), and set `BACKUP_REMOTE=gdrive:IgReplyBot`.
The bot then uploads a consistent snapshot of `replies.db`, plus `config.json` and `.env`,
every 24 hours, keeping 14 days of dated copies. **Settings → Backup Now** runs one
immediately. If the remote copy goes stale, an `ALERT` appears in Logs.

## OpenAI models and cost

Calls are split by task:

| Call | Model | Notes |
|---|---|---|
| CTA keyword detection | `gpt-5-nano` | Once per caption: captions are marked scanned and only rescanned when edited |
| Moderation | `gpt-4o-mini` | One batched call per post per 20-second batch |
| Smart Replies / friend replies | `gpt-4o-mini` | One batched call per post per batch |
| Reply-variant suggestions | `gpt-4o-mini` | Only when you click "Generate Suggestions" |

For a typical creator account this costs cents to a few dollars a month. Every call's
token usage is logged (**Logs → OpenAI Usage**), so you can see where it goes. Failed calls
(e.g. `insufficient_quota`) only show in the server output (`journalctl -u igreplybot`),
not in the dashboard: if Smart Replies go quiet, check there and your OpenAI billing.

`gpt-5-nano` is a reasoning model: it takes `max_completion_tokens` (not `max_tokens`), no
`temperature`, and `reasoning_effort="minimal"`. Keep those if you change the calls.

Without `OPENAI_API_KEY` (or with `FEATURE_AI_REPLIES=false`), keyword replies and DMs
still work. Keyword detection falls back to a regex (`comment "WORD"`, `type WORD`, …),
and Smart Replies and moderation are off.

## Privacy and data deletion

- The bot stores the comments it handled (`replied_comments`), activity logs (`bot_logs`)
  and raw webhook payloads (`webhook_debug.log`). Logs and payloads older than
  `RETENTION_DAYS` (default 183) are purged daily.
- `https://<your-host>/data-deletion` is a public form where people can ask for their data
  to be deleted. Requests are carried out automatically after 48 hours, or straight away
  with **Approve** under Settings → Data Deletion Requests. Requests from usernames with
  no stored data are dropped silently, with the same response.
- `POST /meta/data-deletion` is Meta's **Data deletion callback URL** (signed with your app
  secret). It returns a confirmation code and a status page at `/meta/deletion-status/<code>`.
- Set `PRIVACY_POLICY_URL` and `CONTACT_EMAIL` so those pages link to your policy.

## Project layout

| File | What |
|---|---|
| `web_app.py` | Flask app: dashboard routes, webhook endpoint, background jobs, OAuth, backups |
| `comment_handler.py` | Webhook comment handling: instant keyword replies + the Smart Reply batch |
| `dm_flow.py` | Comment-to-DM conversation (opening DM, follow check, template delivery, typed answers) |
| `reply_engine.py` | Config/state, rule matching, CTA detection |
| `ai_replier.py` | OpenAI prompts (templated by persona) and calls |
| `instagram_api.py` | Instagram Graph API wrapper (`graph.instagram.com`), rate-limit tracking |
| `tracker.py` | SQLite storage (`replies.db`) |
| `deletion_requests.py` | Data deletion queue and Meta callback handling |
| `wsgi.py` | gunicorn entry point |
| `templates/`, `static/` | Dashboard UI |

## License

MIT. See [LICENSE](LICENSE).
