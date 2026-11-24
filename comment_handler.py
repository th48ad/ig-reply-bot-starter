"""
Webhook-driven comment processing.

- Keyword comments: replied to INSTANTLY when webhook fires
- Non-keyword comments: queued and batch-processed every 20 seconds (AI replies)
"""

import threading
import random
import time
from collections import defaultdict

from tracker import ReplyTracker
from reply_engine import ReplyEngine, match_comment_against_rules, _pick_reply
import dm_flow

# --- Comment Queue (for AI batch processing) ---

_comment_queue = []
_queue_lock = threading.Lock()


def enqueue_comment(comment_data: dict):
    """Add a comment to the AI processing queue."""
    with _queue_lock:
        _comment_queue.append(comment_data)


def drain_queue() -> list:
    """Drain and return all queued comments."""
    with _queue_lock:
        batch = _comment_queue[:]
        _comment_queue.clear()
    return batch


def queue_size() -> int:
    with _queue_lock:
        return len(_comment_queue)


# --- Instant Keyword Reply (called from webhook handler) ---

def handle_comment_webhook(value: dict, engine: ReplyEngine, db_path: str = "replies.db") -> str:
    """Process a comment webhook event. Returns status string for logging.

    Keyword matches → reply immediately.
    Non-keyword → queue for AI batch.

    Creates its own ReplyTracker to avoid SQLite cross-thread issues.
    """
    comment_id = value.get("id")
    media_id = value.get("media", {}).get("id")
    username = value.get("from", {}).get("username", "")
    gsid = value.get("from", {}).get("id", "")
    text = value.get("text", "").strip()
    parent_id = value.get("parent_id")

    # --- Guards ---
    if not comment_id or not text:
        return "skipped:empty"

    if parent_id:
        return "skipped:nested_reply"

    # Get our account username (cached on engine)
    if not hasattr(engine, '_our_username') or not engine._our_username:
        try:
            info = engine.api.get_account_info()
            engine._our_username = info.get("username", "").lower()
        except Exception:
            engine._our_username = ""

    if engine._our_username and username.lower() == engine._our_username:
        return "skipped:own_account"

    if username.lower() in engine.ai_skip_users:
        return "skipped:skip_user"

    # Thread-safe tracker (new connection per webhook request)
    tracker = ReplyTracker(db_path)
    try:
        if tracker.was_replied(comment_id):
            return "skipped:already_replied"

        # --- Keyword match (instant reply) ---
        rules = engine.get_rules_for_media(media_id)
        matched_rule, matched_keyword = match_comment_against_rules(text, rules)

        if matched_rule:
            # Per-user dedup: only one keyword reply per user per reel
            existing = tracker.conn.execute(
                "SELECT 1 FROM replied_comments WHERE username = ? AND media_id = ? "
                "AND matched_keyword NOT IN ('ai_generated','ai_friend','pre-existing','moderated','mod_skip','ai_skip','reply_failed','user_dedup','managed_keyword')",
                (username, media_id),
            ).fetchone()
            if existing:
                tracker.record_reply(
                    comment_id=comment_id, media_id=media_id, username=username,
                    comment_text=text, reply_text="(duplicate user)",
                    matched_keyword="user_dedup",
                )
                return "skipped:user_dedup"

            # Check throttle
            if engine.api.is_throttled():
                tracker.log("THROTTLE", f"API throttled — deferring @{username}")
                enqueue_comment({"comment_id": comment_id, "media_id": media_id,
                               "username": username, "gsid": gsid, "text": text})
                return "deferred:throttled"

            # Pick reply and send
            reply_text = _pick_reply(matched_rule)
            try:
                reply_result = engine.api.reply_to_comment(comment_id, reply_text)
                tracker.record_reply(
                    comment_id=comment_id, media_id=media_id, username=username,
                    comment_text=text, reply_text=reply_text, matched_keyword=matched_keyword,
                )
                tracker.log(
                    "REPLIED", f"@{username} (keyword: \"{matched_keyword}\"): \"{reply_text[:40]}\"",
                    media_id=media_id,
                    details={
                        "request": {
                            "method": "POST",
                            "url": f"https://graph.instagram.com/v25.0/{comment_id}/replies",
                            "body": {"message": reply_text},
                        },
                        "response": reply_result,
                    },
                )

                # Trigger DM flow for keyword commenters (test users only)
                if gsid:
                    dm_result = dm_flow.initiate_dm_flow(gsid, matched_keyword, username, comment_id=comment_id)
                    if dm_result and not dm_result.get("skipped"):
                        # Instagram answers a refused send with {"error": {...}}
                        dm_err = dm_result.get("error")
                        if dm_err:
                            dm_err = dm_err.get("message", dm_err) if isinstance(dm_err, dict) else dm_err
                        tracker.log(
                            "ERROR" if dm_err else "DM_FLOW",
                            (f"Opening DM to @{username} FAILED (keyword '{matched_keyword}'): {str(dm_err)[:160]}"
                             if dm_err else f"Opening DM sent to @{username} for keyword '{matched_keyword}'"),
                            media_id=media_id,
                            details={
                                "request": {
                                    "method": "POST",
                                    "url": "https://graph.instagram.com/v25.0/me/messages",
                                    "body": {"recipient": {"comment_id": comment_id}, "message": {"text": "Hey! I've got something special...", "quick_replies": ["Send it to me!"]}},
                                },
                                "response": dm_result,
                            },
                        )

                return f"replied:keyword:{matched_keyword}"
            except Exception as e:
                tracker.log("ERROR", f"Reply failed for @{username}: {e}", media_id=media_id, details={"error": str(e)})
                tracker.record_reply(
                    comment_id=comment_id, media_id=media_id, username=username,
                    comment_text=text, reply_text=str(e)[:100], matched_keyword="reply_failed",
                )
                return f"error:{e}"

        # --- Handled by another tool: keyword comments belong to it (e.g. ManyChat) ---
        # get_rules_for_media() is empty on such a reel, so a keyword comment
        # lands here; without this it would also get a Smart Reply on top of the
        # other tool's reply. Recorded so it is never picked up again.
        if engine.is_managed_externally(media_id):
            ext_rule, ext_keyword = match_comment_against_rules(
                text, engine.get_keyword_rules_ignoring_managed(media_id)
            )
            if ext_rule:
                tracker.record_reply(
                    comment_id=comment_id, media_id=media_id, username=username,
                    comment_text=text, reply_text=f"(left for another tool: {ext_keyword})",
                    matched_keyword="managed_keyword",
                )
                tracker.log("MANAGED", f"@{username} (keyword: \"{ext_keyword}\"): left for another tool",
                            media_id=media_id)
                return f"skipped:managed_keyword:{ext_keyword}"

        # --- No keyword match → queue for AI ---
        if engine.ai_enabled:
            enqueue_comment({
                "comment_id": comment_id,
                "media_id": media_id,
                "username": username,
                "gsid": gsid,
                "text": text,
            })
            return "queued:ai"

        return "skipped:no_match"
    finally:
        tracker.close()


# --- AI Batch Processor (runs every 20 seconds in a thread) ---

# How many comments on one post are moderated in a single pass (one OpenAI call)
MOD_CHUNK = 30

def process_ai_batch(engine: ReplyEngine, dry_run: bool = False) -> int:
    """Process queued comments through AI moderation + reply generation.
    Returns number of replies sent."""
    batch = drain_queue()
    if not batch:
        return 0

    # Dedup: remove comments already replied to (in case of rapid re-delivery)
    batch = [c for c in batch if not engine.tracker.was_replied(c["comment_id"])]
    if not batch:
        return 0

    # Group by media_id
    by_media = defaultdict(list)
    for item in batch:
        by_media[item["media_id"]].append(item)

    replies_sent = 0
    our_username = getattr(engine, '_our_username', '') or ''

    for media_id, comments in by_media.items():
        if engine.api.is_throttled():
            # Re-queue and stop
            for c in comments:
                enqueue_comment(c)
            engine.tracker.log("THROTTLE", "API throttled — re-queuing AI batch")
            break

        # Nothing is dropped any more. Up to MOD_CHUNK comments per post are
        # moderated in this pass; the rest wait in the queue. The per-post cap
        # (ai_max_per_reel) limits only how many REPLIES go out per pass.
        for c in comments[MOD_CHUNK:]:
            enqueue_comment(c)
        comments = comments[:MOD_CHUNK]

        # Filter: skip users, AI start date, already AI'd
        eligible = []
        for c in comments:
            uname = c["username"].lower()
            if uname in engine.ai_skip_users:
                continue
            if uname == our_username:
                continue
            # Once per user per reel for AI
            already_ai = engine.tracker.conn.execute(
                "SELECT 1 FROM replied_comments WHERE username = ? AND media_id = ? "
                "AND matched_keyword IN ('ai_generated','ai_friend','ai_skip') LIMIT 1",
                (c["username"], media_id),
            ).fetchone()
            if already_ai:
                continue
            eligible.append(c)

        if not eligible:
            continue

        # Get caption for context
        cached = engine.tracker.conn.execute(
            "SELECT caption FROM media_cache WHERE media_id = ?", (media_id,)
        ).fetchone()
        post_caption = cached[0] if cached else ""

        # Run moderation
        moderation_results = {}
        # Comments re-queued by an earlier pass were already judged SAFE
        to_moderate = [c for c in eligible if not c.get("moderated")]
        if engine.ai_replier and to_moderate:
            mod_input = [{"username": c["username"], "text": c["text"]} for c in to_moderate]
            try:
                moderation_results = engine.ai_replier.moderate_comments(mod_input, post_caption)
            except Exception as e:
                engine.tracker.log("ERROR", f"Moderation failed: {e}")

        # Process moderation verdicts + split friends/regular
        friend_batch = []
        regular_batch = []

        safe = []
        for c in eligible:
            mod = {} if c.get("moderated") else moderation_results.get(c["username"], {})
            if mod.get("action") == "DELETE":
                try:
                    engine.api.delete_comment(c["comment_id"])
                    engine.tracker.record_reply(
                        comment_id=c["comment_id"], media_id=media_id, username=c["username"],
                        comment_text=c["text"], reply_text="(deleted by moderation)",
                        matched_keyword="moderated",
                    )
                    engine.tracker.log("MODERATED", f"Deleted @{c['username']}: \"{c['text'][:40]}\"")
                except Exception:
                    pass
                continue
            elif mod.get("action") == "SKIP":
                engine.tracker.record_reply(
                    comment_id=c["comment_id"], media_id=media_id, username=c["username"],
                    comment_text=c["text"], reply_text="(skipped by moderation)",
                    matched_keyword="mod_skip",
                )
                continue
            safe.append(c)

        # Reply to the first few now; the rest keep their place for the next pass
        for c in safe[engine.ai_max_per_reel:]:
            c["moderated"] = True
            enqueue_comment(c)
        for c in safe[:engine.ai_max_per_reel]:
            if c["username"].lower() in engine.ai_friends_list:
                friend_batch.append(c)
            else:
                regular_batch.append(c)

        # Generate AI replies
        ai_results = {}
        if friend_batch and engine.ai_replier:
            try:
                friend_input = [{"username": c["username"], "text": c["text"]} for c in friend_batch]
                results = engine.ai_replier.generate_replies_batch(friend_input, post_caption, "", is_friend=True)
                ai_results.update(results)
            except Exception as e:
                engine.tracker.log("ERROR", f"AI friends batch failed: {e}")

        if regular_batch and engine.ai_replier:
            try:
                regular_input = [{"username": c["username"], "text": c["text"]} for c in regular_batch]
                results = engine.ai_replier.generate_replies_batch(regular_input, post_caption, "")
                ai_results.update(results)
            except Exception as e:
                engine.tracker.log("ERROR", f"AI regular batch failed: {e}")

        # Post replies with delays
        for c in friend_batch + regular_batch:
            ai_reply = ai_results.get(c["username"])
            is_friend = c["username"].lower() in engine.ai_friends_list
            matched_kw = "ai_friend" if is_friend else "ai_generated"

            if not ai_reply:
                engine.tracker.record_reply(
                    comment_id=c["comment_id"], media_id=media_id, username=c["username"],
                    comment_text=c["text"], reply_text="(no AI reply generated)",
                    matched_keyword="ai_skip",
                )
                continue

            # Record before posting (prevents duplicates on restart)
            engine.tracker.record_reply(
                comment_id=c["comment_id"], media_id=media_id, username=c["username"],
                comment_text=c["text"], reply_text=ai_reply, matched_keyword=matched_kw,
            )

            if dry_run:
                engine.tracker.log("AI_DRY", f"@{c['username']}: \"{ai_reply[:40]}\"")
                continue

            # Delay before posting
            delay = random.randint(engine.ai_delay_min, engine.ai_delay_max)
            time.sleep(delay)

            try:
                engine.api.reply_to_comment(c["comment_id"], ai_reply)
                label = "FRIEND_REPLIED" if is_friend else "AI_REPLIED"
                engine.tracker.log(label, f"@{c['username']}: \"{ai_reply[:40]}\"", media_id=media_id)
                replies_sent += 1
            except Exception as e:
                engine.tracker.log("ERROR", f"AI reply failed for @{c['username']}: {e}")

    return replies_sent
