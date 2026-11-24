"""Data deletion request handling for Meta App Review compliance.

Workflow:
1. User submits the public form at /data-deletion (web_app.py) → submit_request()
2. Backend checks if the IG username actually has data in our DB
   - If no records found → drop silently (anti-spam, no DB write)
   - If records exist → INSERT into deletion_requests with status=pending, expires_at=now+48h
3. An admin sees pending requests in Settings → can [Approve Now] or [Reject]
4. Background sweep every 15 min: pending + expired → auto_approved → execute deletion
5. Deletion executor:
   - DELETE FROM replied_comments WHERE username = ?
   - UPDATE bot_logs SET message = REPLACE(message, '@'||?, '[deleted]') WHERE message LIKE '%@'||?||'%'
   - DELETE the person's in-progress DM conversation (dm_flow_state)
   - Mark deletion_requests row completed
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta

DB_PATH = "replies.db"
AUTO_APPROVE_HOURS = 48
SWEEP_INTERVAL_SECONDS = 15 * 60  # 15 min


def generate_reference():
    """Generate a user-facing reference token like 'DEL-A1B2C3D4'.

    Returned to every form submission (real and silently-dropped) so attackers
    can't probe DB membership by presence/absence of a reference.
    """
    return "DEL-" + secrets.token_hex(4).upper()


def init_schema(db_path=DB_PATH):
    """Create the deletion_requests table if it doesn't exist, and add the
    reference column if upgrading from an earlier schema."""
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS deletion_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            instagram_username TEXT NOT NULL,
            email TEXT,
            details TEXT,
            requested_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            decided_at TEXT,
            decided_by TEXT,
            deleted_record_count INTEGER DEFAULT 0,
            deletion_summary TEXT,
            reference TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_deletion_status ON deletion_requests(status)")

    # Migration: add reference column if upgrading from older schema
    cols = [r[1] for r in conn.execute("PRAGMA table_info(deletion_requests)").fetchall()]
    if "reference" not in cols:
        conn.execute("ALTER TABLE deletion_requests ADD COLUMN reference TEXT")

    # Migration: Meta's own deletion callback (source='meta') identifies people by
    # an Instagram user ID, not a username.
    if "source" not in cols:
        conn.execute("ALTER TABLE deletion_requests ADD COLUMN source TEXT DEFAULT 'form'")
    if "meta_user_id" not in cols:
        conn.execute("ALTER TABLE deletion_requests ADD COLUMN meta_user_id TEXT")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_deletion_reference ON deletion_requests(reference)")
    conn.commit()
    conn.close()


def user_has_data(username, email, db_path=DB_PATH):
    """Check if the requesting user actually has any data in our DB.

    Returns True if records exist in any user-keyed table. Used to silently
    drop spam form submissions without populating the queue.
    """
    if not username:
        return False
    username_clean = username.lstrip("@").strip().lower()
    if not username_clean:
        return False

    conn = sqlite3.connect(db_path)
    try:
        # 1. replied_comments
        row = conn.execute(
            "SELECT 1 FROM replied_comments WHERE LOWER(username) = ? LIMIT 1",
            (username_clean,)
        ).fetchone()
        if row:
            return True

        # 2. bot_logs (free-text @mentions)
        like_pattern = f"%@{username_clean}%"
        row = conn.execute(
            "SELECT 1 FROM bot_logs WHERE LOWER(message) LIKE ? LIMIT 1",
            (like_pattern,)
        ).fetchone()
        if row:
            return True

        return False
    finally:
        conn.close()


def submit_request(username, email, details, db_path=DB_PATH):
    """Insert a new pending deletion request.

    Always returns a reference dict {'reference': str, 'stored': bool}:
      - stored=True  → user has data, row inserted in deletion_requests
      - stored=False → user has no data, silently dropped (logged only)

    The reference is returned to the user in both cases so attackers can't
    distinguish real vs dropped submissions by the response shape.
    """
    reference = generate_reference()
    has_data = user_has_data(username, email, db_path)

    if not has_data:
        return {"reference": reference, "stored": False}

    username_clean = username.lstrip("@").strip().lower()
    now = datetime.now()
    expires = now + timedelta(hours=AUTO_APPROVE_HOURS)

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            """INSERT INTO deletion_requests
               (instagram_username, email, details, requested_at, expires_at, status, reference)
               VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
            (username_clean, (email or "").strip(), (details or "").strip(),
             now.isoformat(), expires.isoformat(), reference)
        )
        conn.commit()
        return {"reference": reference, "stored": True, "id": cur.lastrowid}
    finally:
        conn.close()


def list_requests(status=None, limit=200, db_path=DB_PATH):
    """List deletion requests, optionally filtered by status."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if status:
            rows = conn.execute(
                """SELECT * FROM deletion_requests WHERE status = ?
                   ORDER BY requested_at DESC LIMIT ?""",
                (status, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM deletion_requests
                   ORDER BY
                     CASE status WHEN 'pending' THEN 0 ELSE 1 END,
                     requested_at DESC LIMIT ?""",
                (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def execute_deletion(req_id, decided_by="auto", db_path=DB_PATH):
    """Run the actual data deletion for a request, marking it completed.

    Returns dict with summary of what was deleted/anonymized.
    """
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT instagram_username, email, status FROM deletion_requests WHERE id = ?",
            (req_id,)
        ).fetchone()
        if not row:
            return {"ok": False, "error": "Request not found"}

        username, email, status = row
        if status in ("completed", "rejected"):
            return {"ok": False, "error": f"Already {status}"}

        username_clean = username.lstrip("@").strip().lower()
        like_pattern = f"%@{username_clean}%"

        # 1. Delete replied_comments
        cur = conn.execute(
            "DELETE FROM replied_comments WHERE LOWER(username) = ?",
            (username_clean,)
        )
        replied_deleted = cur.rowcount

        # 2. Anonymize bot_logs (preserve operational history, replace identifier)
        cur = conn.execute(
            """UPDATE bot_logs
               SET message = REPLACE(REPLACE(message, '@' || ?, '[deleted]'), '@' || ?, '[deleted]')
               WHERE LOWER(message) LIKE ?""",
            (username_clean, username_clean.upper(), like_pattern)
        )
        logs_first_pass = cur.rowcount
        # Sqlite REPLACE is case-sensitive; do a second pass for the original-case username
        # Easier approach: use Python to do a case-insensitive replace
        log_rows = conn.execute(
            "SELECT id, message FROM bot_logs WHERE LOWER(message) LIKE ?",
            (like_pattern,)
        ).fetchall()
        logs_anonymized = logs_first_pass
        for log_id, msg in log_rows:
            # Case-insensitive replace of @username (any casing) with [deleted]
            new_msg = re.sub(
                r"@" + re.escape(username_clean),
                "[deleted]",
                msg,
                flags=re.IGNORECASE
            )
            if new_msg != msg:
                conn.execute("UPDATE bot_logs SET message = ? WHERE id = ?", (new_msg, log_id))
                logs_anonymized += 1

        # 3. An in-progress DM conversation (dm_flow.py keeps the username in its state)
        convo_deleted = 0
        try:
            for gsid, state in conn.execute("SELECT gsid, state FROM dm_flow_state").fetchall():
                try:
                    if str(json.loads(state).get("username", "")).lstrip("@").lower() == username_clean:
                        conn.execute("DELETE FROM dm_flow_state WHERE gsid = ?", (gsid,))
                        convo_deleted += 1
                except ValueError:
                    pass
        except sqlite3.OperationalError:
            pass  # table not created yet

        # 4. Mark request completed
        total = replied_deleted + logs_anonymized + convo_deleted
        summary = (f"replied_comments={replied_deleted}, "
                   f"bot_logs_anonymized={logs_anonymized}, "
                   f"dm_conversations={convo_deleted}")
        new_status = "completed" if decided_by != "auto" else "auto_completed"
        conn.execute(
            """UPDATE deletion_requests
               SET status = ?, decided_at = ?, decided_by = ?,
                   deleted_record_count = ?, deletion_summary = ?
               WHERE id = ?""",
            (new_status, datetime.now().isoformat(), decided_by, total, summary, req_id)
        )
        conn.commit()

        return {
            "ok": True,
            "replied_comments_deleted": replied_deleted,
            "bot_logs_anonymized": logs_anonymized,
            "dm_conversations_deleted": convo_deleted,
            "total": total,
            "summary": summary,
        }
    finally:
        conn.close()


def reject_request(req_id, decided_by, db_path=DB_PATH):
    """Mark a deletion request as rejected without performing any deletion."""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM deletion_requests WHERE id = ?", (req_id,)
        ).fetchone()
        if not row:
            return {"ok": False, "error": "Request not found"}
        if row[0] in ("completed", "auto_completed", "rejected"):
            return {"ok": False, "error": f"Already {row[0]}"}

        conn.execute(
            """UPDATE deletion_requests
               SET status = 'rejected', decided_at = ?, decided_by = ?
               WHERE id = ?""",
            (datetime.now().isoformat(), decided_by, req_id)
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# --- Meta's data deletion callback --------------------------------------------
#
# When someone removes the app, or deletes their Instagram account or data, Meta
# POSTs a signed_request to /meta/data-deletion. Its payload names the person only
# by a numeric Instagram user ID (17841...). The bot keys what it stores by
# username and by app-scoped IDs, so usually nothing matches; the ID can only
# appear in raw webhook payloads (webhook_debug.log) and in bot_logs details.
# Those occurrences are replaced with "[deleted]", the request is recorded as
# completed, and Meta gets a status URL plus confirmation code.

_META_ID_RE = re.compile(r"^\d{5,25}$")
REFERENCE_RE = re.compile(r"^DEL-[0-9A-F]{8}$")


def _b64url_decode(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def parse_signed_request(signed_request, app_secrets):
    """Verify Meta's signed_request ('<sig>.<payload>', both base64url) against
    each secret in app_secrets (HMAC-SHA256 of the payload part). Returns the
    decoded payload dict, or None if it is malformed or no secret matches."""
    if not signed_request or "." not in signed_request:
        return None
    sig_part, payload_part = signed_request.split(".", 1)
    try:
        sig = _b64url_decode(sig_part)
        payload = json.loads(_b64url_decode(payload_part))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if str(payload.get("algorithm", "")).upper() != "HMAC-SHA256":
        return None
    for secret in app_secrets:
        if not secret:
            continue
        expected = hmac.new(secret.encode(), payload_part.encode(), hashlib.sha256).digest()
        if hmac.compare_digest(expected, sig):
            return payload
    return None


def _mask_id_in_file(path, user_id):
    """Replace every occurrence of user_id in a text file with [deleted].
    Returns the number of lines changed. A missing file counts as 0."""
    if not path or not os.path.exists(path):
        return 0
    pattern = re.compile(r"(?<!\d)" + re.escape(user_id) + r"(?!\d)")
    changed = 0
    tmp = path + ".mask"
    with open(path, "r", encoding="utf-8", errors="replace") as src, \
            open(tmp, "w", encoding="utf-8") as dst:
        for line in src:
            new = pattern.sub("[deleted]", line)
            if new != line:
                changed += 1
            dst.write(new)
    if changed:
        os.replace(tmp, path)
    else:
        os.remove(tmp)
    return changed


def _mask_id_in_bot_logs(conn, user_id):
    pattern = re.compile(r"(?<!\d)" + re.escape(user_id) + r"(?!\d)")
    like = f"%{user_id}%"
    rows = conn.execute(
        "SELECT id, message, details FROM bot_logs WHERE message LIKE ? OR details LIKE ?",
        (like, like),
    ).fetchall()
    changed = 0
    for log_id, message, details in rows:
        new_message = pattern.sub("[deleted]", message or "")
        new_details = pattern.sub("[deleted]", details) if details else details
        if new_message != (message or "") or new_details != details:
            conn.execute("UPDATE bot_logs SET message = ?, details = ? WHERE id = ?",
                         (new_message, new_details, log_id))
            changed += 1
    return changed


def handle_meta_request(user_id, webhook_log_path=None, db_path=DB_PATH):
    """Erase what can be tied to a Meta-supplied Instagram user ID and record
    the request as completed. Returns {'reference', 'summary', 'total'}.
    A repeat request for the same ID reuses the first confirmation code."""
    user_id = str(user_id or "").strip()
    if not _META_ID_RE.match(user_id):
        raise ValueError("invalid user_id")

    conn = sqlite3.connect(db_path)
    try:
        logs = _mask_id_in_bot_logs(conn, user_id)
        conn.commit()
    finally:
        conn.close()
    lines = _mask_id_in_file(webhook_log_path, user_id)

    total = logs + lines
    summary = f"bot_logs_masked={logs}, webhook_log_lines_masked={lines}"
    now = datetime.now().isoformat()
    # Keep only a hash of the ID: enough to spot a repeat request, without
    # keeping the identifier we were asked to delete.
    id_hash = "sha256:" + hashlib.sha256(user_id.encode()).hexdigest()

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, reference FROM deletion_requests WHERE source = 'meta' AND meta_user_id = ? "
            "ORDER BY id LIMIT 1",
            (id_hash,),
        ).fetchone()
        if row:
            req_id, reference = row
            if total:
                conn.execute(
                    """UPDATE deletion_requests SET status = 'completed', decided_at = ?,
                           deleted_record_count = deleted_record_count + ?, deletion_summary = ?
                       WHERE id = ?""",
                    (now, total, summary, req_id),
                )
        else:
            reference = generate_reference()
            conn.execute(
                """INSERT INTO deletion_requests
                   (instagram_username, email, details, requested_at, expires_at, status,
                    decided_at, decided_by, deleted_record_count, deletion_summary,
                    reference, source, meta_user_id)
                   VALUES ('', '', 'Meta data deletion callback', ?, ?, 'completed',
                           ?, 'meta', ?, ?, ?, 'meta', ?)""",
                (now, now, now, total, summary, reference, id_hash),
            )
        conn.commit()
    finally:
        conn.close()
    return {"reference": reference, "summary": summary, "total": total}


def get_status(reference, db_path=DB_PATH):
    """Public status lookup by confirmation code. Returns only the reference,
    dates and status (no username, email or ID), or None."""
    if not reference or not REFERENCE_RE.match(reference):
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT reference, requested_at, decided_at, status FROM deletion_requests "
            "WHERE reference = ? LIMIT 1",
            (reference,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def sweep_expired(db_path=DB_PATH):
    """Auto-execute deletion for any pending requests whose expires_at has passed."""
    conn = sqlite3.connect(db_path)
    try:
        now_iso = datetime.now().isoformat()
        rows = conn.execute(
            """SELECT id FROM deletion_requests
               WHERE status = 'pending' AND expires_at < ?""",
            (now_iso,)
        ).fetchall()
        ids = [r[0] for r in rows]
    finally:
        conn.close()

    results = []
    for req_id in ids:
        result = execute_deletion(req_id, decided_by="auto")
        results.append({"id": req_id, **result})
    return results


_sweep_thread_started = False
_sweep_lock = threading.Lock()


def start_sweep_thread():
    """Start the background sweep thread. Safe to call multiple times."""
    global _sweep_thread_started
    with _sweep_lock:
        if _sweep_thread_started:
            return
        _sweep_thread_started = True

    def loop():
        while True:
            try:
                results = sweep_expired()
                if results:
                    print(f"[DELETION_SWEEP] Auto-executed {len(results)} request(s): {results}")
            except Exception as e:
                print(f"[DELETION_SWEEP] Error: {e}")
            time.sleep(SWEEP_INTERVAL_SECONDS)

    t = threading.Thread(target=loop, daemon=True, name="DeletionSweep")
    t.start()
    print("[DELETION_SWEEP] Background thread started (15min interval)")
