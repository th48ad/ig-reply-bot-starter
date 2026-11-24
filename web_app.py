"""Flask web UI for managing the Instagram Auto-Reply Bot."""

import sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import hashlib
import hmac
import json
import re
import os
import subprocess
import threading
import time as _time

import requests
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
load_dotenv()

# Display/reporting time zone (dashboard times, daily follower counts). TIMEZONE in .env.
_LOCAL_TZ = ZoneInfo(os.environ.get("TIMEZONE", "America/Los_Angeles"))


def _to_local(utc_str: str) -> str:
    """Convert a UTC ISO timestamp string to the configured local time for display."""
    if not utc_str:
        return utc_str
    try:
        dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return utc_str
from flask import Flask, render_template, request, redirect, url_for, jsonify, flash, session

from instagram_api import InstagramAPI, _resolve
from reply_engine import ReplyEngine
from tracker import ReplyTracker
import deletion_requests as deletions
import dm_flow

app = Flask(__name__)

# Trust proxy headers (nginx forwards X-Forwarded-Proto for HTTPS)
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(32).hex()
if not os.environ.get("FLASK_SECRET_KEY"):
    print("  WARNING: FLASK_SECRET_KEY is not set; sessions will reset on every restart.")
app.permanent_session_lifetime = __import__("datetime").timedelta(days=30)

CONFIG_PATH = "config.json"
DB_PATH = "replies.db"

# First run: start from the example config
if not os.path.exists(CONFIG_PATH) and os.path.exists("config.example.json"):
    import shutil
    shutil.copyfile("config.example.json", CONFIG_PATH)
    print("  Created config.json from config.example.json")

# --- Auth ---
AUTH_USERS = {}
for pair in os.environ.get("AUTH_USERS", "").split(","):
    if ":" in pair:
        user, pwd = pair.strip().split(":", 1)
        AUTH_USERS[user] = pwd

# Public paths that don't require login
PUBLIC_PATHS = {
    "/login", "/auth/google", "/auth/google/callback",
    "/auth/instagram/callback",
    "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png",
    "/apple-touch-icon-120x120.png", "/apple-touch-icon-152x152.png",
    "/apple-touch-icon-180x180.png", "/favicon.ico",
    "/data-deletion",   # public data deletion request form
}


@app.after_request
def add_no_cache_headers(response):
    """Prevent browser caching — this is a private app, stale pages cause issues."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    # Nothing on the dashboard belongs in search engines
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Pragma"] = "no-cache"
    return response


@app.before_request
def before_request_handler():
    """Enforce auth on all routes."""
    # Webhooks + Meta callbacks (Meta sends requests without our auth)
    if request.path.startswith("/webhooks/") or request.path.startswith("/meta/"):
        return
    # Public paths (icons, login page, static files)
    if request.path in PUBLIC_PATHS or request.path.startswith("/static/"):
        return
    # No login configured at all: refuse rather than expose the dashboard
    if not AUTH_USERS and not GOOGLE_CLIENT_ID:
        return ("No login is configured. Set AUTH_USERS (or Google sign-in) in .env and restart.", 503)
    # Check session
    if not session.get("logged_in"):
        return redirect(url_for("login", next=request.path))
    # Reviewer accounts look but don't touch
    if is_reviewer():
        read_only_method = request.method in ("GET", "HEAD", "OPTIONS")
        allowed_page = request.path in REVIEWER_PATHS or request.path.startswith("/thumb/")
        if not (read_only_method and allowed_page):
            msg = ("This is a read-only review account; changes are disabled."
                   if allowed_page or not read_only_method
                   else "That page isn't part of the review account.")
            wants_json = (request.path.startswith("/api/") or request.is_json
                          or request.headers.get("X-Requested-With"))
            if wants_json:
                return jsonify({"ok": False, "status": "error", "error": msg, "message": msg}), 403
            if not read_only_method:
                flash(msg, "warning")   # a blocked change says why; a blocked page just goes home quietly
            return redirect(url_for("dashboard"))


# Password logins listed in REVIEWER_USERS (.env, comma-separated usernames) are
# read-only and need-to-know: only REVIEWER_PATHS load, nothing can be changed,
# and Settings shows just the Connect Instagram card. Made for Meta App Review.
REVIEWER_USERS = {u.strip() for u in os.environ.get("REVIEWER_USERS", "").split(",") if u.strip()}
# All a reviewer account can open (GET only): the pages that show the three
# permissions in use, plus the data calls those pages make. Everything else
# (prompts, logs, insights, API explorer, deletion requests, backups) is refused.
REVIEWER_PATHS = {
    "/", "/reels", "/rules", "/settings", "/logout",
    "/auth/instagram",            # opens Instagram's permission screen; the callback saves nothing for them
    "/test-connection",
    "/api/dashboard", "/api/replies", "/api/reels", "/api/keywords/list",
    "/api/scratch-pad/match-all",
}


def is_reviewer() -> bool:
    return bool(session.get("logged_in")) and not session.get("email") \
        and session.get("username") in REVIEWER_USERS


# Rows that aren't a keyword reply the bot posted. Reviewer accounts see none of
# these, in lists or in counts.
_NON_KEYWORD_TAGS = ("ai_generated", "ai_friend", "ai_skip", "pre-existing", "moderated",
                     "mod_skip", "reply_failed", "user_dedup", "managed_keyword")


def _reviewer_row_filter() -> str:
    """SQL for the reviewer's reply lists: keyword replies only, and, if
    REVIEWER_REPLIES_SINCE (.env, UTC, e.g. 2026-11-12T03:30:00) is set, only
    those sent from then on. Nothing is altered; older rows are just not listed."""
    # Rows on reels handled by another tool ("left for another tool") are listed for them,
    # whatever their date: the start time exists only to leave out bot replies
    # that used older wording.
    hidden = ", ".join(f"'{t}'" for t in _NON_KEYWORD_TAGS if t != "managed_keyword")
    sql = f"AND rc.matched_keyword NOT IN ({hidden}) "
    since = os.environ.get("REVIEWER_REPLIES_SINCE", "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?", since):
        sql += f"AND (rc.replied_at >= '{since}' OR rc.matched_keyword = 'managed_keyword') "
    return sql


def _stats_for_viewer(stats: dict) -> dict:
    """For a reviewer account: count keyword replies only."""
    if not is_reviewer():
        return stats
    by_kw = {k: v for k, v in stats.get("by_keyword", {}).items() if k not in _NON_KEYWORD_TAGS}
    return {**stats, "by_keyword": by_kw, "total_replies": sum(by_kw.values())}


def features() -> dict:
    """Switches kept in config.json under "features" (Settings → DM automation):
    dm_everyone (default off: automatic DMs go to test accounts only)."""
    try:
        f = load_config().get("features", {}) or {}
    except Exception:
        f = {}
    return {"dm_everyone": bool(f.get("dm_everyone", False))}


@app.context_processor
def _inject_read_only():
    return {"read_only": is_reviewer(), "features": features()}


GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_ALLOWED_EMAILS = set(
    e.strip().lower() for e in os.environ.get("GOOGLE_ALLOWED_EMAILS", "").split(",") if e.strip()
)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        remember = "remember" in request.form

        if AUTH_USERS.get(username) == password:
            session["logged_in"] = True
            session["username"] = username
            if remember:
                session.permanent = True
            next_url = request.args.get("next", "/")
            return redirect(next_url)
        else:
            return render_template("login.html", error="Invalid credentials",
                                   google_enabled=bool(GOOGLE_CLIENT_ID))

    return render_template("login.html", google_enabled=bool(GOOGLE_CLIENT_ID))


@app.route("/auth/google")
def google_login():
    """Redirect to Google OAuth."""
    import urllib.parse
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": request.host_url.rstrip("/") + "/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
    })
    return redirect(f"https://accounts.google.com/o/oauth2/auth?{params}")


@app.route("/auth/google/callback")
def google_callback():
    """Handle Google OAuth callback."""
    import requests as req

    code = request.args.get("code")
    error = request.args.get("error")

    if error:
        return render_template("login.html", error=f"Google login denied: {error}",
                               google_enabled=True)
    if not code:
        return render_template("login.html", error="No authorization code received",
                               google_enabled=True)

    # Exchange code for tokens
    token_resp = req.post("https://oauth2.googleapis.com/token", data={
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": request.host_url.rstrip("/") + "/auth/google/callback",
        "grant_type": "authorization_code",
    }, timeout=30)

    if token_resp.status_code != 200:
        return render_template("login.html", error="Failed to exchange token",
                               google_enabled=True)

    # Get user info
    access_token = token_resp.json().get("access_token")
    user_resp = req.get("https://www.googleapis.com/oauth2/v2/userinfo",
                        headers={"Authorization": f"Bearer {access_token}"}, timeout=30)

    if user_resp.status_code != 200:
        return render_template("login.html", error="Failed to get user info",
                               google_enabled=True)

    user_info = user_resp.json()
    email = user_info.get("email", "").lower()
    name = user_info.get("name", email)

    # Only listed emails get in; an empty list lets nobody in (never "any Google account")
    if email not in GOOGLE_ALLOWED_EMAILS:
        return render_template("login.html",
                               error=f"Access denied for {email}. Contact the admin.",
                               google_enabled=True)

    session["logged_in"] = True
    session["username"] = name
    session["email"] = email
    session.permanent = True  # 30-day session
    return redirect("/")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# Bot thread state
bot_thread = None
bot_running = False
bot_engine = None


def _start_bot_thread(dry_run=False):
    """Start the AI batch processor thread. Keyword replies are handled instantly by webhooks.
    This thread processes queued non-keyword comments every 20 seconds."""
    global bot_thread, bot_running, bot_engine
    if bot_running:
        return

    def run_bot():
        global bot_running, bot_engine
        import time
        from comment_handler import process_ai_batch
        try:
            bot_engine = ReplyEngine(CONFIG_PATH, DB_PATH)
            while bot_running:
                try:
                    process_ai_batch(bot_engine, dry_run=dry_run)
                except Exception as e:
                    print(f"  AI batch error (will retry): {e}")
                time.sleep(20)  # 20-second batch interval
        except Exception as e:
            print(f"Bot fatal error: {e}")
        finally:
            bot_running = False
            bot_engine = None

    bot_running = True
    bot_thread = threading.Thread(target=run_bot, daemon=True)
    bot_thread.start()
    mode = "dry-run" if dry_run else "live"
    print(f"  Bot started (webhook + AI batch) in {mode} mode")


def load_config(resolve=False):
    with open(CONFIG_PATH, encoding="utf-8") as f:
        config = json.load(f)
    if resolve:
        ig = config["instagram"]
        for key in ig:
            if isinstance(ig[key], str):
                ig[key] = _resolve(ig[key])
    return config


def save_config(config):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


# Map config["instagram"][<key>] → environment variable name in .env
CRED_KEY_MAP = {
    "access_token": "IG_ACCESS_TOKEN",
    "instagram_business_account_id": "IG_ACCOUNT_ID",
    "app_id": "IG_APP_ID",
    "app_secret": "IG_APP_SECRET",
}

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(CONFIG_PATH)) or ".", ".env")


def propagate_credentials(ig_config: dict) -> list:
    """Sync Instagram credentials from config dict to .env file and live os.environ.

    For each key in CRED_KEY_MAP, if the resolved value is a non-empty literal
    (not a ${ENV_VAR} placeholder), write it to .env and os.environ.

    Returns list of env-var keys that were updated.
    """
    updates = {}
    for cfg_key, env_key in CRED_KEY_MAP.items():
        raw = ig_config.get(cfg_key, "")
        if not isinstance(raw, str) or not raw.strip():
            continue
        # Skip placeholders — they reference env vars rather than carrying values
        if raw.startswith("${") and raw.endswith("}"):
            continue
        updates[env_key] = raw.strip()

    if not updates:
        return []

    # Read existing .env (preserving non-IG_ keys, comments, blank lines)
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding="utf-8") as f:
            lines = f.readlines()
    else:
        lines = []

    seen = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0]
            if key in updates:
                new_lines.append(f"{key}={updates[key]}\n")
                seen.add(key)
                continue
        new_lines.append(line)

    # Append any keys that weren't already present
    for key, val in updates.items():
        if key not in seen:
            if new_lines and not new_lines[-1].endswith("\n"):
                new_lines.append("\n")
            new_lines.append(f"{key}={val}\n")

    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.writelines(new_lines)

    # Update live process environment so any os.environ.get() in this process
    # (and child threads) picks up the new value before the next bot cycle.
    for key, val in updates.items():
        os.environ[key] = val

    return list(updates.keys())


# --- iOS icon routes (must be at root for Add to Home Screen) ---

@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
@app.route("/apple-touch-icon-120x120.png")
@app.route("/apple-touch-icon-152x152.png")
@app.route("/apple-touch-icon-180x180.png")
def apple_touch_icon():
    return app.send_static_file("apple-touch-icon.png")


# --- Thumbnail Proxy (CDN URLs expire, so we cache locally) ---

THUMB_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "thumbs")
os.makedirs(THUMB_CACHE_DIR, exist_ok=True)


@app.route("/thumb/<media_id>")
def thumb_proxy(media_id):
    """Serve cached thumbnail, fetching from Instagram API if needed."""
    import requests as req
    from flask import send_file

    # Check disk cache first
    cached_path = os.path.join(THUMB_CACHE_DIR, f"{media_id}.jpg")
    if os.path.exists(cached_path):
        # Refresh if older than 7 days
        age = _time.time() - os.path.getmtime(cached_path)
        if age < 7 * 86400:
            return send_file(cached_path, mimetype="image/jpeg")

    # Try cached URL from media_cache first (avoids API call + works for fresh posts)
    try:
        tracker = ReplyTracker(DB_PATH)
        row = tracker.conn.execute(
            "SELECT thumbnail_url, media_url FROM media_cache WHERE media_id = ?", (media_id,)
        ).fetchone()
        tracker.close()
        cached_url = (row[0] or row[1]) if row else ""
        if cached_url:
            resp = req.get(cached_url, timeout=10)
            if resp.status_code == 200 and len(resp.content) > 100:
                with open(cached_path, "wb") as f:
                    f.write(resp.content)
                return send_file(cached_path, mimetype="image/jpeg")
    except Exception:
        pass

    # Fallback: fetch fresh URL from API (for stale CDN URLs)
    try:
        api = InstagramAPI(CONFIG_PATH)
        m = api._get(media_id, params={"fields": "thumbnail_url,media_url"})
        url = m.get("thumbnail_url") or m.get("media_url", "")
        if url:
            resp = req.get(url, timeout=15)
            if resp.status_code == 200:
                with open(cached_path, "wb") as f:
                    f.write(resp.content)
                return send_file(cached_path, mimetype="image/jpeg")
    except Exception:
        pass

    # Fallback: transparent 1px gif
    return send_file(
        __import__("io").BytesIO(b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00!\xf9\x04\x00\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"),
        mimetype="image/gif",
    )


# --- Dashboard ---


@app.route("/")
def dashboard():
    config = load_config(resolve=True)
    tracker = ReplyTracker(DB_PATH)
    stats = _stats_for_viewer(tracker.get_stats())

    def _fetch_replies(query, params=()):
        cursor = tracker.conn.execute(query, params)
        results = []
        for r in cursor.fetchall():
            permalink = r[7]
            if permalink:
                shortcode = permalink.rstrip("/").split("/")[-1]
                if "/reel/" in permalink:
                    permalink = f"https://www.instagram.com/reel/{shortcode}/"
                else:
                    permalink = f"https://www.instagram.com/p/{shortcode}/"
            results.append({
                "comment_id": r[0], "username": r[1], "comment": r[2],
                "reply": r[3], "keyword": r[4], "time": _to_local(r[5]),
                "media_id": r[6], "permalink": permalink, "dm_done": r[9],
            })
        return results

    base_query = (
        "SELECT rc.comment_id, rc.username, rc.comment_text, rc.reply_text, rc.matched_keyword, rc.replied_at, rc.media_id, "
        "COALESCE(mc.permalink, '') as permalink, "
        "COALESCE(mc.is_shared_to_feed, 1) as is_shared, "
        "COALESCE(rc.dm_done, 0) as dm_done "
        "FROM replied_comments rc "
        "LEFT JOIN media_cache mc ON rc.media_id = mc.media_id "
    )

    recent = _fetch_replies(
        base_query + "WHERE rc.matched_keyword NOT IN ('ai_generated', 'ai_friend', 'ai_skip', 'pre-existing', 'moderated', 'mod_skip') "
        "ORDER BY rc.replied_at DESC LIMIT 50"
    )
    recent_ai = _fetch_replies(
        base_query + "WHERE rc.matched_keyword IN ('ai_generated', 'ai_friend') "
        "ORDER BY rc.replied_at DESC LIMIT 50"
    )
    tracker.close()

    reel_configs = config.get("reel_configs", {})
    manual_enabled = sum(1 for c in reel_configs.values() if c.get("enabled"))
    keyword_variant_count = len(config.get("keyword_replies", []))

    dm_feature = True

    # Get auto-detected count + keywords paused state
    tracker2 = ReplyTracker(DB_PATH)
    auto_count = len(tracker2.get_auto_enabled_media())
    keywords_paused = tracker2.is_keywords_paused()
    tracker2.close()
    enabled_reels = manual_enabled + auto_count

    try:
        api = InstagramAPI(CONFIG_PATH)
        api_usage = api.get_usage(refresh=False)
        followers_count = api.get_account_info().get("followers_count", 0)
        # Refresh in background so page loads instantly
        threading.Thread(target=lambda: api.get_usage(refresh=True), daemon=True).start()
    except Exception:
        api_usage = {"call_count": 0, "usage_pct": 0}
        followers_count = 0

    return render_template(
        "dashboard.html",
        stats=stats,
        recent=recent,
        recent_ai=recent_ai,
        bot_running=bot_running,
        config=config,
        enabled_reels=enabled_reels,
        auto_count=auto_count,
        keyword_variant_count=keyword_variant_count,
        dm_feature=dm_feature,
        api_usage=api_usage,
        followers_count=followers_count,
        keywords_paused=keywords_paused,
    )


# --- Reels ---


def _format_cached_media(m, reel_configs, detected_map=None):
    """Format a cached media row (dict) for the template/API."""
    mid = m["media_id"]
    cfg = reel_configs.get(mid, {})
    is_reel = m.get("media_product_type") == "REELS"
    shared = m.get("is_shared_to_feed")

    manually_enabled = cfg.get("enabled", False)
    auto_ctas = detected_map.get(mid, []) if detected_map else []
    auto_enabled = any(c.get("override") != "disabled" for c in auto_ctas) if auto_ctas else False

    # Per-reel "handled by another tool" switch (e.g. ManyChat): no keyword replies here
    managed_externally = bool(cfg.get("managed_externally"))

    if manually_enabled:
        source = "manual"
    elif auto_enabled:
        source = "auto"
    else:
        source = "none"

    return {
        "id": mid,
        "caption": (m.get("caption") or "(no caption)")[:80],
        "type": m.get("media_type", ""),
        "timestamp": m.get("timestamp", ""),
        "permalink": m.get("permalink", ""),
        "thumbnail": f"/thumb/{mid}",
        "enabled": manually_enabled or auto_enabled,
        "source": source,
        "detected_keyword": auto_ctas[0]["keyword"] if auto_ctas else None,
        "rule_count": len(cfg.get("rules", [])),
        "use_global": cfg.get("use_global_rules", True),
        "managed_externally": managed_externally,
        "is_trial": is_reel and not shared,
        "likes": m.get("like_count", 0),
        "comments": m.get("comments_count", 0),
    }


@app.route("/reels")
def reels():
    """Show reels from the account with per-reel config status."""
    config = load_config()
    reel_configs = config.get("reel_configs", {})
    error = None

    tracker = ReplyTracker(DB_PATH)
    cache_info = tracker.get_cache_info()

    try:
        api = InstagramAPI(CONFIG_PATH)
        if not tracker.is_cache_populated():
            # First time: full sync
            result = api.get_media(limit=0)
            tracker.cache_media(result["data"], full_sync=True)
        else:
            # Light sync: fetch latest 50, merge new ones into cache
            result = api.get_media(limit=50)
            tracker.cache_media(result["data"])
        cache_info = tracker.get_cache_info()
    except Exception as e:
        error = str(e)

    # Serve from cache — first 50 for initial page load
    detected_map = tracker.get_detected_cta_map()
    plateaued_ids = set(tracker.detect_plateaued_trials())
    cached = tracker.get_cached_media()
    api_reels = [_format_cached_media(m, reel_configs, detected_map) for m in cached[:50]]
    for r in api_reels:
        r["promote"] = r.get("is_trial", False) and r["id"] in plateaued_ids
    has_more = len(cached) > 50

    auto_count = len(tracker.get_auto_enabled_media())
    manual_count = sum(1 for c in reel_configs.values() if c.get("enabled"))
    enabled_count = manual_count + auto_count
    tracker.close()

    global_rule_count = len(config.get("global_rules", []))

    return render_template(
        "reels.html",
        reels=api_reels,
        error=error,
        enabled_count=enabled_count,
        global_rule_count=global_rule_count,
        next_cursor="50" if has_more else None,
        cache_info=cache_info,
        auto_count=auto_count,
    )


@app.route("/reels/<media_id>/toggle", methods=["POST"])
def toggle_reel(media_id):
    """Quick enable/disable a reel from the list."""
    config = load_config()
    reel_configs = config.setdefault("reel_configs", {})
    cfg = reel_configs.setdefault(media_id, {"enabled": True, "rules": [], "use_global_rules": True})
    cfg["enabled"] = not cfg["enabled"]
    save_config(config)
    status = "enabled" if cfg["enabled"] else "disabled"
    return jsonify({"status": status, "enabled": cfg["enabled"]})


# --- Reel Config (per-reel rules) ---


@app.route("/reels/<media_id>/config")
def reel_config(media_id):
    """Configure rules for a specific reel."""
    config = load_config()
    reel_configs = config.get("reel_configs", {})
    cfg = reel_configs.get(media_id, {"enabled": True, "rules": [], "use_global_rules": True})
    global_rules = config.get("global_rules", [])

    # Fetch reel info from API (single item lookup)
    reel_info = {"id": media_id, "caption": "", "thumbnail": "", "permalink": ""}
    try:
        api = InstagramAPI(CONFIG_PATH)
        m = api._get(media_id, params={"fields": "id,caption,media_type,timestamp,permalink,thumbnail_url,media_url"})
        reel_info = {
            "id": media_id,
            "caption": m.get("caption", "")[:120],
            "thumbnail": f"/thumb/{media_id}",
            "permalink": m.get("permalink", ""),
            "type": m.get("media_type", ""),
            "timestamp": m.get("timestamp", ""),
        }
    except Exception:
        pass

    dm_feature = True

    tracker = ReplyTracker(DB_PATH)
    detected_ctas = tracker.get_cta_for_media(media_id)

    managed_effective = bool(cfg.get("managed_externally"))

    # Get insights for this media
    media_insights = tracker.get_media_deep_dive(media_id)
    is_trial = False
    mc = tracker.conn.execute(
        "SELECT is_shared_to_feed FROM media_cache WHERE media_id = ?", (media_id,)
    ).fetchone()
    if mc:
        is_trial = mc[0] == 0

    tracker.close()

    return render_template(
        "reel_config.html",
        reel=reel_info,
        cfg=cfg,
        global_rules=global_rules,
        dm_feature=dm_feature,
        media_id=media_id,
        insights=media_insights.get("totals", {}),
        is_trial=is_trial,
        detected_ctas=detected_ctas,
        managed_effective=managed_effective,
    )


@app.route("/reels/<media_id>/managed", methods=["POST"])
def toggle_managed_externally(media_id):
    """Per-reel switch: 'on' = another tool (e.g. ManyChat) handles this reel's
    keyword comments, so the bot sends no keyword reply there; 'off' = normal."""
    mode = request.form.get("mode", "off")
    config = load_config()
    reel_configs = config.setdefault("reel_configs", {})
    cfg = reel_configs.setdefault(media_id, {"enabled": False, "rules": [], "use_global_rules": True})
    if mode == "on":
        cfg["managed_externally"] = True
        msg = "handled by another tool — keyword comments get no bot reply, Smart Replies on for the rest"
    else:
        cfg.pop("managed_externally", None)
        msg = "handled normally by the bot (keyword replies on)"
    save_config(config)
    flash(f"Content now {msg}.", "success")
    return redirect(url_for("reel_config", media_id=media_id))


@app.route("/reels/<media_id>/config/update", methods=["POST"])
def update_reel_config(media_id):
    """Update a reel's enabled state and global rules toggle."""
    config = load_config()
    reel_configs = config.setdefault("reel_configs", {})
    cfg = reel_configs.setdefault(media_id, {"enabled": True, "rules": [], "use_global_rules": True})
    cfg["enabled"] = "enabled" in request.form
    cfg["use_global_rules"] = "use_global_rules" in request.form
    save_config(config)
    flash("Reel settings updated.", "success")
    return redirect(url_for("reel_config", media_id=media_id))


@app.route("/reels/<media_id>/rules/add", methods=["POST"])
def add_reel_rule(media_id):
    """Add a rule to a specific reel."""
    config = load_config()
    reel_configs = config.setdefault("reel_configs", {})
    cfg = reel_configs.setdefault(media_id, {"enabled": True, "rules": [], "use_global_rules": True})

    keywords = [k.strip() for k in request.form["keywords"].split(",") if k.strip()]
    match_mode = request.form.get("match_mode", "contains")
    dm_message = request.form.get("dm_message", "").strip()
    fallback_reply = request.form.get("fallback_reply", "").strip()
    dm_enabled = "dm_enabled" in request.form

    # Collect reply variants (checked items from the form)
    replies = request.form.getlist("replies")
    replies = [r.strip() for r in replies if r.strip()]

    if not keywords or not replies:
        flash("Keywords and at least one reply variant are required.", "error")
        return redirect(url_for("reel_config", media_id=media_id))

    rule = {
        "keywords": keywords,
        "replies": replies,
        "reply": replies[0],  # backward compat
        "case_sensitive": False,
        "match_mode": match_mode,
    }
    if dm_enabled and dm_message:
        rule["dm_enabled"] = True
        rule["dm_message"] = dm_message
        if fallback_reply:
            rule["fallback_reply"] = fallback_reply

    cfg.setdefault("rules", []).append(rule)
    cfg["enabled"] = True
    save_config(config)
    flash(f"Rule added with {len(keywords)} keywords and {len(replies)} reply variants.", "success")
    return redirect(url_for("reel_config", media_id=media_id))


@app.route("/api/generate-variants", methods=["POST"])
def generate_variants():
    """Generate reply variant suggestions using OpenAI, with recent replies as tone examples."""
    keywords = request.json.get("keywords", [])
    if not keywords:
        return jsonify({"error": "No keywords provided"}), 400
    try:
        from ai_replier import AIReplier
        # Pull recent keyword + AI replies as tone examples
        tracker = ReplyTracker(DB_PATH)
        cursor = tracker.conn.execute(
            "SELECT reply_text FROM replied_comments "
            "WHERE matched_keyword NOT IN ('ai_skip', 'pre-existing', 'managed_keyword') "
            "AND reply_text != '(manual reply existed)' "
            "ORDER BY replied_at DESC LIMIT 15"
        )
        example_replies = [r[0] for r in cursor.fetchall() if r[0]]

        replier = AIReplier(tracker=tracker)
        variants = replier.generate_reply_variants(keywords, count=5, example_replies=example_replies)
        tracker.close()
        return jsonify({"variants": variants})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/reels/<media_id>/rules/delete/<int:index>", methods=["POST"])
def delete_reel_rule(media_id, index):
    """Delete a rule from a specific reel."""
    config = load_config()
    cfg = config.get("reel_configs", {}).get(media_id, {})
    rules_list = cfg.get("rules", [])
    if 0 <= index < len(rules_list):
        rules_list.pop(index)
        save_config(config)
        flash("Rule deleted.", "success")
    return redirect(url_for("reel_config", media_id=media_id))


# --- Global Rules ---


@app.route("/rules")
def rules():
    config = load_config()
    tracker = ReplyTracker(DB_PATH)

    auto_entries = tracker.get_auto_enabled_media()
    detected_keywords = set()
    keyword_reel_counts = {}
    for e in auto_entries:
        kw = e["keyword"].upper()
        detected_keywords.add(kw)
        keyword_reel_counts[kw] = keyword_reel_counts.get(kw, 0) + 1

    tracker.close()

    keyword_replies = config.get("keyword_replies", [])

    return render_template(
        "rules.html",
        detected_keywords=sorted(detected_keywords),
        keyword_reel_counts=keyword_reel_counts,
        keyword_replies=keyword_replies,
        total_reels=len(auto_entries),
    )


@app.route("/rules/save", methods=["POST"])
def save_keyword_replies():
    config = load_config()
    replies = request.form.getlist("replies")
    replies = [r.strip() for r in replies if r.strip()]
    config["keyword_replies"] = replies
    save_config(config)
    flash(f"Saved {len(replies)} reply variants.", "success")
    return redirect(url_for("rules"))


# --- Smart Replies (AI) ---


@app.route("/smart-replies")
def smart_replies():
    config = load_config()
    ai_config = config.get("ai_replies", {
        "enabled": False,
        "max_per_reel_per_poll": 3,
        "delay_min_seconds": 30,
        "delay_max_seconds": 120,
        "cooldown_hours": 24,
    })

    from ai_replier import SYSTEM_PROMPT, FRIENDS_SYSTEM_PROMPT, MODERATION_PROMPT, PERSONA_DEFAULTS
    persona = {**{k: "" for k in PERSONA_DEFAULTS}, **(config.get("persona") or {})}

    tracker = ReplyTracker(DB_PATH)
    cursor = tracker.conn.execute(
        "SELECT username, comment_text, reply_text, replied_at "
        "FROM replied_comments WHERE matched_keyword = 'ai_generated' "
        "ORDER BY replied_at DESC LIMIT 20"
    )
    recent_ai = [
        {"username": r[0], "comment": r[1], "reply": r[2], "time": r[3]}
        for r in cursor.fetchall()
    ]
    tracker.close()

    return render_template(
        "smart_replies.html",
        ai_config=ai_config,
        default_prompt=SYSTEM_PROMPT,
        default_friends_prompt=FRIENDS_SYSTEM_PROMPT,
        default_moderation_prompt=MODERATION_PROMPT,
        persona=persona,
        persona_defaults=PERSONA_DEFAULTS,
        recent_ai=recent_ai,
    )


@app.route("/smart-replies/save", methods=["POST"])
def save_smart_replies():
    config = load_config()
    ai = config.setdefault("ai_replies", {})
    ai["enabled"] = "enabled" in request.form
    ai["max_per_reel_per_poll"] = int(request.form.get("max_per_reel", 3))
    ai["delay_min_seconds"] = int(request.form.get("delay_min", 30))
    ai["delay_max_seconds"] = int(request.form.get("delay_max", 120))
    skip_users = request.form.get("skip_users", "").strip()
    ai["skip_users"] = [u.strip().lower() for u in skip_users.split(",") if u.strip()]
    friends_list = request.form.get("friends_list", "").strip()
    ai["friends_list"] = [u.strip().lower() for u in friends_list.split(",") if u.strip()]

    from ai_replier import SYSTEM_PROMPT, FRIENDS_SYSTEM_PROMPT, MODERATION_PROMPT, PERSONA_DEFAULTS
    # A prompt left at the built-in default isn't stored, so it follows future updates
    for key, default in (("system_prompt", SYSTEM_PROMPT), ("friends_prompt", FRIENDS_SYSTEM_PROMPT),
                         ("moderation_prompt", MODERATION_PROMPT)):
        value = request.form.get(key, "").replace("\r\n", "\n").strip()
        if value and value != default.strip():
            ai[key] = value
        elif key in request.form:
            ai.pop(key, None)

    persona = config.setdefault("persona", {})
    for key in PERSONA_DEFAULTS:
        if f"persona_{key}" in request.form:
            persona[key] = request.form.get(f"persona_{key}", "").strip()

    save_config(config)
    flash("Smart Reply settings saved.", "success")
    return redirect(url_for("smart_replies"))


# --- Scratch Pad (DM Templates) ---


@app.route("/scratch-pad")
def scratch_pad():
    tag_filter = request.args.get("tag", "").strip()
    tracker = ReplyTracker(DB_PATH)
    templates = tracker.get_templates(tag=tag_filter if tag_filter else None)
    # Collect all unique tags for the filter pills
    all_templates = tracker.get_templates() if tag_filter else templates
    all_tags = set()
    for t in all_templates:
        for tag in t.get("tags", "").split(","):
            tag = tag.strip()
            if tag:
                all_tags.add(tag)
    # What each live keyword delivers by DM: the keywords of active detected
    # CTAs, the templates matching each, and which one is picked.
    picked = load_config().get("dm_delivery", {}) or {}
    rows = tracker.conn.execute(
        "SELECT DISTINCT UPPER(d.keyword) FROM detected_ctas d JOIN media_cache m ON m.media_id = d.media_id "
        "WHERE COALESCE(d.override, '') != 'disabled' AND COALESCE(m.archived, 0) = 0 ORDER BY 1").fetchall()
    delivery = {"choices": [], "single": 0, "missing": []}
    active_keywords = [kw for (kw,) in rows]
    for kw in active_keywords:
        matches = tracker.match_templates_by_keyword(kw)
        if not matches:
            delivery["missing"].append(kw)
        elif len(matches) == 1:
            delivery["single"] += 1
        else:
            chosen = str(picked.get(kw.lower(), matches[0]["id"]))
            if chosen not in {str(m["id"]) for m in matches}:
                chosen = str(matches[0]["id"])
            delivery["choices"].append({"keyword": kw, "chosen": chosen, "options": [
                {"id": str(m["id"]), "tags": m.get("tags", ""), "preview": " ".join((m.get("body") or "").split())[:70]}
                for m in matches]})
    tracker.close()
    return render_template(
        "scratch_pad.html",
        templates=templates,
        all_tags=sorted(all_tags, key=str.lower),
        active_tag=tag_filter,
        delivery=delivery,
        dm_opening=dm_flow.opening_texts(),
        dm_opening_defaults=dm_flow.OPENING_DEFAULTS,
    )


@app.route("/scratch-pad/dm-texts", methods=["POST"])
def save_dm_texts():
    """The opening DM and follow-check texts every keyword comment's DM gets."""
    try:
        texts = dm_flow.clean_texts(request.form)
    except ValueError as e:
        flash(f"DM texts not saved: {e}", "error")
        return redirect(url_for("scratch_pad") + "#dm-texts")
    config = load_config()
    config["dm_texts"] = texts
    save_config(config)
    flash("DM conversation texts saved. They apply to the next keyword comment.", "success")
    return redirect(url_for("scratch_pad") + "#dm-texts")


@app.route("/scratch-pad/dm-delivery", methods=["POST"])
def save_dm_delivery():
    """Which template each keyword delivers by DM, where several match."""
    config = load_config()
    picked = config.get("dm_delivery", {}) or {}
    for key, value in request.form.items():
        if key.startswith("kw:") and value.strip().isdigit():
            picked[key[3:].lower().strip()] = int(value)
    config["dm_delivery"] = picked
    save_config(config)
    flash("Saved which message each keyword sends by DM.", "success")
    return redirect(url_for("scratch_pad"))


@app.route("/scratch-pad/add", methods=["POST"])
def add_template():
    body = request.form.get("body", "").strip()
    tags = request.form.get("tags", "").strip()
    if not body:
        flash("Message body is required.", "error")
        return redirect(url_for("scratch_pad"))
    # Auto-generate title from first tag
    first_tag = tags.split(",")[0].strip() if tags else ""
    title = first_tag or body[:30]
    tracker = ReplyTracker(DB_PATH)
    tracker.add_template(title, body, tags)
    tracker.close()
    flash("Template added!", "success")
    return redirect(url_for("scratch_pad"))


@app.route("/scratch-pad/<int:template_id>/update", methods=["POST"])
def update_template(template_id):
    body = request.form.get("body", "").strip()
    tags = request.form.get("tags", "").strip()
    if not body:
        flash("Message body is required.", "error")
        return redirect(url_for("scratch_pad"))
    first_tag = tags.split(",")[0].strip() if tags else ""
    title = first_tag or body[:30]
    tracker = ReplyTracker(DB_PATH)
    tracker.update_template(template_id, title, body, tags)
    tracker.close()
    flash("Template updated.", "success")
    return redirect(url_for("scratch_pad"))


@app.route("/scratch-pad/<int:template_id>/delete", methods=["POST"])
def delete_template(template_id):
    tracker = ReplyTracker(DB_PATH)
    tracker.delete_template(template_id)
    tracker.close()
    flash("Template deleted.", "success")
    return redirect(url_for("scratch_pad"))


@app.route("/api/scratch-pad/<int:template_id>/copied", methods=["POST"])
def template_copied(template_id):
    """Increment use count when a template is copied."""
    tracker = ReplyTracker(DB_PATH)
    tracker.increment_template_use(template_id)
    tracker.close()
    return jsonify({"status": "ok"})


@app.route("/api/scratch-pad/match-all")
def match_all_templates():
    """Return all templates for client-side matching."""
    tracker = ReplyTracker(DB_PATH)
    templates = tracker.get_templates()
    tracker.close()
    return jsonify({
        "templates": [{"id": t["id"], "tags": t["tags"], "body": t["body"]} for t in templates]
    })


@app.route("/api/scratch-pad/match")
def match_template():
    """Find all matching templates for a keyword. Used by dashboard clipboard buttons."""
    keyword = request.args.get("keyword", "").strip()
    if not keyword:
        return jsonify({"matches": []})
    tracker = ReplyTracker(DB_PATH)
    templates = tracker.match_templates_by_keyword(keyword)
    tracker.close()
    return jsonify({
        "matches": [{"id": t["id"], "tags": t["tags"], "body": t["body"]} for t in templates]
    })


# --- Logs ---


@app.route("/logs")
def logs():
    tracker = ReplyTracker(DB_PATH)
    log_entries = tracker.get_logs(limit=200, offset=0)
    for entry in log_entries:
        entry["time"] = _to_local(entry["time"])
    total = tracker.conn.execute("SELECT COUNT(*) FROM bot_logs").fetchone()[0]
    tracker.close()
    return render_template("logs.html", logs=log_entries, total=total)


@app.route("/logs/clear", methods=["POST"])
def clear_logs():
    tracker = ReplyTracker(DB_PATH)
    tracker.clear_logs()
    tracker.close()
    flash("Logs cleared.", "success")
    return redirect(url_for("logs"))


@app.route("/api/logs")
def api_logs():
    """JSON endpoint for infinite scroll log loading."""
    offset = int(request.args.get("offset", 0))
    limit = int(request.args.get("limit", 200))
    level_filter = request.args.get("level", "").strip().upper()
    tracker = ReplyTracker(DB_PATH)

    if level_filter:
        rows = tracker.conn.execute(
            "SELECT timestamp, level, media_id, message, details FROM bot_logs WHERE level = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (level_filter, limit, offset),
        ).fetchall()
        total = tracker.conn.execute("SELECT COUNT(*) FROM bot_logs WHERE level = ?", (level_filter,)).fetchone()[0]
    else:
        rows = tracker.conn.execute(
            "SELECT timestamp, level, media_id, message, details FROM bot_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        total = tracker.conn.execute("SELECT COUNT(*) FROM bot_logs").fetchone()[0]

    tracker.close()
    logs = [{"time": _to_local(r[0]), "level": r[1], "media_id": r[2], "message": r[3], "details": r[4]} for r in rows]
    return jsonify({"logs": logs, "total": total, "has_more": offset + len(logs) < total})


# --- Insights ---

_insights_fetching = False


def _insights_daemon(interval_hours: int = 6):
    """Background daemon: refresh insights every N hours regardless of page visits."""
    import time as _t
    _t.sleep(60)  # let Flask boot
    while True:
        try:
            _fetch_all_insights()
        except Exception as e:
            print(f"  [insights_daemon] error (non-fatal): {e}")
        _t.sleep(interval_hours * 3600)


def _media_sync_daemon(interval_minutes: int = 30):
    """Background daemon: sync media cache + CTA detection every 30 minutes.
    Replaces the media sync that used to happen during polling."""
    import time as _t
    _t.sleep(90)  # let Flask boot + insights daemon start first
    while True:
        try:
            api = InstagramAPI(CONFIG_PATH)
            tracker = ReplyTracker(DB_PATH)
            result = api.get_media(limit=0)  # limit=0 means fetch all pages
            media_list = result.get("data", [])
            if media_list:
                tracker.cache_media(media_list, full_sync=True)
                # run_cta_detection() with no args now only scans captions with
                # cta_scanned = 0 (see tracker.py) — previously it re-sent every
                # non-archived caption to OpenAI on every 30-min cycle, regardless
                # of whether it had already been scanned.
                cta_count = tracker.run_cta_detection()
                print(f"  [media_sync] Cached {len(media_list)} media items, {cta_count} new CTAs detected")
            tracker.close()
        except Exception as e:
            print(f"  [media_sync] error (non-fatal): {e}")
        _t.sleep(interval_minutes * 60)


def _backup_daemon(interval_hours: int = 24):
    """Background daemon: daily DB/config/.env backup via rclone (see BACKUP_REMOTE)."""
    import time as _t
    if not _backup_settings()[0]:
        print(f"  [backup_daemon] {_backup_settings()[1]}")
        return
    _t.sleep(120)  # let Flask boot + other daemons start first
    # Don't back up on every restart (deploy-heavy days would upload replies.db
    # many times and get rate limited): wait out the day since the last good one.
    wait = _seconds_until_backup_due(interval_hours)
    if wait > 0:
        print(f"  [backup_daemon] last backup is recent; next in {wait / 3600:.1f}h")
        _t.sleep(wait)
    while True:
        try:
            result = perform_backup()
            if result["status"] != "ok":
                # One retry before alerting: cloud storage occasionally stalls for a few minutes.
                tracker = ReplyTracker(DB_PATH)
                tracker.log("BACKUP_RETRY", f"Daily backup failed, retrying in 10 min: {result['error']}")
                tracker.close()
                _t.sleep(600)
                result = perform_backup()
            tracker = ReplyTracker(DB_PATH)
            if result["status"] == "ok":
                tracker.log("BACKUP", f"Daily backup: {', '.join(result['files'])}")
            else:
                tracker.log("BACKUP_FAIL", f"Daily backup failed: {result['error']}")
                _alert("⚠️ Daily backup failed", result["error"][:240],
                       key=f"backup-fail-{datetime.now(timezone.utc).date().isoformat()}")
            tracker.close()
        except Exception as e:
            print(f"  [backup_daemon] error (non-fatal): {e}")
        _t.sleep(interval_hours * 3600)


def _seconds_until_backup_due(interval_hours: int) -> float:
    """Seconds until interval_hours have passed since the last successful backup
    (daily or manual, from bot_logs); 0 if it's due now or none is on record."""
    try:
        tracker = ReplyTracker(DB_PATH)
        row = tracker.conn.execute(
            "SELECT timestamp FROM bot_logs WHERE level = 'BACKUP' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        tracker.close()
        if not row:
            return 0
        last = datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc)
        due = last + timedelta(hours=interval_hours)
        return max(0.0, (due - datetime.now(timezone.utc)).total_seconds())
    except Exception as e:
        print(f"  [backup_daemon] couldn't read last backup time, backing up now: {e}")
        return 0


_alerted_keys = set()


def _alert(title: str, body: str, key: str = None):
    """Something an admin should look at: logged as level ALERT (Logs tab, Errors
    filter) and printed to stdout/journalctl. Sent at most once per key per process.
    Hook a push/email/Slack notification in here if you want one."""
    if key:
        if key in _alerted_keys:
            return
        _alerted_keys.add(key)
    print(f"  [ALERT] {title}: {body}")
    try:
        tracker = ReplyTracker(DB_PATH)
        try:
            tracker.log("ALERT", f"{title}: {body}")
        finally:
            tracker.close()
    except Exception as e:
        print(f"  [ALERT] couldn't log: {e}")


# --- Instagram token renewal ---------------------------------------------------
# Instagram Login long-lived tokens last 60 days and can be renewed for another
# 60 once they are at least 24 hours old. Renewing daily keeps the connection
# alive with no reconnects. (InstagramAPI.refresh_if_needed() only ran from the
# old polling loop, which nothing calls since the move to webhooks.)

TOKEN_MIN_AGE_HOURS = 24        # Instagram refuses to renew a younger token
TOKEN_ALERT_DAYS_LEFT = 7       # alert if it still expires within this many days
_token_failures = 0


def refresh_instagram_token(force: bool = False) -> dict:
    """Renew the long-lived Instagram token and save it everywhere it is read
    (config.json, .env/os.environ, the running bot). Returns a result dict:
    {"ok": True, "days_left": n} | {"ok": True, "skipped": reason} | {"ok": False, "error": msg}."""
    config = load_config()
    ig = config.get("instagram", {})
    token = _resolve_env(ig.get("access_token", ""))
    if not token or token.startswith("${"):
        return {"ok": False, "error": "No Instagram token configured"}

    last = ig.get("token_refreshed_at")
    if last and not force:
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(last)
            if age < timedelta(hours=TOKEN_MIN_AGE_HOURS):
                return {"ok": True, "skipped": f"token is only {int(age.total_seconds() // 3600)}h old"}
        except ValueError:
            pass

    try:
        resp = requests.get("https://graph.instagram.com/refresh_access_token",
                            params={"grant_type": "ig_refresh_token", "access_token": token},
                            timeout=30)
        data = resp.json()
    except Exception as e:
        return {"ok": False, "error": f"Instagram unreachable: {e}"}
    if resp.status_code != 200 or "access_token" not in data:
        msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else None
        return {"ok": False, "error": f"HTTP {resp.status_code}: {msg or 'no token returned'}"}

    new_token = data["access_token"]
    expires_in = int(data.get("expires_in", 5184000))
    now = datetime.now(timezone.utc)
    config = load_config()   # re-read: keep any settings saved in the meantime
    config["instagram"]["access_token"] = new_token
    config["instagram"]["token_refreshed_at"] = now.isoformat()
    config["instagram"]["token_expires_at"] = (now + timedelta(seconds=expires_in)).isoformat()
    save_config(config)
    propagate_credentials(config["instagram"])
    if bot_engine is not None and getattr(bot_engine, "api", None) is not None:
        bot_engine.api.access_token = new_token
    return {"ok": True, "days_left": expires_in // 86400}


def _resolve_env(value):
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.environ.get(value[2:-1], value)
    return value


def check_instagram_token() -> dict:
    """One daily pass: renew, log the outcome, alert after two failures in a row
    or when the token expires within TOKEN_ALERT_DAYS_LEFT days."""
    global _token_failures
    result = refresh_instagram_token()
    tracker = ReplyTracker(DB_PATH)
    try:
        if result.get("ok") and "days_left" in result:
            _token_failures = 0
            tracker.log("TOKEN", f"Instagram token renewed, valid {result['days_left']} more days")
        elif result.get("ok"):
            _token_failures = 0
        else:
            _token_failures += 1
            tracker.log("ERROR", f"Instagram token renewal failed ({_token_failures} in a row): "
                                 f"{result['error']}")
    finally:
        tracker.close()

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _token_failures >= 2:
        _alert("⚠️ Instagram connection: token renewal failing",
               f"{result.get('error', '')[:200]} Reconnect Instagram in Settings (on a computer) if this continues.",
               key=f"ig-token-fail-{today}")
    expires_at = load_config().get("instagram", {}).get("token_expires_at")
    if expires_at:
        try:
            left = datetime.fromisoformat(expires_at) - datetime.now(timezone.utc)
            if left < timedelta(days=TOKEN_ALERT_DAYS_LEFT):
                _alert(f"⚠️ Instagram token expires in {max(left.days, 0)} days",
                       "Automatic renewal hasn't worked. Reconnect Instagram in Settings on a computer.",
                       key=f"ig-token-expiring-{today}")
        except ValueError:
            pass
    return result


def _token_refresh_daemon(interval_hours: int = 24):
    """Background daemon: renew the Instagram token once a day."""
    import time as _t
    _t.sleep(20 * 60)  # let a fresh restart settle first
    while True:
        try:
            r = check_instagram_token()
            print(f"  [token] {r}")
        except Exception as e:
            print(f"  [token] error (non-fatal): {e}")
        _t.sleep(interval_hours * 3600)


# Bot logs and raw webhook payloads older than this are purged daily. If your privacy
# policy promises a retention period, keep this number in step with it.
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "183"))
WEBHOOK_DEBUG_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webhook_debug.log")
# Held while appending to or rewriting the debug log, so a webhook arriving
# during a trim or a deletion rewrite isn't lost.
WEBHOOK_LOG_LOCK = threading.Lock()


def trim_webhook_debug_log(days: int = RETENTION_DAYS, path: str = None) -> int:
    """Drop raw webhook payloads older than `days` from the debug log.
    Each line starts with its UTC ISO timestamp, so lines compare as text.
    Returns the number of lines removed."""
    path = path or WEBHOOK_DEBUG_LOG
    if not os.path.exists(path):
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    removed = 0
    tmp_path = path + ".trim"
    with WEBHOOK_LOG_LOCK:
        with open(path, "r", errors="replace") as src, open(tmp_path, "w") as dst:
            for line in src:
                if line[:len(cutoff)] < cutoff:
                    removed += 1
                else:
                    dst.write(line)
        if removed:
            os.replace(tmp_path, path)
        else:
            os.remove(tmp_path)
    return removed


def purge_old_data(days: int = RETENTION_DAYS) -> dict:
    """Delete bot logs and raw webhook payloads older than `days`."""
    tracker = ReplyTracker(DB_PATH)
    try:
        logs_removed = tracker.trim_logs(days=days)
        payloads_removed = trim_webhook_debug_log(days=days)
        if logs_removed or payloads_removed:
            tracker.log("RETENTION", f"Purged data older than {days} days: "
                                     f"{logs_removed} log rows, {payloads_removed} webhook payloads")
    finally:
        tracker.close()
    return {"logs": logs_removed, "webhook_payloads": payloads_removed}


def _retention_daemon(interval_hours: int = 24):
    """Background daemon: daily purge of data past the retention period."""
    import time as _t
    _t.sleep(10 * 60)  # after startup work has settled
    while True:
        try:
            purge_old_data()
        except Exception as e:
            print(f"  [retention] error (non-fatal): {e}")
        _t.sleep(interval_hours * 3600)



def _fetch_all_insights():
    """Background worker: fetch insights from Instagram API and cache in DB."""
    global _insights_fetching
    if _insights_fetching:
        return
    _insights_fetching = True
    try:
        api = InstagramAPI(CONFIG_PATH)
        tracker = ReplyTracker(DB_PATH)

        if api.is_throttled():
            tracker.log("WARN", "Insights fetch skipped — API throttled")
            tracker.close()
            return

        now = int(_time.time())

        # 1. Daily reach + follower_count (90 days in 30-day chunks — API max per query)
        daily_points = []
        for chunk_start in range(90, 0, -30):
            chunk_end = max(chunk_start - 30, 0)
            since_ts = now - (chunk_start * 86400)
            until_ts = now - (chunk_end * 86400)
            try:
                data = api.get_daily_reach(since_ts, until_ts)
                for entry in data.get("data", [{}])[0].get("values", []):
                    date_str = entry["end_time"][:10]
                    daily_points.append({"date": date_str, "metric": "reach", "value": entry["value"]})
            except Exception:
                pass
            # Daily new followers (follower_count metric)
            try:
                data = api._get(
                    f"{api.account_id}/insights",
                    params={"metric": "follower_count", "period": "day",
                            "since": since_ts, "until": until_ts},
                )
                for entry in data.get("data", [{}])[0].get("values", []):
                    date_str = entry["end_time"][:10]
                    daily_points.append({"date": date_str, "metric": "follower_count", "value": entry["value"]})
            except Exception:
                pass
        if daily_points:
            tracker.store_daily_insights(daily_points)

        # 1b. Follows and unfollows per day, and today's real follower total
        try:
            _sync_follow_days(api, tracker)
        except Exception as e:
            print(f"  [insights] follows/unfollows sync failed (non-fatal): {e}")

        # 2. Overview totals for each period (chunk into 30-day max per API call)
        def _fetch_overview_chunk(api, since_ts, until_ts):
            """Fetch overview totals for a single <=30 day chunk."""
            chunk = {}
            try:
                data = api.get_account_totals(
                    ["accounts_engaged", "likes", "comments", "shares", "saves"], since_ts, until_ts
                )
                for d in data.get("data", []):
                    chunk[d["name"]] = d.get("total_value", {}).get("value", 0)
            except Exception:
                pass
            try:
                data = api.get_account_totals(["follows_and_unfollows"], since_ts, until_ts, breakdown="follow_type")
                for d in data.get("data", []):
                    for bd in d.get("total_value", {}).get("breakdowns", []):
                        for r in bd.get("results", []):
                            dim = r["dimension_values"][0]
                            if dim == "FOLLOWER":
                                chunk["follows"] = r["value"]
                            elif dim == "NON_FOLLOWER":
                                chunk["unfollows"] = r["value"]
            except Exception:
                pass
            try:
                data = api.get_account_totals(["reach"], since_ts, until_ts, breakdown="follow_type")
                for d in data.get("data", []):
                    tv = d.get("total_value", {})
                    chunk["reach_total"] = tv.get("value", 0)
                    for bd in tv.get("breakdowns", []):
                        for r in bd.get("results", []):
                            dim = r["dimension_values"][0].lower()
                            chunk[f"reach_{dim}"] = r["value"]
            except Exception:
                pass
            try:
                data = api.get_account_totals(
                    ["reach", "total_interactions"], since_ts, until_ts, breakdown="media_product_type"
                )
                content = {}
                for d in data.get("data", []):
                    metric_name = d["name"]
                    for bd in d.get("total_value", {}).get("breakdowns", []):
                        for r in bd.get("results", []):
                            mtype = r["dimension_values"][0]
                            content.setdefault(mtype, {})[metric_name] = r["value"]
                chunk["content_breakdown"] = content
            except Exception:
                pass
            return chunk

        for days in [7, 14, 30, 90]:
            if api.is_throttled():
                break

            if days <= 30:
                since = now - (days * 86400)
                overview = _fetch_overview_chunk(api, since, now)
            else:
                # Chunk into 30-day pieces and sum
                overview = {}
                for chunk_start in range(days, 0, -30):
                    chunk_end = max(chunk_start - 30, 0)
                    s = now - (chunk_start * 86400)
                    u = now - (chunk_end * 86400)
                    chunk = _fetch_overview_chunk(api, s, u)
                    # Sum numeric fields
                    for k, v in chunk.items():
                        if k == "content_breakdown":
                            cb = overview.setdefault("content_breakdown", {})
                            for mtype, metrics in v.items():
                                for mk, mv in metrics.items():
                                    cb.setdefault(mtype, {})[mk] = cb.get(mtype, {}).get(mk, 0) + mv
                        elif isinstance(v, (int, float)):
                            overview[k] = overview.get(k, 0) + v

            # Store as JSON in cache_meta
            tracker.conn.execute(
                "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, ?)",
                (f"insights_overview_{days}", json.dumps(overview)),
            )
            tracker.conn.commit()

        # 3. Demographics (4 calls, lifetime data)
        for breakdown in ["city", "country", "age", "gender"]:
            if api.is_throttled():
                break
            try:
                data = api.get_follower_demographics(breakdown)
                results = []
                for d in data.get("data", []):
                    for bd in d.get("total_value", {}).get("breakdowns", []):
                        for r in bd.get("results", []):
                            results.append({
                                "dimension": r["dimension_values"][0],
                                "value": r["value"],
                            })
                tracker.store_audience_data(breakdown, results)
            except Exception:
                pass

        # 4. Refresh is_shared_to_feed flags (detect Trial→Feed promotions)
        try:
            fresh_media = api.get_media(limit=0)
            for m in fresh_media.get("data", []):
                tracker.conn.execute(
                    "UPDATE media_cache SET is_shared_to_feed = ? WHERE media_id = ?",
                    (1 if m.get("is_shared_to_feed") else 0, m["id"]),
                )
            tracker.conn.commit()
        except Exception:
            pass

        # 5. Per-media insights (all content within 60-day window)
        cutoff_60d = (datetime.utcnow() - timedelta(days=60)).isoformat()
        cached_media = [m for m in tracker.get_cached_media() if m.get("timestamp", "") >= cutoff_60d]
        fetched = 0
        for m in cached_media:
            if api.is_throttled():
                break
            try:
                data = api.get_media_insights(m["media_id"])
                metrics = []
                for d in data.get("data", []):
                    vals = d.get("values", [])
                    v = vals[0]["value"] if vals else 0
                    metrics.append({"metric": d["name"], "value": v})
                if metrics:
                    tracker.store_media_insights(m["media_id"], metrics)
                    fetched += 1
            except Exception:
                pass

        # Cleanup: purge history snapshots older than 60 days
        cleanup_cutoff = (datetime.utcnow() - timedelta(days=60)).strftime("%Y-%m-%d")
        tracker.conn.execute(
            "DELETE FROM insights_media_history WHERE snapshot_date < ?",
            (cleanup_cutoff,),
        )
        tracker.conn.commit()

        tracker.set_insights_cache_time()
        tracker.log("INFO", f"Insights refreshed ({fetched}/{len(cached_media)} posts)")
        tracker.close()
    except Exception as e:
        print(f"  Insights fetch error: {e}")
    finally:
        _insights_fetching = False


@app.route("/insights")
def insights():
    tracker = ReplyTracker(DB_PATH)
    cache_age = tracker.get_insights_cache_age()
    has_data = cache_age is not None
    tracker.close()

    # Trigger background fetch if stale (>1 hour) or never fetched
    if cache_age is None or cache_age > 3600:
        threading.Thread(target=_fetch_all_insights, daemon=True).start()

    return render_template("insights.html", has_data=has_data, cache_age=cache_age)


@app.route("/api/insights/overview")
def api_insights_overview():
    """Overview cards + daily reach chart for a period."""
    try:
        period = int(request.args.get("period", 30))
    except (ValueError, TypeError):
        period = 30
    if period not in (7, 14, 30, 90):
        period = 30

    tracker = ReplyTracker(DB_PATH)

    # Read cached overview
    row = tracker.conn.execute(
        "SELECT value FROM cache_meta WHERE key = ?", (f"insights_overview_{period}",)
    ).fetchone()

    if not row:
        tracker.close()
        return jsonify({"status": "loading"})

    overview = json.loads(row[0])

    # Daily reach from insights_daily
    until_date = datetime.utcnow().strftime("%Y-%m-%d")
    since_date = (datetime.utcnow() - timedelta(days=period)).strftime("%Y-%m-%d")
    daily_reach = tracker.get_daily_reach(since_date, until_date)

    # Followers count
    try:
        api = InstagramAPI(CONFIG_PATH)
        info = api.get_account_info()
        followers_count = info.get("followers_count", 0)
    except Exception:
        followers_count = 0

    tracker.close()

    return jsonify({
        "status": "ok",
        "period": period,
        "reached": overview.get("reach_total", 0),
        "reached_follower": overview.get("reach_follower", 0),
        "reached_nonfollower": overview.get("reach_non_follower", 0),
        "engaged": overview.get("accounts_engaged", 0),
        "follows": overview.get("follows", 0),
        "unfollows": overview.get("unfollows", 0),
        "followers_count": followers_count,
        "likes": overview.get("likes", 0),
        "comments": overview.get("comments", 0),
        "shares": overview.get("shares", 0),
        "saves": overview.get("saves", 0),
        "content_breakdown": overview.get("content_breakdown", {}),
        "daily_reach": daily_reach,
    })


@app.route("/api/insights/top-posts")
def api_insights_top_posts():
    """Top performing posts sorted by a metric."""
    sort_by = request.args.get("sort", "reach")
    limit = int(request.args.get("limit", 12))

    tracker = ReplyTracker(DB_PATH)

    if sort_by in ("hot", "viral"):
        posts = tracker.compute_trending_scores(limit=limit, sort_mode=sort_by)
    else:
        if sort_by not in ("views", "reach", "likes", "comments", "shares", "saved"):
            sort_by = "reach"
        posts = tracker.get_top_media(sort_by=sort_by, limit=limit)

    plateaued_ids = set(tracker.detect_plateaued_trials())

    # Ensure all plateaued trials appear even if not in the top N
    existing_ids = set(p["media_id"] for p in posts)
    missing_plateaued = plateaued_ids - existing_ids
    if missing_plateaued:
        all_media = tracker.get_top_media(sort_by="reach", limit=500)
        for p in all_media:
            if p["media_id"] in missing_plateaued:
                posts.append(p)

    dismissed_ids = tracker.get_dismissed_promotes()
    for p in posts:
        p["promote"] = p.get("is_trial", False) and p["media_id"] in plateaued_ids
        p["dismissed"] = p["media_id"] in dismissed_ids
    tracker.close()
    return jsonify({"status": "ok", "posts": posts})


@app.route("/api/insights/dismiss-promote", methods=["POST"])
def api_dismiss_promote():
    """Dismiss the Promote badge for a media item."""
    media_id = request.json.get("media_id", "")
    if not media_id:
        return jsonify({"error": "No media_id"}), 400
    tracker = ReplyTracker(DB_PATH)
    tracker.dismiss_promote(media_id)
    tracker.close()
    return jsonify({"status": "ok"})


@app.route("/api/insights/audience")
def api_insights_audience():
    """Audience demographics by breakdown type."""
    breakdown = request.args.get("breakdown", "city")
    if breakdown not in ("city", "country", "age", "gender"):
        breakdown = "city"

    tracker = ReplyTracker(DB_PATH)
    data = tracker.get_audience(breakdown)
    tracker.close()
    return jsonify({"status": "ok", "breakdown": breakdown, "data": data})


FOLLOW_HISTORY_DAYS = 90     # how far back the follows/unfollows backfill goes
FOLLOW_REFRESH_DAYS = 4      # recent days are re-fetched: Instagram fills them in late


def _sync_follow_days(api, tracker, max_calls: int = 100) -> int:
    """Store each day's follows and unfollows (metric follows_and_unfollows, one
    API call per local calendar day) plus today's measured follower total.
    Instagram's follower_count metric is neither gross nor net, so the growth
    chart is built from these. Returns the number of days fetched."""
    today = datetime.now(_LOCAL_TZ).date()
    have = tracker.get_follow_series((today - timedelta(days=FOLLOW_HISTORY_DAYS)).isoformat(),
                                     today.isoformat())["follows"]
    points, calls = [], 0
    for back in range(1, FOLLOW_HISTORY_DAYS + 1):
        day = today - timedelta(days=back)
        if day.isoformat() in have and back > FOLLOW_REFRESH_DAYS:
            continue
        if calls >= max_calls:
            break
        start = datetime(day.year, day.month, day.day, tzinfo=_LOCAL_TZ)
        end = start + timedelta(days=1)
        calls += 1
        try:
            data = api.get_account_totals(["follows_and_unfollows"], int(start.timestamp()),
                                          int(end.timestamp()), breakdown="follow_type")
        except Exception:
            continue
        vals = {}
        for d in data.get("data", []):
            for bd in d.get("total_value", {}).get("breakdowns", []):
                for r in bd.get("results", []):
                    vals[r["dimension_values"][0]] = r.get("value", 0)
        if not vals:
            continue
        points.append({"date": day.isoformat(), "metric": "follows", "value": vals.get("FOLLOWER", 0)})
        points.append({"date": day.isoformat(), "metric": "unfollows", "value": vals.get("NON_FOLLOWER", 0)})
    try:
        total = api.get_account_info().get("followers_count", 0)
        if total:
            points.append({"date": today.isoformat(), "metric": "followers_total", "value": total})
    except Exception:
        pass
    if points:
        tracker.store_daily_insights(points)
    return calls


def _follower_series(tracker, period: int, current_total: int) -> list:
    """Per-day follows, unfollows, net and follower total for the growth chart.
    A day's total is the measured snapshot when one was saved, otherwise it is
    worked backwards from the next known total using net (follows - unfollows).
    Empty if no follows data has been stored yet."""
    today = datetime.now(_LOCAL_TZ).date()
    since = today - timedelta(days=period)
    data = tracker.get_follow_series(since.isoformat(), today.isoformat())
    follows, unfollows, snaps = data["follows"], data["unfollows"], data["followers_total"]
    if not follows:
        return []
    days = [(since + timedelta(days=i)).isoformat() for i in range(period + 1)]
    out, running = [], current_total
    for d in reversed(days):
        measured = d in snaps and d != today.isoformat()
        if measured:
            running = snaps[d]
        f, u = follows.get(d), unfollows.get(d, 0)
        out.append({"date": d, "follows": f or 0, "unfollows": u or 0, "net": (f or 0) - (u or 0),
                    "new_followers": f or 0, "total": running, "measured": measured, "has_data": f is not None})
        running -= (f or 0) - (u or 0)
    out.reverse()
    # Drop leading days from before the stored history and trailing days
    # Instagram hasn't reported yet
    while out and not out[0]["has_data"]:
        out.pop(0)
    while out and (not out[-1]["has_data"] or (out[-1]["follows"] == 0 and out[-1]["unfollows"] == 0)):
        out.pop()
    return out


@app.route("/api/insights/followers")
def api_insights_followers():
    """Follower growth chart data with real-time current count."""
    try:
        period = int(request.args.get("period", 30))
    except (ValueError, TypeError):
        period = 30
    tracker = ReplyTracker(DB_PATH)

    until_date = datetime.utcnow().strftime("%Y-%m-%d")
    since_date = (datetime.utcnow() - timedelta(days=period)).strftime("%Y-%m-%d")
    growth = tracker.get_follower_growth(since_date, until_date)

    # Get real-time follower count and compute historical totals by working backwards
    current_total = 0
    try:
        api = InstagramAPI(CONFIG_PATH)
        info = api.get_account_info()
        current_total = info.get("followers_count", 0)
    except Exception:
        pass

    # Trim trailing days with 0 new followers (24-48h Instagram data delay)
    while growth and growth[-1]["new_followers"] == 0:
        growth.pop()

    # Preferred: follows and unfollows per day (see _sync_follow_days)
    total_series = _follower_series(tracker, period, current_total) if current_total > 0 else []
    net_based = bool(total_series)
    if net_based:
        growth = [{"date": d["date"], "new_followers": d["follows"]} for d in total_series]

    # Fallback until that history exists: the old follower_count series
    if not net_based and current_total > 0 and growth:
        running = current_total
        for g in reversed(growth):
            total_series.append({"date": g["date"], "new_followers": g["new_followers"], "total": running})
            running -= g["new_followers"]
        total_series.reverse()

    # Build follower-gain-per-reel correlation: match reels to the day they were posted
    follower_by_date = {g["date"]: g["new_followers"] for g in growth}
    cached = tracker.get_cached_media()
    reel_gains = []
    for m in cached:
        ts = m.get("timestamp", "")[:10]
        if ts and ts in follower_by_date:
            reel_gains.append({
                "media_id": m["media_id"],
                "caption": (m.get("caption") or "")[:60],
                "thumbnail": f"/thumb/{m['media_id']}",
                "permalink": m.get("permalink", ""),
                "date": ts,
                "new_followers": follower_by_date[ts],
                "likes": m.get("like_count", 0),
                "comments": m.get("comments_count", 0),
            })
    reel_gains.sort(key=lambda x: (-x["new_followers"], -x["likes"]))

    tracker.close()
    return jsonify({
        "status": "ok",
        "data": total_series,
        "current_total": current_total,
        "net_based": net_based,
        "reel_gains": reel_gains[:20],
    })


@app.route("/api/insights/media/<media_id>")
def api_insights_media(media_id):
    """Individual post deep dive."""
    tracker = ReplyTracker(DB_PATH)
    data = tracker.get_media_deep_dive(media_id)
    if data.get("is_trial"):
        plateaued_ids = set(tracker.detect_plateaued_trials())
        data["promote"] = media_id in plateaued_ids
        data["dismissed"] = tracker.is_promote_dismissed(media_id)
    tracker.close()

    if not data.get("totals"):
        return jsonify({"status": "no_data"})
    return jsonify({"status": "ok", **data})


@app.route("/api/insights/media/<media_id>/history")
def api_insights_media_history(media_id):
    """Per-reel metric snapshots over time."""
    tracker = ReplyTracker(DB_PATH)
    history = tracker.get_media_history(media_id)
    tracker.close()
    return jsonify({"status": "ok", "data": history})


@app.route("/api/insights/refresh", methods=["POST"])
def api_insights_refresh():
    """Trigger a background re-fetch of all insights data."""
    threading.Thread(target=_fetch_all_insights, daemon=True).start()
    return jsonify({"status": "ok", "message": "Refresh started"})


# --- Settings ---


@app.route("/settings", methods=["GET", "POST"])
def settings():
    config = load_config(resolve=True)

    if request.method == "POST":
        new_token = request.form.get("access_token", "").strip()
        if new_token and new_token != config["instagram"]["access_token"]:
            config["instagram"]["access_token"] = new_token

        new_account_id = request.form.get("account_id", "").strip()
        if new_account_id:
            config["instagram"]["instagram_business_account_id"] = new_account_id

        new_app_id = request.form.get("app_id", "").strip()
        if new_app_id:
            config["instagram"]["app_id"] = new_app_id

        new_app_secret = request.form.get("app_secret", "").strip()
        if new_app_secret:
            config["instagram"]["app_secret"] = new_app_secret

        save_config(config)

        # Propagate credentials to .env + live process env so all subsystems
        # (bot thread, future restarts, scripts that read .env) stay in sync.
        try:
            updated_keys = propagate_credentials(config["instagram"])
            if updated_keys:
                msg = f"Settings saved. Synced to .env: {', '.join(updated_keys)}."
                if bot_running:
                    msg += " Restart the bot to apply credential changes to the running cycle."
                flash(msg, "success")
            else:
                flash("Settings saved.", "success")
        except Exception as e:
            flash(f"Settings saved to config.json, but .env sync failed: {e}", "warning")

        return redirect(url_for("settings"))

    if is_reviewer():
        # Never put secrets in a page a reviewer account can open. "IGAA" keeps
        # the "Connected via Instagram Login" line showing.
        config = json.loads(json.dumps(config))
        connected = str(config["instagram"].get("access_token", "")).startswith("IGAA")
        config["instagram"]["access_token"] = "IGAA" if connected else ""
        config["instagram"]["app_secret"] = ""
    return render_template("settings.html", config=config)


@app.route("/settings/features", methods=["POST"])
def save_features():
    """The DM automation kill switch. Kept in config.json so a change applies to the
    next comment with no restart."""
    config = load_config()
    f = config.setdefault("features", {})
    f["dm_everyone"] = "dm_everyone" in request.form
    save_config(config)
    tracker = ReplyTracker(DB_PATH)
    try:
        tracker.log("SETTINGS", f"DM automation: DMs to everyone {'ON' if f['dm_everyone'] else 'off'} "
                                f"(by {session.get('email') or session.get('username') or 'admin'})")
    finally:
        tracker.close()
    flash("DM automation settings saved. They apply to the next comment.", "success")
    return redirect(url_for("settings"))


# --- Bot Control ---


@app.route("/bot/start", methods=["POST"])
def start_bot():
    if bot_running:
        flash("Bot is already running.", "warning")
        return redirect(url_for("dashboard"))

    dry_run = "dry_run" in request.form
    _start_bot_thread(dry_run=dry_run)

    mode = "dry-run" if dry_run else "live"
    flash(f"Bot started in {mode} mode!", "success")
    return redirect(url_for("dashboard"))


@app.route("/bot/stop", methods=["POST"])
def stop_bot():
    global bot_running
    bot_running = False
    flash("Bot stopped.", "success")
    return redirect(url_for("dashboard"))


@app.route("/api/keywords/pause", methods=["POST"])
def pause_keywords():
    """Toggle keyword replies pause state."""
    tracker = ReplyTracker(DB_PATH)
    currently_paused = tracker.is_keywords_paused()
    tracker.set_keywords_paused(not currently_paused)
    tracker.close()
    return jsonify({"paused": not currently_paused})


# --- API Explorer ---

@app.route("/api/explorer")
def api_explorer():
    """API Explorer — run preset queries to verify permissions and debug."""
    query = request.args.get("query", "account")
    api = InstagramAPI(CONFIG_PATH)

    try:
        if query == "account":
            result = {
                "request": {"method": "GET", "url": f"{api.api_base}/{api.account_id}?fields=id,username,name,followers_count,media_count"},
                "response": api.get_account_info(),
            }
        elif query == "media":
            data = api.get_media(limit=5)
            result = {
                "request": {"method": "GET", "url": f"{api.api_base}/{api.account_id}/media?fields=id,media_product_type,timestamp&limit=5"},
                "response": {"count": len(data.get("data", [])), "media": [
                    {"id": m["id"], "type": m.get("media_product_type"), "timestamp": m.get("timestamp", "")[:10]}
                    for m in data.get("data", [])
                ]},
            }
        elif query == "comments":
            data = api.get_media(limit=10)
            mid = None
            for m in data.get("data", []):
                if m.get("comments_count", 0) > 0:
                    mid = m["id"]
                    break
            if mid:
                comments = api.get_comments(mid, limit=5)
                result = {
                    "request": {"method": "GET", "url": f"{api.api_base}/{mid}/comments?fields=id,text,timestamp,from,parent_id&limit=5"},
                    "response": {"media_id": mid, "count": len(comments), "comments": [
                        {"username": c.get("username"), "text": c.get("text", "")[:50]}
                        for c in comments[:5]
                    ]},
                }
            else:
                result = {"error": "No media with comments found"}
        elif query == "webhooks_recent":
            # Show last 10 webhook events from the debug log
            import os as _os
            log_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "webhook_debug.log")
            events = []
            if _os.path.exists(log_path):
                with open(log_path, "r") as f:
                    lines = f.readlines()[-10:]
                for line in lines:
                    parts = line.strip().split(" | ", 1)
                    if len(parts) == 2:
                        import json as _j
                        try:
                            payload = _j.loads(parts[1])
                            # Summarize the event
                            for entry in payload.get("entry", []):
                                if "messaging" in entry:
                                    for msg in entry["messaging"]:
                                        sender = msg.get("sender", {}).get("id", "")[:10]
                                        text = msg.get("message", {}).get("text", "")[:40]
                                        qr = msg.get("message", {}).get("quick_reply", {}).get("payload", "")
                                        is_echo = msg.get("message", {}).get("is_echo", False)
                                        if is_echo:
                                            events.append({"time": parts[0][:19], "type": "dm_echo", "text": text})
                                        elif qr:
                                            events.append({"time": parts[0][:19], "type": "quick_reply", "payload": qr, "sender": sender})
                                        elif msg.get("read"):
                                            events.append({"time": parts[0][:19], "type": "read_receipt", "sender": sender})
                                        elif text:
                                            events.append({"time": parts[0][:19], "type": "dm_received", "text": text, "sender": sender})
                                if "changes" in entry:
                                    for change in entry["changes"]:
                                        val = change.get("value", {})
                                        field = change.get("field", "")
                                        if field == "comments":
                                            events.append({
                                                "time": parts[0][:19],
                                                "type": "comment",
                                                "username": val.get("from", {}).get("username", ""),
                                                "text": val.get("text", "")[:40],
                                                "media_id": val.get("media", {}).get("id", ""),
                                            })
                        except Exception:
                            pass
            result = {"events": events[-10:]}
        elif query == "insights":
            import time as _t
            now = int(_t.time())
            result = {
                "request": {"method": "GET", "url": f"{api.api_base}/{api.account_id}/insights?metric=reach&period=day&since={now-172800}&until={now}"},
                "response": api.get_daily_reach(now - 172800, now),
            }
        elif query == "demographics":
            result = {
                "request": {"method": "GET", "url": f"{api.api_base}/{api.account_id}/insights?metric=follower_demographics&period=lifetime&breakdown=country"},
                "response": api.get_follower_demographics("country"),
            }
        elif query == "token":
            result = {
                "request": {"method": "GET", "url": "https://graph.instagram.com/refresh_access_token?grant_type=ig_refresh_token&access_token=IGAA...***"},
                "response": api.verify_token(),
            }
        elif query == "webhooks":
            resp = requests.get(
                f"{api.api_base}/{api.account_id}/subscribed_apps",
                params={"access_token": api.access_token},
                timeout=15,
            )
            result = {
                "request": {"method": "GET", "url": f"{api.api_base}/{api.account_id}/subscribed_apps"},
                "response": resp.json(),
            }
        elif query == "test_all":
            results = {}
            # 1. Basic (account info)
            try:
                info = api.get_account_info()
                results["instagram_business_basic"] = {"status": "ok", "detail": f"@{info.get('username')} — {info.get('followers_count')} followers"}
            except Exception as e:
                results["instagram_business_basic"] = {"status": "fail", "detail": str(e)[:60]}
            # 2. Comments
            try:
                data = api.get_media(limit=1)
                mid = data["data"][0]["id"]
                comments = api.get_comments(mid, limit=1)
                results["instagram_business_manage_comments"] = {"status": "ok", "detail": f"{len(comments)} comments on latest media"}
            except Exception as e:
                results["instagram_business_manage_comments"] = {"status": "fail", "detail": str(e)[:60]}
            # 3. Insights
            try:
                import time as _t
                now = int(_t.time())
                api.get_daily_reach(now - 86400, now)
                results["instagram_business_manage_insights"] = {"status": "ok", "detail": "Reach data returned"}
            except Exception as e:
                results["instagram_business_manage_insights"] = {"status": "fail", "detail": str(e)[:60]}
            # 4. Messages (check webhook subscription as proxy)
            try:
                resp = requests.get(
                    f"{api.api_base}/{api.account_id}/subscribed_apps",
                    params={"access_token": api.access_token},
                    timeout=15,
                )
                if resp.status_code == 200:
                    results["instagram_business_manage_messages"] = {"status": "ok", "detail": "Webhook subscription active"}
                else:
                    results["instagram_business_manage_messages"] = {"status": "fail", "detail": resp.json().get("error", {}).get("message", "")[:60]}
            except Exception as e:
                results["instagram_business_manage_messages"] = {"status": "fail", "detail": str(e)[:60]}
            result = {"results": results}
        else:
            result = {"error": f"Unknown query: {query}"}
    except Exception as e:
        result = {"error": str(e)}

    return jsonify(result)


# --- Meta Callbacks (Deauthorize + Data Deletion) ---

@app.route("/meta/deauthorize", methods=["POST"])
def meta_deauthorize():
    """Meta calls this when a user deauthorizes the app. Just acknowledge."""
    return jsonify({"status": "ok"}), 200


def _meta_app_secrets():
    """Secrets Meta may sign callbacks with: the Instagram app secret, and
    optionally the Facebook app's own secret (META_APP_SECRET) if it differs."""
    return [s for s in (os.environ.get("IG_APP_SECRET", "").strip(),
                        os.environ.get("META_APP_SECRET", "").strip()) if s]


@app.route("/meta/data-deletion", methods=["POST"])
def meta_data_deletion():
    """Meta's data deletion callback. Verifies the signed_request, erases what can
    be tied to the user ID (see deletion_requests.handle_meta_request) and returns
    {url, confirmation_code}; the url shows the request's status."""
    payload = deletions.parse_signed_request(request.form.get("signed_request", ""),
                                             _meta_app_secrets())
    if not payload or not payload.get("user_id"):
        print(f"[META_DELETION] Rejected: bad or unsigned signed_request from {request.remote_addr}")
        return jsonify({"error": "invalid signed_request"}), 400
    try:
        with WEBHOOK_LOG_LOCK:
            result = deletions.handle_meta_request(payload["user_id"],
                                                   webhook_log_path=WEBHOOK_DEBUG_LOG,
                                                   db_path=DB_PATH)
    except ValueError:
        return jsonify({"error": "invalid user_id"}), 400
    tracker = ReplyTracker(DB_PATH)
    try:
        tracker.log("DELETION", f"Meta data deletion request {result['reference']} completed "
                                f"({result['summary']})")
    finally:
        tracker.close()
    base = (os.environ.get("BOT_PUBLIC_URL") or request.host_url).rstrip("/")
    return jsonify({
        "url": f"{base}/meta/deletion-status/{result['reference']}",
        "confirmation_code": result["reference"],
    }), 200


_DELETION_STATUS_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Data deletion status</title>
<style>
 body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#faf7f5;color:#2d2a32;margin:0;padding:48px 16px}
 main{max-width:520px;margin:0 auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 1px 4px rgba(0,0,0,.08)}
 h1{font-size:22px;margin:0 0 16px} dt{color:#6b6470;font-size:14px;margin-top:12px} dd{margin:2px 0 0;font-size:16px}
 p{line-height:1.5} a{color:#7a4fa3}
</style></head><body><main>
<h1>Data deletion request</h1>
{% if req %}
<dl>
 <dt>Confirmation code</dt><dd><code>{{ req.reference }}</code></dd>
 <dt>Received</dt><dd>{{ req.requested_at[:10] }}</dd>
 <dt>Status</dt><dd>{{ status_text }}</dd>
 {% if req.decided_at %}<dt>Completed</dt><dd>{{ req.decided_at[:10] }}</dd>{% endif %}
</dl>
{% else %}
<p>We couldn't find a request with this confirmation code.</p>
{% endif %}
{% if privacy_url or contact_email %}<p>Questions?
{% if privacy_url %}See our <a href="{{ privacy_url }}">privacy policy</a>{% endif %}
{% if contact_email %}{% if privacy_url %}or {% endif %}email <a href="mailto:{{ contact_email }}">{{ contact_email }}</a>{% endif %}.</p>{% endif %}
</main></body></html>"""

_DELETION_STATUS_TEXT = {
    "pending": "Received, being processed",
    "completed": "Completed: your data has been deleted",
    "auto_completed": "Completed: your data has been deleted",
    "rejected": "Closed without deletion (no matching data, or the request couldn't be verified)",
}


@app.route("/meta/deletion-status/<reference>")
def meta_deletion_status(reference):
    """Public status page for a deletion request (the url returned to Meta)."""
    from flask import render_template_string
    req = deletions.get_status(reference, db_path=DB_PATH)
    html = render_template_string(_DELETION_STATUS_PAGE, req=req,
                                  status_text=_DELETION_STATUS_TEXT.get((req or {}).get("status"), ""),
                                  privacy_url=os.environ.get("PRIVACY_POLICY_URL", ""),
                                  contact_email=os.environ.get("CONTACT_EMAIL", ""))
    return html, (200 if req else 404)


# --- OAuth (Instagram Login) ---

_DELETION_FORM_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Request data deletion</title>
<style>
 body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#faf7f5;color:#2d2a32;margin:0;padding:48px 16px}
 main{max-width:520px;margin:0 auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 1px 4px rgba(0,0,0,.08)}
 h1{font-size:22px;margin:0 0 16px} p{line-height:1.5} label{display:block;margin:14px 0 4px;font-size:14px}
 input,textarea{width:100%;box-sizing:border-box;padding:10px;border:1px solid #ddd;border-radius:8px;font:inherit}
 button{margin-top:18px;padding:10px 18px;border:0;border-radius:8px;background:#7a4fa3;color:#fff;font:inherit;cursor:pointer}
 a{color:#7a4fa3}
</style></head><body><main>
<h1>Request deletion of your data</h1>
{% if reference %}
<p>Thank you. Your request has been received. Confirmation code: <code>{{ reference }}</code></p>
<p>Matching data (comments this account replied to and mentions of your username in its logs)
is deleted within 48 hours. Keep the code if you want to ask us about this request.</p>
{% elif error %}
<p>{{ error }}</p>
{% else %}
<p>This account uses an automated assistant that replies to Instagram comments and messages.
Enter your Instagram username to have the data it stored about you deleted.</p>
<form method="post">
 <label>Instagram username<input name="username" required maxlength="60" placeholder="@yourname"></label>
 <label>Email (optional, only to contact you about this request)<input name="email" type="email" maxlength="200"></label>
 <label>Anything else we should know (optional)<textarea name="details" rows="3" maxlength="1000"></textarea></label>
 <button type="submit">Request deletion</button>
</form>
{% endif %}
</main></body></html>"""

_deletion_form_hits = {}


@app.route("/data-deletion", methods=["GET", "POST"])
def data_deletion_form():
    """Public data deletion request form (use its URL as the "Data deletion
    instructions URL" in the Meta app, or link it from your privacy policy).
    Requests from people with no stored data are dropped silently, with the same
    answer, so the form can't be used to probe who is in the database."""
    from flask import render_template_string
    if request.method == "GET":
        return render_template_string(_DELETION_FORM_PAGE)
    ip = request.headers.get("X-Real-IP", request.remote_addr or "")
    now = _time.time()
    hits = [t for t in _deletion_form_hits.get(ip, []) if now - t < 3600]
    if len(hits) >= 5:
        return render_template_string(_DELETION_FORM_PAGE, error="Too many requests. Please try again later."), 429
    _deletion_form_hits[ip] = hits + [now]
    username = request.form.get("username", "").strip()[:60]
    if not username:
        return render_template_string(_DELETION_FORM_PAGE, error="Please enter your Instagram username."), 400
    result = deletions.submit_request(username, request.form.get("email", "")[:200],
                                      request.form.get("details", "")[:1000], db_path=DB_PATH)
    tracker = ReplyTracker(DB_PATH)
    try:
        tracker.log("DELETION", f"Deletion request {result['reference']} "
                                f"{'queued' if result['stored'] else 'dropped (no matching data)'}")
    finally:
        tracker.close()
    # The same answer whether or not anything matched (no status link: that would tell)
    return render_template_string(_DELETION_FORM_PAGE, reference=result["reference"])


def _instagram_app_credentials():
    """The Instagram app ID and secret, with ${ENV_VAR} placeholders resolved.
    An unset placeholder counts as empty."""
    ig = load_config(resolve=True).get("instagram", {})
    clean = lambda v: "" if not isinstance(v, str) or v.startswith("${") else v.strip()
    return clean(ig.get("app_id", "")), clean(ig.get("app_secret", ""))


IG_OAUTH_SCOPES = "instagram_business_basic,instagram_business_manage_messages,instagram_business_manage_comments,instagram_business_manage_insights"


@app.route("/auth/instagram")
def auth_instagram():
    """Redirect to Instagram OAuth authorization page."""
    app_id, _ = _instagram_app_credentials()
    if not app_id:
        flash("Set IG_APP_ID and IG_APP_SECRET in .env (or the App ID/Secret under Settings → Advanced) first.", "error")
        return redirect(url_for("settings"))

    redirect_uri = request.host_url.rstrip("/") + url_for("auth_instagram_callback")
    # A one-time value the callback must get back, so only a sign-in started
    # from this dashboard session can finish there.
    import secrets as _secrets
    state = _secrets.token_urlsafe(24)
    session["ig_oauth_state"] = state
    oauth_url = (
        f"https://www.instagram.com/oauth/authorize"
        f"?client_id={app_id}"
        f"&redirect_uri={redirect_uri}"
        f"&scope={IG_OAUTH_SCOPES}"
        f"&response_type=code"
        f"&state={state}"
    )
    return redirect(oauth_url)


@app.route("/auth/instagram/callback")
def auth_instagram_callback():
    """Handle Instagram OAuth callback — exchange code for token."""
    code = request.args.get("code")
    error = request.args.get("error")

    if error:
        flash(f"Instagram login denied: {request.args.get('error_description', error)}", "error")
        return redirect(url_for("settings"))

    if not code:
        flash("No authorization code received.", "error")
        return redirect(url_for("settings"))

    # This path is public (Instagram redirects the browser here), so it guards
    # itself: the sign-in must have been started by a logged-in dashboard user
    # in this browser, and a reviewer account can look at Instagram's
    # permission screen but never change which account the bot uses.
    expected_state = session.pop("ig_oauth_state", None)
    if AUTH_USERS and not session.get("logged_in"):
        return redirect(url_for("login", next=url_for("settings")))
    if is_reviewer():
        flash("Instagram returned successfully. This is a read-only review account, "
              "so the connected account was left unchanged.", "warning")
        return redirect(url_for("settings"))
    if not expected_state or not hmac.compare_digest(expected_state, request.args.get("state", "")):
        flash("Instagram connection was not started from this page. Click "
              "Connect Instagram Account and try again.", "error")
        return redirect(url_for("settings"))

    config = load_config()
    app_id, app_secret = _instagram_app_credentials()
    redirect_uri = request.host_url.rstrip("/") + url_for("auth_instagram_callback")

    try:
        # Exchange code for short-lived token
        resp = requests.post(
            "https://api.instagram.com/oauth/access_token",
            data={
                "client_id": app_id,
                "client_secret": app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": code,
            },
            timeout=30,
        )
        resp.raise_for_status()
        result = resp.json()
        short_token = result["access_token"]
        user_id = result.get("user_id", "")

        # Only the account the bot already serves may reconnect. Without this,
        # anyone finishing the sign-in with another Instagram account would
        # repoint the live bot at it. (Checked before the exchange below,
        # which saves the token.)
        current_id = str(_resolve(config["instagram"].get("instagram_business_account_id", "")) or "")
        if current_id and not current_id.startswith("${"):
            ids = {str(user_id)}
            try:
                me = requests.get("https://graph.instagram.com/me",
                                  params={"fields": "id,user_id,username", "access_token": short_token},
                                  timeout=30).json()
                ids |= {str(me.get("id", "")), str(me.get("user_id", ""))}
            except Exception:
                me = {}
            if current_id not in ids:
                flash(f"That Instagram account (@{me.get('username', 'unknown')}) is not the one "
                      "this bot is connected to, so nothing was changed. To switch accounts on "
                      "purpose, clear the Account ID under Advanced first.", "error")
                return redirect(url_for("settings"))

        # Exchange for long-lived token (60 days)
        api = InstagramAPI(CONFIG_PATH)
        long_token = api.exchange_for_long_lived_token(short_token)

        # Update config with new token and account ID
        config["instagram"]["access_token"] = long_token
        _now = datetime.now(timezone.utc)
        config["instagram"]["token_refreshed_at"] = _now.isoformat()
        config["instagram"]["token_expires_at"] = (_now + timedelta(days=60)).isoformat()
        if user_id:
            config["instagram"]["instagram_business_account_id"] = str(user_id)
        save_config(config)
        propagate_credentials(config["instagram"])

        flash(
            f"Instagram connected! Account ID: {user_id}. "
            f"Long-lived token saved (60 days, auto-refreshable).",
            "success",
        )
    except Exception as e:
        flash(f"Instagram connection failed: {e}", "error")

    return redirect(url_for("settings"))


# --- API Endpoints ---


@app.route("/api/reels")
def api_reels():
    """JSON endpoint — all reads from cache. Instant."""
    offset = int(request.args.get("cursor", "0") or "0")
    search = request.args.get("search", "").strip().lower()
    media_type = request.args.get("type", "").strip()
    sort = request.args.get("sort", "desc").strip()
    config = load_config()
    reel_configs = config.get("reel_configs", {})

    tracker = ReplyTracker(DB_PATH)
    detected_map = tracker.get_detected_cta_map()

    plateaued_ids = set(tracker.detect_plateaued_trials())

    if search or media_type:
        if media_type == "enabled":
            cached = tracker.get_cached_media(search=search or None, sort=sort)
            items = [_format_cached_media(m, reel_configs, detected_map) for m in cached
                     if reel_configs.get(m["media_id"], {}).get("enabled")
                     or any(c.get("override") != "disabled" for c in detected_map.get(m["media_id"], []))]
        elif media_type == "auto":
            cached = tracker.get_cached_media(search=search or None, sort=sort)
            items = [_format_cached_media(m, reel_configs, detected_map) for m in cached
                     if detected_map.get(m["media_id"])]
        else:
            cached = tracker.get_cached_media(media_type=media_type or None, search=search or None, sort=sort)
            items = [_format_cached_media(m, reel_configs, detected_map) for m in cached]
        for r in items:
            r["promote"] = r.get("is_trial", False) and r["id"] in plateaued_ids
        tracker.close()
        return jsonify({"reels": items, "next_cursor": None})
    else:
        cached = tracker.get_cached_media(sort=sort)
        page = cached[offset:offset + 50]
        items = [_format_cached_media(m, reel_configs, detected_map) for m in page]
        for r in items:
            r["promote"] = r.get("is_trial", False) and r["id"] in plateaued_ids
        has_more = offset + 50 < len(cached)
        tracker.close()
        return jsonify({"reels": items, "next_cursor": str(offset + 50) if has_more else None})


@app.route("/api/sync", methods=["POST"])
def sync_media():
    """Refresh the media cache from Instagram API."""
    tracker = ReplyTracker(DB_PATH)
    try:
        api = InstagramAPI(CONFIG_PATH)
        result = api.get_media(limit=0)
        tracker.cache_media(result["data"], full_sync=True)
        info = tracker.get_cache_info()
        tracker.close()
        return jsonify({"status": "ok", "count": info["count"], "last_sync": info["last_sync"]})
    except Exception as e:
        tracker.close()
        return jsonify({"status": "error", "message": str(e)}), 400


@app.route("/api/dashboard")
def api_dashboard():
    """Live dashboard data for auto-refresh polling."""
    tracker = ReplyTracker(DB_PATH)
    stats = _stats_for_viewer(tracker.get_stats())

    def _fetch(query, params=()):
        cursor = tracker.conn.execute(query, params)
        results = []
        for r in cursor.fetchall():
            permalink = r[7]
            if permalink:
                shortcode = permalink.rstrip("/").split("/")[-1]
                if "/reel/" in permalink:
                    permalink = f"https://www.instagram.com/reel/{shortcode}/"
                else:
                    permalink = f"https://www.instagram.com/p/{shortcode}/"
            results.append({
                "comment_id": r[0], "username": r[1], "comment": r[2],
                "reply": r[3], "keyword": r[4], "time": _to_local(r[5]),
                "media_id": r[6], "permalink": permalink, "dm_done": r[9],
            })
        return results

    base_query = (
        "SELECT rc.comment_id, rc.username, rc.comment_text, rc.reply_text, rc.matched_keyword, rc.replied_at, rc.media_id, "
        "COALESCE(mc.permalink, '') as permalink, "
        "COALESCE(mc.is_shared_to_feed, 1) as is_shared, "
        "COALESCE(rc.dm_done, 0) as dm_done "
        "FROM replied_comments rc "
        "LEFT JOIN media_cache mc ON rc.media_id = mc.media_id "
    )
    recent = _fetch(
        base_query + "WHERE rc.matched_keyword NOT IN ('ai_generated', 'ai_friend', 'ai_skip', 'pre-existing', 'moderated', 'mod_skip') "
        + (_reviewer_row_filter() if is_reviewer() else "")
        + "ORDER BY rc.replied_at DESC LIMIT 50"
    )
    recent_ai = _fetch(
        base_query + "WHERE rc.matched_keyword IN ('ai_generated', 'ai_friend') "
        "ORDER BY rc.replied_at DESC LIMIT 50"
    )
    tracker.close()

    config = load_config(resolve=True)
    keyword_variant_count = len(config.get("keyword_replies", []))

    tracker3 = ReplyTracker(DB_PATH)
    auto_count = len(tracker3.get_auto_enabled_media())
    keywords_paused = tracker3.is_keywords_paused()
    tracker3.close()
    reel_configs = config.get("reel_configs", {})
    manual_enabled = sum(1 for c in reel_configs.values() if c.get("enabled"))
    enabled_reels = manual_enabled + auto_count

    try:
        api = InstagramAPI(CONFIG_PATH)
        api_usage = api.get_usage()
    except Exception:
        api_usage = {"call_count": 0, "usage_pct": 0}

    if is_reviewer():
        recent_ai = []   # the review account sees keyword replies only
    return jsonify({
        "stats": stats,
        "recent": recent,
        "recent_ai": recent_ai,
        "bot_running": bot_running,
        "enabled_reels": enabled_reels,
        "keyword_variant_count": keyword_variant_count,
        "api_usage": api_usage,
        "keywords_paused": keywords_paused,
    })


@app.route("/api/cta/scan", methods=["POST"])
def scan_ctas():
    """Run CTA detection on all cached media."""
    tracker = ReplyTracker(DB_PATH)
    count = tracker.run_cta_detection()
    auto = tracker.get_auto_enabled_media()
    tracker.close()
    return jsonify({"status": "ok", "detected": count, "auto_enabled": len(auto)})


@app.route("/api/cta/override", methods=["POST"])
def cta_override():
    """Set override on a detected CTA."""
    data = request.json
    media_id = data.get("media_id")
    keyword = data.get("keyword")
    override = data.get("override")
    tracker = ReplyTracker(DB_PATH)
    tracker.set_cta_override(media_id, keyword, override)
    tracker.close()
    return jsonify({"status": "ok"})


def _backup_settings():
    """rclone settings from .env. Backups are off unless BACKUP_REMOTE is set
    (e.g. "gdrive:IgReplyBot") and rclone plus its config file can be found."""
    import shutil
    app_dir = os.path.dirname(os.path.abspath(__file__)) or "."
    remote = os.environ.get("BACKUP_REMOTE", "").strip().rstrip("/")
    rclone_path = os.environ.get("RCLONE_PATH", "").strip() or shutil.which("rclone") or ""
    rclone_conf = os.environ.get("RCLONE_CONFIG", "").strip() or os.path.join(app_dir, "rclone.conf")
    if not remote:
        return None, "backups are off (BACKUP_REMOTE is not set)"
    if not rclone_path or not os.path.exists(rclone_path):
        return None, "rclone is not installed (or RCLONE_PATH is wrong)"
    if not os.path.exists(rclone_conf):
        return None, f"rclone config not found at {rclone_conf}"
    return {"app_dir": app_dir, "remote": remote, "rclone": rclone_path, "conf": rclone_conf}, ""


def perform_backup() -> dict:
    """Integrity check + upload replies.db/config.json/.env (+ thumbnails) with rclone.
    Shared by the manual 'Backup Now' button and the daily backup daemon.
    The thumbs sync is best-effort and isolated from the critical-file uploads."""
    import sqlite3, tempfile
    cfg, why = _backup_settings()
    if not cfg:
        return {"status": "error", "error": why}
    app_dir, remote = cfg["app_dir"], cfg["remote"]
    rclone_path, rclone_conf = cfg["rclone"], cfg["conf"]
    db_path = os.path.join(app_dir, DB_PATH)

    # Snapshot replies.db via SQLite's Online Backup API instead of uploading the
    # live file directly. The DB is written continuously (every webhook/log line),
    # so a plain file copy can change mid-upload — rclone correctly refuses that
    # ("source file is being updated"). backup() takes a consistent copy, which is
    # integrity-checked before it is uploaded.
    snapshot_path = os.path.join(tempfile.gettempdir(), "igreplybot_backup_snapshot.db")
    try:
        src_conn = sqlite3.connect(db_path)
        dst_conn = sqlite3.connect(snapshot_path)
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.close()
        src_conn.close()
        result = sqlite3.connect(snapshot_path).execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            return {"status": "error", "error": f"DB integrity check failed: {result}"}
    except Exception as e:
        return {"status": "error", "error": f"Snapshot/integrity check error: {e}"}

    uploaded = []
    try:
        r = subprocess.run(
            [rclone_path, "--config", rclone_conf, "-v", "copyto", snapshot_path, f"{remote}/replies.db"],
            capture_output=True, text=True, timeout=600,
        )
        if r.returncode == 0:
            uploaded.append("replies.db")
        else:
            return {"status": "error", "error": f"Upload failed for replies.db: {_rclone_said(r.stderr)}"}
    except subprocess.TimeoutExpired as e:
        return {"status": "error", "error": f"Upload of replies.db timed out after {e.timeout:.0f}s; "
                                            f"rclone said: {_rclone_said(e.stderr)}"}
    except Exception as e:
        return {"status": "error", "error": f"Upload failed for replies.db: {e}"}
    finally:
        try:
            os.remove(snapshot_path)
        except Exception:
            pass

    # config.json/.env are small and rewritten rarely — a plain copy is fine for these
    for filename in ["config.json", ".env"]:
        fpath = os.path.join(app_dir, filename)
        if not os.path.exists(fpath):
            continue
        try:
            r = subprocess.run(
                [rclone_path, "--config", rclone_conf, "copy", fpath, f"{remote}/"],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode == 0:
                uploaded.append(filename)
            else:
                return {"status": "error", "error": f"Upload failed for {filename}: {r.stderr[:200]}"}
        except Exception as e:
            return {"status": "error", "error": f"Upload failed for {filename}: {e}"}

    # Sync thumbs folder — best-effort, non-fatal (thumbnails can be re-fetched from Instagram)
    thumbs_dir = os.path.join(app_dir, "static", "thumbs")
    if os.path.isdir(thumbs_dir):
        try:
            r = subprocess.run(
                [rclone_path, "--config", rclone_conf, "sync", thumbs_dir, f"{remote}/thumbs/"],
                capture_output=True, text=True, timeout=300,
            )
            if r.returncode == 0:
                uploaded.append("thumbs/")
        except Exception:
            pass

    # Dated copies, so damage on the server (a bad edit, deleted rows) can't overwrite
    # the only good copy on the next run. Server-side copies: no extra upload.
    try:
        _backup_keep_history(rclone_path, rclone_conf, remote,
                             [f for f in ("replies.db", "config.json", ".env") if f in uploaded])
        uploaded.append("history/")
    except Exception as e:
        return {"status": "error", "error": f"Dated copies failed: {e}"}
    return {"status": "ok", "files": uploaded}


BACKUP_HISTORY_DAYS = 14


def _rclone_said(stderr) -> str:
    """The last few lines of rclone's stderr (bytes after a timeout, str otherwise),
    which is where the reason is: rate limited, retrying, or just slow."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    return " | ".join(lines[-3:])[-400:] or "(nothing)"


def _rclone(rclone_path, rclone_conf, *args, timeout=300):
    r = subprocess.run([rclone_path, "--config", rclone_conf, *args],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"rclone {args[0]}: {r.stderr.strip()[:200]}")
    return r.stdout


def _backup_keep_history(rclone_path, rclone_conf, remote, names):
    """Copy today's uploads to <remote>/history/<name>.YYYY-MM-DD and prune copies
    older than BACKUP_HISTORY_DAYS, by the date in the name."""
    today = datetime.now(timezone.utc).date()
    for name in names:
        _rclone(rclone_path, rclone_conf, "copyto", f"{remote}/{name}",
                f"{remote}/history/{name}.{today.isoformat()}")
    cutoff = today - timedelta(days=BACKUP_HISTORY_DAYS)
    for line in _rclone(rclone_path, rclone_conf, "lsf", f"{remote}/history/").splitlines():
        try:
            day = datetime.strptime(line.rsplit(".", 1)[-1], "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < cutoff:
            _rclone(rclone_path, rclone_conf, "deletefile", f"{remote}/history/{line}")


BACKUP_MAX_AGE_HOURS = 26
# A single slow or failed check (remote rate limits) says nothing about the backup
# itself, so "couldn't check" only alerts after this many runs in a row (~a day).
BACKUP_CHECK_TRIES = 3
BACKUP_CHECK_FAILS_BEFORE_ALERT = 4
_backup_check_fails = 0


def check_backups_fresh() -> bool:
    """Alert if the remote copy of replies.db is older than BACKUP_MAX_AGE_HOURS,
    i.e. the daily job stopped without failing loudly. Returns True if stale."""
    global _backup_check_fails
    import time as _t
    cfg, _ = _backup_settings()
    if not cfg:
        return False
    now = datetime.now(timezone.utc)
    try:
        for attempt in range(BACKUP_CHECK_TRIES):
            try:
                info = json.loads(_rclone(cfg["rclone"], cfg["conf"], "lsjson",
                                          f"{cfg['remote']}/replies.db", timeout=180))
                break
            except Exception:
                if attempt == BACKUP_CHECK_TRIES - 1:
                    raise
                _t.sleep(120)
        when = datetime.fromisoformat(info[0]["ModTime"][:19]).replace(tzinfo=timezone.utc)
        _backup_check_fails = 0
        hours = (now - when).total_seconds() / 3600
        if hours <= BACKUP_MAX_AGE_HOURS:
            return False
        detail = f"The remote copy of replies.db is {hours:.0f} hours old."
    except Exception as e:
        _backup_check_fails += 1
        print(f"  [backup_watch] couldn't check ({_backup_check_fails} in a row): {str(e)[:150]}")
        if _backup_check_fails < BACKUP_CHECK_FAILS_BEFORE_ALERT:
            return False
        detail = f"Couldn't check the remote backup for about a day: {str(e)[:150]}"
    _alert("⚠️ Backup stopped", detail, key=f"backup-stale-{now.date().isoformat()}")
    return True


def _backup_watch_daemon(interval_hours: int = 6):
    """Background daemon: alert if the remote backup has gone stale."""
    import time as _t
    _t.sleep(15 * 60)
    while True:
        try:
            check_backups_fresh()
        except Exception as e:
            print(f"  [backup_watch] error (non-fatal): {e}")
        _t.sleep(interval_hours * 3600)


@app.route("/api/backup", methods=["POST"])
def api_backup():
    """Manual backup trigger — integrity check + upload via rclone."""
    result = perform_backup()
    tracker = ReplyTracker(DB_PATH)
    if result["status"] == "ok":
        tracker.log("BACKUP", f"Manual backup: {', '.join(result['files'])}")
    else:
        tracker.log("BACKUP_FAIL", f"Manual backup failed: {result['error']}")
    tracker.close()
    return jsonify(result), (200 if result["status"] == "ok" else 400)


@app.route("/api/replies")
def api_replies():
    """Paginated replies for infinite scroll on dashboard."""
    tab = request.args.get("tab", "keyword")
    offset = int(request.args.get("offset", 0))
    limit = int(request.args.get("limit", 50))
    keyword = request.args.get("keyword", "").strip()
    exclude_keyword = request.args.get("exclude_keyword", "").strip()
    hide_dmd = request.args.get("hide_dmd", "") == "1"
    if is_reviewer():
        tab = "keyword"   # the review account sees keyword replies only

    tracker = ReplyTracker(DB_PATH)

    base_query = (
        "SELECT rc.comment_id, rc.username, rc.comment_text, rc.reply_text, rc.matched_keyword, rc.replied_at, rc.media_id, "
        "COALESCE(mc.permalink, '') as permalink, "
        "COALESCE(mc.is_shared_to_feed, 1) as is_shared, "
        "COALESCE(rc.dm_done, 0) as dm_done "
        "FROM replied_comments rc "
        "LEFT JOIN media_cache mc ON rc.media_id = mc.media_id "
    )

    if tab == "ai":
        where = "WHERE rc.matched_keyword IN ('ai_generated', 'ai_friend') "
    elif tab == "moderated":
        where = "WHERE rc.matched_keyword IN ('moderated', 'mod_skip', 'ai_skip') "
    else:
        where = "WHERE rc.matched_keyword NOT IN ('ai_generated', 'ai_friend', 'ai_skip', 'pre-existing', 'moderated', 'mod_skip') "
    if is_reviewer():
        where += _reviewer_row_filter()

    params = []
    if keyword:
        where += "AND LOWER(rc.matched_keyword) = LOWER(?) "
        params.append(keyword)
    elif exclude_keyword:
        where += "AND LOWER(rc.matched_keyword) != LOWER(?) "
        params.append(exclude_keyword)
    if hide_dmd:
        where += "AND COALESCE(rc.dm_done, 0) = 0 "

    count = tracker.conn.execute(
        f"SELECT COUNT(*) FROM replied_comments rc {where}", params
    ).fetchone()[0]

    cursor = tracker.conn.execute(
        base_query + where + "ORDER BY rc.replied_at DESC LIMIT ? OFFSET ?",
        params + [limit, offset],
    )
    results = []
    for r in cursor.fetchall():
        permalink = r[7]
        if permalink:
            shortcode = permalink.rstrip("/").split("/")[-1]
            if "/reel/" in permalink:
                permalink = f"https://www.instagram.com/reel/{shortcode}/"
            else:
                permalink = f"https://www.instagram.com/p/{shortcode}/"
        results.append({
            "comment_id": r[0], "username": r[1], "comment": r[2],
            "reply": r[3], "keyword": r[4], "time": _to_local(r[5]),
            "media_id": r[6], "permalink": permalink, "dm_done": r[9],
        })

    tracker.close()
    return jsonify({
        "replies": results,
        "total": count,
        "has_more": offset + len(results) < count,
    })


@app.route("/api/keywords/list")
def api_keywords_list():
    """Return all keywords sorted by most recent use, excluding mod/system entries."""
    tracker = ReplyTracker(DB_PATH)
    cursor = tracker.conn.execute(
        "SELECT matched_keyword, MAX(replied_at) as last_used "
        "FROM replied_comments "
        "WHERE matched_keyword NOT IN ('ai_generated', 'ai_friend', 'ai_skip', 'pre-existing', 'moderated', 'mod_skip', 'managed_keyword') "
        "GROUP BY matched_keyword "
        "ORDER BY last_used DESC"
    )
    keywords = [row[0] for row in cursor.fetchall()]
    tracker.close()
    return jsonify({"keywords": keywords})


@app.route("/api/mark-done/<comment_id>", methods=["POST"])
def mark_done(comment_id):
    tracker = ReplyTracker(DB_PATH)
    tracker.mark_dm_done(comment_id)
    tracker.close()
    return jsonify({"status": "ok"})


@app.route("/api/comments/<comment_id>/delete", methods=["POST"])
def delete_comment_from_dashboard(comment_id):
    """Delete a commenter's comment on Instagram from its Dashboard card. The
    row is kept and re-tagged 'moderated', so it moves to the Moderated tab."""
    if not re.fullmatch(r"[0-9_]{5,40}", comment_id):
        return jsonify({"status": "error", "message": "Bad comment id"}), 400
    try:
        ok = InstagramAPI(CONFIG_PATH).delete_comment(comment_id)
    except Exception as e:
        return jsonify({"status": "error", "message": f"Instagram error: {e}"}), 502
    if not ok:
        return jsonify({"status": "error",
                        "message": "Instagram refused the delete (the comment may already be gone)."}), 502
    tracker = ReplyTracker(DB_PATH)
    try:
        row = tracker.conn.execute(
            "SELECT username, media_id FROM replied_comments WHERE comment_id = ?", (comment_id,)).fetchone()
        tracker.conn.execute(
            "UPDATE replied_comments SET matched_keyword = 'moderated', reply_text = ? WHERE comment_id = ?",
            (f"Deleted from the dashboard by {session.get('email') or session.get('username') or 'admin'}", comment_id))
        tracker.conn.commit()
        tracker.log("MODERATED", f"Deleted comment by @{row[0] if row else '?'} from the dashboard",
                    media_id=row[1] if row else "")
    finally:
        tracker.close()
    return jsonify({"status": "ok"})


@app.route("/api/mark-undone/<comment_id>", methods=["POST"])
def mark_undone(comment_id):
    tracker = ReplyTracker(DB_PATH)
    tracker.conn.execute("UPDATE replied_comments SET dm_done = 0 WHERE comment_id = ?", (comment_id,))
    tracker.conn.commit()
    tracker.close()
    return jsonify({"status": "ok"})


@app.route("/test-connection")
def test_connection():
    try:
        api = InstagramAPI(CONFIG_PATH)
        info = api.get_account_info()
        return jsonify({"status": "ok", "account": info})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


@app.route("/test-match", methods=["POST"])
def test_match():
    comment = request.form.get("comment", "")
    media_id = request.form.get("media_id", "")
    engine = ReplyEngine(CONFIG_PATH, DB_PATH)
    reply, keyword = engine.match_comment(comment, media_id=media_id or None)
    if reply:
        return jsonify({"match": True, "keyword": keyword, "reply": reply})
    return jsonify({"match": False})


# --- Webhooks (Instagram DM flow) ---

# Any secret string you choose; type the same value into the Meta app's webhook setup.
WEBHOOK_VERIFY_TOKEN = os.environ.get("WEBHOOK_VERIFY_TOKEN", "")


@app.route("/webhooks/instagram", methods=["GET"])
def webhook_verify():
    """Meta webhook verification (hub.challenge handshake)."""
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode == "subscribe" and WEBHOOK_VERIFY_TOKEN and token == WEBHOOK_VERIFY_TOKEN:
        print(f"  [WEBHOOK] Verified successfully")
        return challenge, 200
    return "Forbidden", 403


_webhook_sig_seen_ok = threading.Event()


def _webhook_signature_ok(raw_body: bytes, header: str) -> bool:
    """Meta signs each webhook: X-Hub-Signature-256 = "sha256=" + HMAC-SHA256 of
    the raw body with the app secret. True if it matches IG_APP_SECRET or
    META_APP_SECRET. WEBHOOK_SIGNATURE_MODE=log (default) only prints failures;
    =enforce answers 403. Switch to enforce once journalctl shows real webhooks
    passing ("signature check passed")."""
    if not header.startswith("sha256="):
        return False
    given = header[len("sha256="):].strip().lower()
    for secret in _meta_app_secrets():
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, given):
            return True
    return False


@app.route("/webhooks/instagram", methods=["POST"])
def webhook_receive():
    """Receive Instagram webhooks: comments (instant keyword reply) + DM messages."""
    import dm_flow
    from comment_handler import handle_comment_webhook

    sig_ok = _webhook_signature_ok(request.get_data(), request.headers.get("X-Hub-Signature-256", ""))
    if not sig_ok:
        enforce = os.environ.get("WEBHOOK_SIGNATURE_MODE", "log").strip().lower() == "enforce"
        print(f"  [WEBHOOK] signature check FAILED ({'rejected' if enforce else 'logged only'}), "
              f"header={'present' if request.headers.get('X-Hub-Signature-256') else 'missing'}, "
              f"from {request.headers.get('X-Real-IP', request.remote_addr)}")
        if enforce:
            return "Forbidden", 403
    elif not _webhook_sig_seen_ok.is_set():
        _webhook_sig_seen_ok.set()
        print("  [WEBHOOK] signature check passed (first verified webhook since start)")

    body = request.get_json(silent=True)
    if not body:
        return "OK", 200

    # Debug: log raw payload to file
    import json as _json
    with WEBHOOK_LOG_LOCK, open(WEBHOOK_DEBUG_LOG, "a") as _f:
        _f.write(f"{datetime.now(timezone.utc).isoformat()} | {_json.dumps(body)}\n")

    # Log webhook to DB
    tracker = ReplyTracker(DB_PATH)

    # Process each entry
    for entry in body.get("entry", []):
        # --- DM / messaging events ---
        for messaging_event in entry.get("messaging", []):
            sender_id = messaging_event.get("sender", {}).get("id", "")
            message = messaging_event.get("message", {})
            # An edited message arrives as message_edit with the new text. While a DM
            # conversation is waiting on them, read it like a fresh typed reply
            # (e.g. "I am flowing you" edited to "I am following you").
            edit = messaging_event.get("message_edit") or {}
            if not message and edit.get("text") and dm_flow.get_state(sender_id):
                message = {"mid": edit.get("mid", ""), "text": edit["text"], "edited": True}


            # Skip echoes (our own outbound messages) and read receipts
            if not message or message.get("is_echo"):
                continue

            tracker.log("WEBHOOK", f"DM from {sender_id[:10]}...: \"{message.get('text', '')[:30]}\" payload={message.get('quick_reply', {}).get('payload', '')}",
                        details={"type": "messaging", "sender": sender_id, "message": message})
            dm_flow.handle_webhook_message(sender_id, message)

        # --- Comment events (feed webhooks) ---
        for change in entry.get("changes", []):
            if change.get("field") != "comments":
                continue
            value = change.get("value", {})
            if not value:
                continue

            username = value.get("from", {}).get("username", "")
            comment_text = value.get("text", "")[:40]
            tracker.log("WEBHOOK", f"Comment from @{username}: \"{comment_text}\"",
                        media_id=value.get("media", {}).get("id", ""),
                        details={"type": "comment", "value": value})

            # Create a fresh engine per request (avoids SQLite cross-thread issues)
            engine = ReplyEngine(CONFIG_PATH, DB_PATH)
            try:
                status = handle_comment_webhook(value, engine, db_path=DB_PATH)
            finally:
                engine.tracker.close()

    tracker.close()

    return "OK", 200


@app.route("/api/dm/register-webhooks", methods=["POST"])
@app.route("/api/dm/subscribe-account", methods=["POST"])
def dm_webhook_setup():
    """Admin endpoint to register webhooks / subscribe page."""
    import dm_flow

    if request.path.endswith("register-webhooks"):
        callback_url = (request.get_json(silent=True) or {}).get("callback_url") \
            or request.host_url.rstrip("/") + "/webhooks/instagram"
        result = dm_flow.register_webhooks(callback_url, WEBHOOK_VERIFY_TOKEN)
    else:
        result = dm_flow.subscribe_account()

    return jsonify(result)


# ============================================================
# Data Deletion Requests Admin (Meta App Review compliance)
# ============================================================
@app.route("/api/deletions")
def list_deletion_requests():
    """Return all deletion requests (pending first), JSON."""
    return jsonify({"requests": deletions.list_requests()})


@app.route("/api/deletions/<int:req_id>/approve", methods=["POST"])
def approve_deletion(req_id):
    """Manually approve+execute a pending deletion request."""
    actor = session.get("user", "admin")
    result = deletions.execute_deletion(req_id, decided_by=actor)
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/deletions/<int:req_id>/reject", methods=["POST"])
def reject_deletion(req_id):
    """Reject a pending deletion request without performing any deletion."""
    actor = session.get("user", "admin")
    result = deletions.reject_request(req_id, decided_by=actor)
    return jsonify(result), (200 if result.get("ok") else 400)


def start_background(autostart=True):
    """Schemas, the deletion sweep and (optionally) the bot. Called once per process:
    by __main__ below, or by wsgi.py under gunicorn (which must run a single worker,
    or the bot and background jobs would run twice)."""
    deletions.init_schema()
    deletions.start_sweep_thread()
    for target, name in ((_retention_daemon, "retention_daemon"),
                         (_insights_daemon, "insights_daemon"),
                         (_media_sync_daemon, "media_sync_daemon"),
                         (_backup_daemon, "backup_daemon"),
                         (_backup_watch_daemon, "backup_watch_daemon")):
        threading.Thread(target=target, daemon=True, name=name).start()

    if autostart:
        # Only alongside the bot, so a local test run never renews (or alerts
        # about) whatever token sits in a local config.json.
        threading.Thread(target=_token_refresh_daemon, daemon=True, name="token_refresh_daemon").start()

        # Auto-start bot after a short delay (let the server initialize first)
        def _delayed_start():
            import time
            time.sleep(2)
            _start_bot_thread()
        threading.Thread(target=_delayed_start, daemon=True).start()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--no-autostart", action="store_true", help="Don't auto-start the bot on launch")
    args = parser.parse_args()

    print(f"Starting on http://0.0.0.0:{args.port}")
    start_background(autostart=not args.no_autostart)
    app.run(debug=False, host="0.0.0.0", port=args.port)
