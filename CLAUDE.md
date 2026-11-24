# Instagram Reply Bot

Self-hosted Flask app that answers comments and DMs on one Instagram professional
account. This file is the architecture map for working on the code.

**Helping someone set it up?** Follow `docs/SETUP.md` step by step: run each step's
**Check** with them before moving on, and use its Troubleshooting table. Never ask them to
paste secrets into the chat; have them edit `.env` on the server. README.md is the reference.

## The one thing to know: it's webhook-driven, not polling

Meta POSTs every new comment and DM to `/webhooks/instagram` (`web_app.webhook_receive`).
Nothing polls Instagram for comments. If you find a comment or old note describing a
"poll cycle", it's stale: check whether code is reachable from the webhook route or a
background thread before trusting it.

## Flow

**Comments** (`comment_handler.handle_comment_webhook`, synchronous inside the webhook POST):
1. Guards: empty text, nested replies, own account, `ai_skip_users`, already replied.
2. `ReplyEngine.get_rules_for_media()`: per-post rules from `reel_configs`, or a synthetic
   rule from the post's detected CTA keyword + global `keyword_replies`.
3. Match → one keyword reply per user per post, throttle check, post a random variant,
   record it, start the DM flow (`dm_flow.initiate_dm_flow`).
4. Post marked "handled by another tool" (`reel_configs[id].managed_externally`): keyword
   comments are recorded as `managed_keyword` and get no reply at all.
5. No match → `enqueue_comment()` for the Smart Reply batch.

**Smart Reply batch** (`comment_handler.process_ai_batch`, every 20s on the bot thread
started by `web_app._start_bot_thread`): per post, one moderation call (SAFE / SKIP /
DELETE; defaults to SAFE on any failure), then friends and regulars get batched replies.
Each reply is recorded in the DB *before* posting (no duplicates after a restart), then
posted after a random delay. Tags: `ai_generated`, `ai_friend`, `ai_skip`, `mod_skip`, `moderated`.

**DMs** (`dm_flow.py`): opening DM is a private reply to the comment with a quick-reply
button → follow question → `is_user_follow_business` check → the DM Scratch Pad template
whose tags match the keyword (`tracker.match_templates_by_keyword`, picked via
`config.dm_delivery` when several match) → else `dm_texts.fallback_text`. Conversation state
is in the SQLite table `dm_flow_state` (48h). `typed_answer()` maps short typed replies
("yes", "done", "I follow") to button payloads, only mid-conversation. Only test accounts
(`DM_TEST_GSIDS`, `DM_TEST_USERNAMES`) get DMs unless `config.features.dm_everyone` is on.

## Background threads (`web_app.start_background`, called by `wsgi.py` or `__main__`)

- `_media_sync_daemon` (30 min): caches posts, then `tracker.run_cta_detection()` scans
  captions with `media_cache.cta_scanned = 0` only (AI first, regex fallback). Don't turn
  the media upsert in `cache_media()` back into `INSERT OR REPLACE`: it would reset
  `cta_scanned` and rescan every caption through OpenAI every cycle.
- `_insights_daemon` (6h), incl. `_sync_follow_days()` for the follower chart.
- `_retention_daemon` (daily): purges `bot_logs` and `webhook_debug.log` past `RETENTION_DAYS`.
- `_backup_daemon` / `_backup_watch_daemon`: rclone backups, only when `BACKUP_REMOTE` is set.
- `deletions.start_sweep_thread()` (15 min): executes data deletion requests after 48h.
- Only with autostart: the bot thread and `_token_refresh_daemon` (daily Instagram token
  renewal, saved to config.json, .env and the running engine).

Problems worth a human's attention go through `web_app._alert()` (log level `ALERT` + stdout).

**gunicorn must run with `--workers 1`**: the threads above and in-memory rate limits live
in the process; a second worker duplicates replies.

## Files

- `web_app.py`: all Flask routes (dashboard, content, rules, smart replies, scratch pad,
  logs, insights, settings, OAuth, webhook, data deletion), daemons, backups, auth
- `comment_handler.py`, `dm_flow.py`: see Flow
- `reply_engine.py`: `ReplyEngine` (config + state), `match_comment_against_rules`,
  `keyword_as_word` (whole-word matching), CTA detection
- `ai_replier.py`: OpenAI calls. Prompts are templates (`{creator_name}`, `{niche}`, …)
  filled from `config.persona` by `fill_prompt()`; custom prompts from the Smart Replies
  page may use the same placeholders
- `instagram_api.py`: `graph.instagram.com` wrapper, BUC rate-limit tracking
  (`x-business-use-case-usage`), auto-throttle at 80%
- `tracker.py`: SQLite (`replies.db`): replied_comments, media_cache, detected_ctas,
  dm_templates, bot_logs, cache_meta, insights tables
- `deletion_requests.py`: public `/data-deletion` queue + Meta's signed deletion callback

## Config

- `.env` (secrets, see `.env.example`) and `config.json` (everything editable in the
  dashboard, see `config.example.json`). Both are gitignored.
- `config.instagram` values may be `${ENV_VAR}` placeholders, resolved by `instagram_api._resolve`.
- Saving credentials in Settings writes them to `.env` too (`propagate_credentials`).

## OpenAI

`gpt-5-nano` for CTA detection (a reasoning model: `max_completion_tokens`, no
`temperature`, `reasoning_effort="minimal"`); `gpt-4o-mini` for moderation, Smart Replies
and variant generation. Every successful call logs `OPENAI_USAGE` to `bot_logs`; failures
only `print()` `[AI_ERROR]` to stdout.

## Auth

Password logins (`AUTH_USERS`) and optional Google OAuth (`GOOGLE_CLIENT_ID`/`_SECRET`).
Only emails in `GOOGLE_ALLOWED_EMAILS` get in; an empty list admits nobody. With neither
login configured, every page answers 503. Usernames in `REVIEWER_USERS` are read-only
and limited to `web_app.REVIEWER_PATHS`; a new page is invisible to them unless added there.
Public paths: login, icons, `/static/`, `/webhooks/`, `/meta/`, `/data-deletion`,
`/auth/instagram/callback` (which checks the session and a one-time `state` itself).

## Testing locally

`BOT_AUTOSTART=0` (or `python web_app.py --no-autostart`) starts the dashboard without the
bot thread or token renewal. For end-to-end checks, stub `requests` and `openai.OpenAI`
and POST signed payloads to `/webhooks/instagram` with Flask's test client.
