"""
Instagram DM Flow — Comment-to-DM automation with follow-gate.

Flow:
1. User comments keyword on reel → bot replies publicly
2. Bot sends Opening DM with quick-reply button ("Send it to me!")
3. User taps button → 24h window opens
4. Bot checks is_user_follow_business:
   → Following: deliver freebie (matched from DM Scratch Pad by keyword tag)
   → Not following: ask to follow + "Done, I followed!" button
5. Re-check on "Done" tap → deliver or retry (max 2x)
6. Final fallback after 2 failed checks

Uses: /me/messages on graph.instagram.com with IG Login token
Quick-reply taps arrive via webhooks on the `messages` field with quick_reply.payload
"""

import json
import os
import requests
import threading
from datetime import datetime, timedelta, timezone


# --- Config ---

GRAPH_BASE = "https://graph.instagram.com/v25.0"

# Test accounts that get automatic DMs while Settings → "Send DMs to everyone" is off.
# DM_TEST_GSIDS in .env: comma-separated Instagram-scoped user IDs (the "sender.id"
# your webhooks show for that person).
TEST_GSIDS = {g.strip() for g in os.environ.get("DM_TEST_GSIDS", "").split(",") if g.strip()}

# Extra accounts let through the lock by Instagram username: DM_TEST_USERNAMES
# in .env, comma-separated (no @). A username is matched when its keyword comment
# arrives; its GSID is then remembered until the next restart so the button taps
# that follow are handled too.
_allowed_gsids = set()


def _features() -> dict:
    """The "features" block of config.json, read fresh each time so the Settings
    switches take effect without a restart."""
    try:
        with open(os.environ.get("CONFIG_PATH", "config.json"), encoding="utf-8") as f:
            return json.load(f).get("features", {}) or {}
    except Exception:
        return {}


def dm_everyone() -> bool:
    """Settings → DM automation → "Send DMs to everyone"."""
    return bool(_features().get("dm_everyone", False))


def _dm_allowed(gsid: str, username: str = "") -> bool:
    """True if the DM flow may run for this person: everyone when the Settings
    switch is on, otherwise only the test accounts."""
    if dm_everyone() or gsid in TEST_GSIDS or gsid in _allowed_gsids:
        return True
    names = {u.strip().lstrip("@").lower()
             for u in os.environ.get("DM_TEST_USERNAMES", "").split(",") if u.strip()}
    if username and username.lstrip("@").lower() in names:
        _allowed_gsids.add(gsid)
        return True
    return False


def _log_dm(level: str, message: str, details: dict = None):
    """Log DM flow events to bot_logs (thread-safe, own connection)."""
    from tracker import ReplyTracker
    db_path = os.environ.get("DB_PATH", "replies.db")
    tracker = ReplyTracker(db_path)
    tracker.log(level, message, details=details)
    tracker.close()


def _get_token():
    """Load IG Login access token from environment."""
    return os.environ.get("IG_ACCESS_TOKEN", "")


# --- DM Send Helpers ---

def send_dm(recipient_gsid: str, message: dict) -> dict:
    """Send an Instagram DM via IG Login route (/me/messages).
    message can contain: text, quick_replies, attachment, etc.
    """
    token = _get_token()
    if not token:
        return {"error": "Missing IG_ACCESS_TOKEN"}

    payload = {
        "recipient": {"id": recipient_gsid},
        "message": message,
    }

    resp = requests.post(
        f"{GRAPH_BASE}/me/messages",
        params={"access_token": token},
        json=payload,
        timeout=30,
    )
    return resp.json()


def send_text(recipient_gsid: str, text: str) -> dict:
    """Send a plain text DM."""
    return send_dm(recipient_gsid, {"text": text})


def send_quick_replies(recipient_gsid: str, text: str, buttons: list) -> dict:
    """Send a DM with quick-reply buttons.
    buttons: [{"title": "Display text", "payload": "CALLBACK_PAYLOAD"}, ...]
    """
    quick_replies = [
        {"content_type": "text", "title": btn["title"], "payload": btn["payload"]}
        for btn in buttons
    ]
    return send_dm(recipient_gsid, {"text": text, "quick_replies": quick_replies})


# --- Follow Check ---

def check_is_following(user_gsid: str) -> bool:
    """Check if a user follows the business via the User Profile API.
    Requires prior DM consent (user must have messaged us).
    """
    token = _get_token()
    resp = requests.get(
        f"{GRAPH_BASE}/{user_gsid}",
        params={
            "fields": "is_user_follow_business",
            "access_token": token,
        },
        timeout=15,
    )
    if resp.status_code == 200:
        return resp.json().get("is_user_follow_business", False)
    return False


# --- DM Flow State Machine ---

# In-memory state tracking (simple dict, keyed by GSID)
# State per user: {keyword, step, retries, timestamp}
_dm_state = {}
_dm_state_lock = threading.Lock()


# Each person's place in the DM conversation is kept in SQLite (table
# dm_flow_state), so a restart or deploy mid-conversation loses nothing. The
# dict above is only a fallback if the database can't be used. Rows older than
# STATE_MAX_AGE_HOURS are dropped: Instagram's messaging window is 24 hours.
STATE_MAX_AGE_HOURS = 48
_state_table_ready = False


def _state_db():
    import sqlite3
    global _state_table_ready
    conn = sqlite3.connect(os.environ.get("DB_PATH", "replies.db"), timeout=10)
    if not _state_table_ready:
        conn.execute("CREATE TABLE IF NOT EXISTS dm_flow_state ("
                     "gsid TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL)")
        conn.commit()
        _state_table_ready = True
    return conn


def get_state(gsid: str) -> dict:
    try:
        conn = _state_db()
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=STATE_MAX_AGE_HOURS)).isoformat()
            conn.execute("DELETE FROM dm_flow_state WHERE updated_at < ?", (cutoff,))
            conn.commit()
            row = conn.execute("SELECT state FROM dm_flow_state WHERE gsid = ?", (gsid,)).fetchone()
        finally:
            conn.close()
        return json.loads(row[0]) if row else None
    except Exception as e:
        print(f"  [DM_FLOW] state read failed, using memory: {e}")
        with _dm_state_lock:
            return _dm_state.get(gsid)


def set_state(gsid: str, state: dict):
    with _dm_state_lock:
        _dm_state[gsid] = state
    try:
        conn = _state_db()
        try:
            conn.execute("INSERT OR REPLACE INTO dm_flow_state (gsid, state, updated_at) VALUES (?, ?, ?)",
                         (gsid, json.dumps(state), datetime.now(timezone.utc).isoformat()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"  [DM_FLOW] state write failed (kept in memory): {e}")


def clear_state(gsid: str):
    with _dm_state_lock:
        _dm_state.pop(gsid, None)
    try:
        conn = _state_db()
        try:
            conn.execute("DELETE FROM dm_flow_state WHERE gsid = ?", (gsid,))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"  [DM_FLOW] state clear failed: {e}")


# The opening DM and follow-check texts every keyword comment gets. Editable on the
# DM Scratch Pad ("DM conversation texts"), saved in config.json → "dm_texts"; an
# emptied field falls back to these defaults.
OPENING_DEFAULTS = {
    "open_text": "Hey! I've got something special ready for you. Tap below to get it!",
    "open_button": "Send it to me!",
    "follow_text": "One quick thing first — are you following me? I can only send this to followers!",
    "follow_yes": "Yes, I follow!",
    "follow_no": "Not yet",
    "follow_please_text": "No problem! Just follow this account and tap Done when you're ready. I'll be right here!",
    "follow_done": "Done, I followed!",
    "follow_retry_text": "Hmm, I don't see the follow yet! Give it a sec and try again.",
    "follow_retry_button": "Check again",
    "follow_giveup_text": "No worries! Whenever you're ready, just comment the keyword again on any of my posts "
                          "and I'll send it right over.",
    "fallback_text": "Here you go! Check the link in my bio for more.",
}
# Instagram's limits: quick-reply button titles 20 characters, message text 1000
BUTTON_KEYS = ("open_button", "follow_yes", "follow_no", "follow_done", "follow_retry_button")


def opening_texts() -> dict:
    """The DM conversation texts, with defaults for any that aren't set."""
    saved = _config().get("dm_texts", {}) or {}
    return {k: (str(saved.get(k) or "").strip() or v) for k, v in OPENING_DEFAULTS.items()}


def clean_texts(form) -> dict:
    """Texts from the Scratch Pad form, checked against Instagram's limits.
    Raises ValueError with a message for the admin."""
    out = {}
    for key in OPENING_DEFAULTS:
        value = str(form.get(key, "") or "").strip()
        limit = 20 if key in BUTTON_KEYS else 1000
        if len(value) > limit:
            raise ValueError(f"{key.replace('_', ' ')} is longer than {limit} characters")
        if value and value != OPENING_DEFAULTS[key]:
            out[key] = value
    return out


def _config() -> dict:
    try:
        with open(os.environ.get("CONFIG_PATH", "config.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _texts() -> dict:
    return opening_texts()


def initiate_dm_flow(recipient_gsid: str, keyword: str, username: str = "", comment_id: str = ""):
    """Called when bot detects a keyword comment. Sends the Opening DM via Private Reply.

    Uses comment_id as recipient (Private Reply API) which allows one DM
    without a prior messaging window. When the user taps the quick-reply
    button, the 24h messaging window opens for follow-up messages.
    """
    # Only process test users in dev mode
    if not _dm_allowed(recipient_gsid, username):
        return {"skipped": "not a test user"}

    # Store state
    set_state(recipient_gsid, {
        "keyword": keyword,
        "username": username,
        "comment_id": comment_id,
        "step": "opening_sent",
        "retries": 0,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    # Send Opening DM via Private Reply (uses comment_id as recipient)
    token = _get_token()
    if not token:
        return {"error": "Missing IG_ACCESS_TOKEN"}

    t = _texts()
    message = {
        "text": t["open_text"],
        "quick_replies": [
            {"content_type": "text", "title": t["open_button"], "payload": "OPTIN_YES"},
        ],
    }

    # Use comment_id as recipient (Private Reply) if available, else fall back to GSID
    if comment_id:
        payload = {
            "recipient": {"comment_id": comment_id},
            "message": message,
        }
    else:
        payload = {
            "recipient": {"id": recipient_gsid},
            "message": message,
        }

    resp = requests.post(
        f"{GRAPH_BASE}/me/messages",
        params={"access_token": token},
        json=payload,
        timeout=30,
    )
    return resp.json()


def handle_webhook_message(sender_gsid: str, message: dict):
    """Process an incoming message/quick-reply tap from a user.
    Called by the webhook handler in web_app.py.
    """
    # Only process test users in dev mode
    if not _dm_allowed(sender_gsid):
        return

    quick_reply = message.get("quick_reply", {})
    payload = quick_reply.get("payload", "")

    state = get_state(sender_gsid)

    if payload == "OPTIN_YES":
        # User opted in — ask follow question
        _handle_optin(sender_gsid)

    elif payload == "FOLLOW_YES":
        # User claims they follow — verify
        _handle_follow_check(sender_gsid)

    elif payload == "FOLLOW_NO":
        # User says they don't follow — ask them to follow
        _handle_not_following(sender_gsid)

    elif payload == "FOLLOW_DONE":
        # User claims they just followed — re-check
        _handle_follow_check(sender_gsid)

    elif state and not payload and message.get("text"):
        # Typed instead of tapping a button ("Yes", "send me pls"): understood only while
        # this person is mid-conversation, and only when the reply clearly answers the
        # question. Anything else is left for a human to answer.
        answer = typed_answer(state.get("step", ""), message["text"])
        if answer:
            _log_dm("DM_FLOW", f"Typed reply from {sender_gsid[:10]}... taken as {answer} "
                               f"(step {state.get('step')}): \"{message['text'][:40]}\"")
            handle_webhook_message(sender_gsid, {"quick_reply": {"payload": answer}})

    # No active flow and no recognized payload: ignore


# Typed replies the conversation understands. A reply counts only if every word is in
# these lists (so "yes but what is it?" or a long message is left alone) and it has at
# least one of the deciding words. Several languages, since commenters write in theirs.
_YES = {"yes", "yess", "yesss", "yeah", "yea", "yeh", "yep", "yup", "ya", "ye", "sure", "ok", "okay", "okey",
        "k", "please", "pls", "plz", "plss", "send", "want", "absolutely", "definitely", "course", "si", "sí",
        "oui", "ja", "da", "evet", "sim", "claro", "gift", "love", "👍", "❤️", "❤", "🙏", "✅", "🥰", "😍", "💕", "💖", "💗",
        "💓", "💞", "😊", "🙌", "👌", "♥️", "♥"}
_NO = {"no", "nope", "nah", "not", "yet", "don't", "dont", "haven't", "havent", "no.", "❌"}
_FOLLOWING = {"follow", "following", "followed", "follower", "already", "do", "am", "did", "done", "i", "i'm",
              "im", "yes", "yess", "yeah", "yea", "yep", "yup", "sure", "ok", "okay", "of", "course", "evet", "si", "sí",
              "oui", "ja", "da", "sim", "✅", "👍",
              # common misspellings ("I am flowing you") and Turkish "takip ediyorum"
              "flowing", "folowing", "followin", "follwing", "fallowing", "followig", "flollowing", "folow",
              "flow", "follwed", "folowed", "takip", "ediyorum", "ettim"}
_DONE = {"done", "followed", "following", "follow", "did", "it", "now", "just", "ok", "okay", "yes", "yess",
         "yeah", "yep", "yup", "i", "i've", "ive", "evet", "si", "sí", "oui", "ja", "da", "sim", "✅", "👍",
         "flowing", "folowing", "followin", "follwing", "fallowing", "folow", "flow", "follwed", "folowed",
         "flowed", "takip", "ettim", "ediyorum"}
_FILLER = {"me", "it", "to", "over", "that", "this", "the", "a", "love", "of", "would", "like", "i", "i'd",
           "id", "do", "thanks", "thank", "you", "u", "too", "pretty", "oh", "hi", "hello", "hey", "dear",
           "and", "now", "one", "your", "you're", "it's", "now!", "lol", "haha", "wow", "omg", "already"}


def _words(text):
    """Lowercase words and emoji of a short reply, punctuation dropped."""
    import re
    text = (text or "").strip().lower().replace("’", "'")
    if not text or len(text) > 60:
        return []
    out = []
    for w in text.split():
        w = re.sub(r"^[^\w'♥❤👍🙏✅🥰😍💕💖💗💓💞😊🙌👌❌]+|[^\w'♥❤👍🙏✅🥰😍💕💖💗💓💞😊🙌👌❌]+$", "", w)
        w = w.replace("\ufe0f", "")
        if w:
            out.append(w)
    return out if len(out) <= 8 else []


def typed_answer(step, text):
    """The button a typed reply stands for at this step of the conversation, or ""."""
    words = _words(text)
    if not words:
        return ""
    known = lambda allowed: all(w in allowed or w in _FILLER for w in words)
    said_no = any(w in ("no", "nope", "nah", "not", "don't", "dont", "haven't", "havent", "❌") for w in words)
    if step == "opening_sent":
        return "OPTIN_YES" if not said_no and known(_YES) and any(w in _YES for w in words) else ""
    if step == "follow_asked":
        if said_no and known(_NO | _FOLLOWING):
            return "FOLLOW_NO"
        # Only follow-type words: a second "send me pls" right after "Yes" isn't an answer here
        if known(_FOLLOWING) and any(w in _FOLLOWING for w in words if w not in _FILLER):
            return "FOLLOW_YES"      # the follow check still verifies it
        return ""
    if step == "follow_requested":
        if not said_no and known(_DONE) and any(w in _DONE for w in words if w not in _FILLER):
            return "FOLLOW_DONE"     # verified the same way
    return ""


def _handle_optin(gsid: str):
    """User tapped 'Send it to me!' — always ask the follow question first."""
    state = get_state(gsid)
    if not state:
        return

    set_state(gsid, {**state, "step": "follow_asked"})
    t = _texts()
    text = t["follow_text"]
    result = send_quick_replies(
        gsid, text,
        [
            {"title": t["follow_yes"], "payload": "FOLLOW_YES"},
            {"title": t["follow_no"], "payload": "FOLLOW_NO"},
        ],
    )
    _log_dm("DM_FLOW", f"Follow question sent to {gsid[:10]}...", details={
        "request": {"method": "POST", "url": f"{GRAPH_BASE}/me/messages", "body": {"recipient": gsid, "text": text}},
        "response": result,
    })


def _handle_not_following(gsid: str):
    """User tapped 'Not yet' — ask them to follow and come back."""
    state = get_state(gsid)
    if not state:
        return

    set_state(gsid, {**state, "step": "follow_requested", "retries": 0})
    t = _texts()
    send_quick_replies(gsid, t["follow_please_text"], [{"title": t["follow_done"], "payload": "FOLLOW_DONE"}])


def _handle_follow_check(gsid: str):
    """User tapped 'Yes, I follow!' or 'Done, I followed!' — verify and deliver or retry."""
    state = get_state(gsid)
    if not state:
        return

    is_following = check_is_following(gsid)
    _log_dm("DM_FLOW", f"Follow check for {gsid[:10]}...: following={is_following}", details={
        "request": {"method": "GET", "url": f"{GRAPH_BASE}/{gsid}?fields=is_user_follow_business"},
        "response": {"is_user_follow_business": is_following},
    })

    if is_following:
        _deliver_freebie(gsid)
    else:
        retries = state.get("retries", 0) + 1
        if retries >= 2:
            # Max retries — give up gracefully
            send_text(gsid, _texts()["follow_giveup_text"])
            clear_state(gsid)
        else:
            set_state(gsid, {**state, "step": "follow_requested", "retries": retries})
            t = _texts()
            send_quick_replies(gsid, t["follow_retry_text"], [{"title": t["follow_retry_button"], "payload": "FOLLOW_DONE"}])


def choose_template(keyword: str, templates: list) -> dict:
    """The template to deliver for a keyword: the one picked in the Scratch Pad if
    it still matches, else the first match."""
    picked = (_config().get("dm_delivery", {}) or {}).get(keyword.lower().strip())
    for t in templates:
        if picked is not None and str(t.get("id")) == str(picked):
            return t
    return templates[0]


def _deliver_freebie(gsid: str):
    """Look up the DM template matching the keyword and send it."""
    state = get_state(gsid)
    if not state:
        return

    keyword = state.get("keyword", "")
    db_path = os.environ.get("DB_PATH", "replies.db")

    # Import here to avoid circular imports
    from tracker import ReplyTracker
    tracker = ReplyTracker(db_path)
    templates = tracker.match_templates_by_keyword(keyword)
    tracker.close()

    if templates:
        # Several templates can match one keyword; the Scratch Pad lets you pick
        # which one is sent (config.json "dm_delivery": {keyword: template id}).
        chosen = choose_template(keyword, templates)
        body = chosen["body"]
        result = send_text(gsid, body)
        _log_dm("DM_FLOW", f"Freebie delivered to {gsid[:10]}... (keyword: {keyword})", details={
            "request": {"method": "POST", "url": f"{GRAPH_BASE}/me/messages", "body": {"recipient": gsid, "text": body[:80] + "..."}},
            "response": result,
        })
    else:
        result = send_text(gsid, _texts()["fallback_text"])
        _log_dm("DM_FLOW", f"Generic freebie sent to {gsid[:10]}... (no template for '{keyword}')", details={
            "request": {"method": "POST", "url": f"{GRAPH_BASE}/me/messages", "body": {"recipient": gsid}},
            "response": result,
        })

    clear_state(gsid)


# --- Webhook Registration (programmatic) ---

def register_webhooks(callback_url: str, verify_token: str) -> dict:
    """Register app-level webhook subscription via API.
    Call this once after going Live.
    """
    app_id = os.environ.get("IG_APP_ID", "")
    app_secret = os.environ.get("IG_APP_SECRET", "")
    app_token = f"{app_id}|{app_secret}"

    resp = requests.post(
        f"{GRAPH_BASE}/{app_id}/subscriptions",
        params={
            "object": "instagram",
            "callback_url": callback_url,
            "verify_token": verify_token,
            "fields": "messages,comments",
            "access_token": app_token,
        },
        timeout=30,
    )
    return resp.json()


def subscribe_account() -> dict:
    """Subscribe the IG account to receive messaging webhooks."""
    token = _get_token()
    ig_id = os.environ.get("IG_ACCOUNT_ID", "")
    resp = requests.post(
        f"{GRAPH_BASE}/{ig_id}/subscribed_apps",
        params={
            "subscribed_fields": "messages,comments",
            "access_token": token,
        },
        timeout=30,
    )
    return resp.json()
