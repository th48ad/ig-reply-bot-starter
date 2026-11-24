"""SQLite tracker to avoid replying to the same comment twice."""

import sqlite3
from datetime import datetime


def _tag_matches_keyword(tag: str, keyword: str) -> bool:
    """Loose match between a template tag and a keyword (both lower-case): a
    simple plural of each other, or one appearing as a whole word (or its plural)
    inside the other ("guide" in "free guide", "date" in "more dates"). Never a bare substring: "me" must
    not match "compliment"."""
    import re
    if not tag or not keyword:
        return False
    if tag == keyword:
        return True
    for a, b in ((tag, keyword), (keyword, tag)):
        if b in (a + "s", a + "es"):
            return True
        if re.search(r"(?<![^\W_])" + re.escape(a) + r"(?:e?s)?(?![^\W_])", b):
            return True
    return False


class ReplyTracker:
    def __init__(self, db_path: str = "replies.db"):
        self.conn = sqlite3.connect(db_path)
        self._create_tables()

    def _create_tables(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS replied_comments (
                comment_id TEXT PRIMARY KEY,
                media_id TEXT NOT NULL,
                username TEXT,
                comment_text TEXT,
                reply_text TEXT,
                matched_keyword TEXT,
                replied_at TEXT NOT NULL,
                dm_done INTEGER DEFAULT 0
            )
        """)
        # Migrate: add dm_done column if missing
        try:
            self.conn.execute("ALTER TABLE replied_comments ADD COLUMN dm_done INTEGER DEFAULT 0")
        except Exception:
            pass
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS monitored_media (
                media_id TEXT PRIMARY KEY,
                caption TEXT,
                media_type TEXT,
                added_at TEXT NOT NULL
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                level TEXT NOT NULL,
                media_id TEXT,
                message TEXT NOT NULL,
                details TEXT
            )
        """)
        # Migration: add details column if missing (existing DBs)
        try:
            self.conn.execute("ALTER TABLE bot_logs ADD COLUMN details TEXT")
        except Exception:
            pass
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS media_cache (
                media_id TEXT PRIMARY KEY,
                caption TEXT,
                media_type TEXT,
                media_product_type TEXT,
                is_shared_to_feed INTEGER,
                timestamp TEXT,
                permalink TEXT,
                thumbnail_url TEXT,
                media_url TEXT,
                like_count INTEGER DEFAULT 0,
                comments_count INTEGER DEFAULT 0,
                cached_at TEXT NOT NULL,
                archived INTEGER DEFAULT 0
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS cache_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS dm_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                tags TEXT DEFAULT '',
                use_count INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS detected_ctas (
                media_id TEXT NOT NULL,
                keyword TEXT NOT NULL,
                verb TEXT DEFAULT 'comment',
                detected_at TEXT NOT NULL,
                override TEXT DEFAULT NULL,
                PRIMARY KEY (media_id, keyword)
            )
        """)
        # Migrate: add archived column if missing
        try:
            self.conn.execute("ALTER TABLE media_cache ADD COLUMN archived INTEGER DEFAULT 0")
        except Exception:
            pass  # column already exists

        # Migrate: add cta_scanned column if missing (persists which captions have
        # already been through the AI CTA detector, regardless of outcome — a caption
        # with no CTA still counts as "scanned" so it isn't re-sent to OpenAI forever)
        try:
            self.conn.execute("ALTER TABLE media_cache ADD COLUMN cta_scanned INTEGER DEFAULT 0")
        except Exception:
            pass  # column already exists

        # --- Insights Tables ---
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS insights_daily (
                date TEXT NOT NULL,
                metric TEXT NOT NULL,
                value INTEGER DEFAULT 0,
                breakdown_key TEXT DEFAULT '',
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (date, metric, breakdown_key)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS insights_media (
                media_id TEXT NOT NULL,
                metric TEXT NOT NULL,
                value INTEGER DEFAULT 0,
                breakdown_key TEXT DEFAULT '',
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (media_id, metric, breakdown_key)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS insights_media_history (
                media_id TEXT NOT NULL,
                metric TEXT NOT NULL,
                value INTEGER DEFAULT 0,
                snapshot_date TEXT NOT NULL,
                PRIMARY KEY (media_id, metric, snapshot_date)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS insights_audience (
                breakdown TEXT NOT NULL,
                dimension TEXT NOT NULL,
                value REAL DEFAULT 0,
                timeframe TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (breakdown, dimension, timeframe)
            )
        """)
        self.conn.commit()

    # --- Media Cache ---

    def cache_media(self, media_list: list, full_sync: bool = False):
        """Bulk upsert media items into the cache. If full_sync, mark missing items as archived."""
        now = datetime.utcnow().isoformat()
        incoming_ids = set()
        for m in media_list:
            mid = m.get("id")
            incoming_ids.add(mid)
            # Fix permalink to always use username-prefixed URL
            permalink = m.get("permalink", "")
            if permalink:
                shortcode = permalink.rstrip("/").split("/")[-1]
                if "/reel/" in permalink:
                    permalink = f"https://www.instagram.com/reel/{shortcode}/"
                else:
                    permalink = f"https://www.instagram.com/p/{shortcode}/"
            # Upsert (not INSERT OR REPLACE) so cta_scanned survives a resync unless
            # the caption actually changed — a plain REPLACE deletes+recreates the row,
            # which would silently wipe cta_scanned back to 0 for every post, every
            # 30 minutes, undoing the point of tracking it at all. When the caption
            # DID change (e.g. the caption was edited), reset cta_scanned so it gets
            # re-checked for a new CTA on the next detection pass.
            self.conn.execute(
                """INSERT INTO media_cache
                   (media_id, caption, media_type, media_product_type, is_shared_to_feed,
                    timestamp, permalink, thumbnail_url, media_url, like_count, comments_count,
                    cached_at, archived, cta_scanned)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                   ON CONFLICT(media_id) DO UPDATE SET
                     caption = excluded.caption,
                     media_type = excluded.media_type,
                     media_product_type = excluded.media_product_type,
                     is_shared_to_feed = excluded.is_shared_to_feed,
                     timestamp = excluded.timestamp,
                     permalink = excluded.permalink,
                     thumbnail_url = excluded.thumbnail_url,
                     media_url = excluded.media_url,
                     like_count = excluded.like_count,
                     comments_count = excluded.comments_count,
                     cached_at = excluded.cached_at,
                     archived = 0,
                     cta_scanned = CASE WHEN media_cache.caption IS excluded.caption
                                        THEN media_cache.cta_scanned ELSE 0 END""",
                (
                    mid,
                    m.get("caption", ""),
                    m.get("media_type", ""),
                    m.get("media_product_type", ""),
                    1 if m.get("is_shared_to_feed") else 0,
                    m.get("timestamp", ""),
                    permalink,
                    m.get("thumbnail_url", ""),
                    m.get("media_url", ""),
                    m.get("like_count", 0),
                    m.get("comments_count", 0),
                    now,
                ),
            )
        self.conn.commit()

        if full_sync and incoming_ids:
            # Mark posts that disappeared from the API as archived
            cursor = self.conn.execute("SELECT media_id FROM media_cache WHERE archived = 0")
            all_cached = set(row[0] for row in cursor.fetchall())
            missing = all_cached - incoming_ids
            if missing:
                placeholders = ",".join("?" for _ in missing)
                self.conn.execute(
                    f"UPDATE media_cache SET archived = 1 WHERE media_id IN ({placeholders})",
                    list(missing),
                )
                self.conn.commit()

        self.conn.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('last_full_sync', ?)",
            (now,),
        )
        self.conn.commit()

        # CTA detection handled by bot cycle (every 30s), not on page load

    def get_cached_media(self, media_type: str = None, search: str = None, sort: str = "desc", include_archived: bool = False) -> list:
        """Get media from cache with optional type filter, search, sort, and archive filter."""
        query = "SELECT * FROM media_cache WHERE 1=1"
        params = []

        if media_type == "archived":
            query += " AND archived = 1"
        elif not include_archived:
            query += " AND archived = 0"

        if media_type and media_type != "archived":
            if media_type == "reels":
                query += " AND media_product_type = 'REELS'"
            elif media_type == "posts":
                query += " AND media_type = 'IMAGE'"
            elif media_type == "carousels":
                query += " AND media_type = 'CAROUSEL_ALBUM'"
            elif media_type == "trial":
                query += " AND is_shared_to_feed = 0"

        if search:
            query += " AND LOWER(caption) LIKE ?"
            params.append(f"%{search.lower()}%")

        direction = "ASC" if sort == "asc" else "DESC"
        query += f" ORDER BY timestamp {direction}"

        cursor = self.conn.execute(query, params)
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_cache_info(self) -> dict:
        """Get cache metadata."""
        cursor = self.conn.execute("SELECT COUNT(*) FROM media_cache")
        count = cursor.fetchone()[0]
        cursor = self.conn.execute("SELECT value FROM cache_meta WHERE key = 'last_full_sync'")
        row = cursor.fetchone()
        last_sync = row[0] if row else None
        return {"count": count, "last_sync": last_sync}

    def is_cache_populated(self) -> bool:
        """Check if we've done at least one full sync."""
        cursor = self.conn.execute("SELECT value FROM cache_meta WHERE key = 'last_full_sync'")
        return cursor.fetchone() is not None

    def mark_dm_done(self, comment_id: str):
        """Mark a replied comment as DM'd/handled."""
        self.conn.execute(
            "UPDATE replied_comments SET dm_done = 1 WHERE comment_id = ?",
            (comment_id,),
        )
        self.conn.commit()

    def was_replied(self, comment_id: str) -> bool:
        cursor = self.conn.execute(
            "SELECT 1 FROM replied_comments WHERE comment_id = ?", (comment_id,)
        )
        return cursor.fetchone() is not None

    def record_reply(
        self,
        comment_id: str,
        media_id: str,
        username: str,
        comment_text: str,
        reply_text: str,
        matched_keyword: str,
    ):
        self.conn.execute(
            """INSERT OR IGNORE INTO replied_comments
               (comment_id, media_id, username, comment_text, reply_text, matched_keyword, replied_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                comment_id,
                media_id,
                username,
                comment_text,
                reply_text,
                matched_keyword,
                datetime.utcnow().isoformat(),
            ),
        )
        self.conn.commit()

    def track_media(self, media_id: str, caption: str = "", media_type: str = ""):
        self.conn.execute(
            """INSERT OR IGNORE INTO monitored_media
               (media_id, caption, media_type, added_at) VALUES (?, ?, ?, ?)""",
            (media_id, caption, media_type, datetime.utcnow().isoformat()),
        )
        self.conn.commit()

    def get_stats(self) -> dict:
        total = self.conn.execute(
            "SELECT COUNT(*) FROM replied_comments"
        ).fetchone()[0]
        by_keyword = self.conn.execute(
            "SELECT matched_keyword, COUNT(*) FROM replied_comments GROUP BY matched_keyword"
        ).fetchall()
        media_count = self.conn.execute(
            "SELECT COUNT(*) FROM monitored_media"
        ).fetchone()[0]
        return {
            "total_replies": total,
            "by_keyword": dict(by_keyword),
            "media_monitored": media_count,
        }

    def log(self, level: str, message: str, media_id: str = "", details: dict = None):
        import json as _json
        details_str = _json.dumps(details, ensure_ascii=False) if details else None
        self.conn.execute(
            "INSERT INTO bot_logs (timestamp, level, media_id, message, details) VALUES (?, ?, ?, ?, ?)",
            (datetime.utcnow().isoformat(), level, media_id, message, details_str),
        )
        self.conn.commit()
        print(f"  [{level}] {message}")

    def log_openai_usage(self, call_type: str, response, model: str = "", media_id: str = ""):
        """Log token usage for one OpenAI call so spend can be traced per-feature in
        the Logs tab, instead of only showing up as a lump sum on OpenAI's dashboard.
        `response` is the raw OpenAI SDK response object; safe no-op if usage is missing."""
        usage = getattr(response, "usage", None)
        if not usage:
            return
        try:
            self.log(
                "OPENAI_USAGE",
                f"{call_type}: {usage.total_tokens} tokens "
                f"({usage.prompt_tokens} in / {usage.completion_tokens} out)",
                media_id=media_id,
                details={
                    "call_type": call_type,
                    "model": model,
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "total_tokens": usage.total_tokens,
                },
            )
        except Exception:
            pass  # never let usage logging break the actual AI call path

    def get_logs(self, limit: int = 50, offset: int = 0) -> list:
        cursor = self.conn.execute(
            "SELECT timestamp, level, media_id, message, details FROM bot_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [
            {"time": r[0], "level": r[1], "media_id": r[2], "message": r[3], "details": r[4]}
            for r in cursor.fetchall()
        ]

    def clear_logs(self):
        self.conn.execute("DELETE FROM bot_logs")
        self.conn.commit()

    def trim_logs(self, days: int = 7):
        """Delete logs older than N days."""
        cutoff = (datetime.utcnow() - __import__("datetime").timedelta(days=days)).isoformat()
        cursor = self.conn.execute("DELETE FROM bot_logs WHERE timestamp < ?", (cutoff,))
        self.conn.commit()
        return cursor.rowcount

    # --- CTA Detection ---

    def run_cta_detection(self, media_list: list = None) -> int:
        """Scan captions and populate detected_ctas. If media_list is None, scan all
        cached media that hasn't been scanned yet (cta_scanned = 0) — a caption with no
        CTA still gets marked scanned so it isn't re-sent to OpenAI on every sync."""
        from reply_engine import detect_ctas_in_caption
        if media_list is None:
            cursor = self.conn.execute(
                "SELECT media_id, caption FROM media_cache WHERE archived = 0 AND cta_scanned = 0"
            )
            media_list = [{"media_id": r[0], "caption": r[1]} for r in cursor.fetchall()]
        count = 0
        for m in media_list:
            ctas = detect_ctas_in_caption(m.get("caption", ""), tracker=self)
            for cta in ctas:
                self.upsert_detected_cta(m["media_id"], cta["keyword"], cta["verb"])
                count += 1
            self.conn.execute(
                "UPDATE media_cache SET cta_scanned = 1 WHERE media_id = ?", (m["media_id"],)
            )
        self.conn.commit()
        return count

    def upsert_detected_cta(self, media_id: str, keyword: str, verb: str = "comment"):
        """Insert or update a detected CTA. Does NOT overwrite manual overrides."""
        now = datetime.utcnow().isoformat()
        self.conn.execute(
            """INSERT INTO detected_ctas (media_id, keyword, verb, detected_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(media_id, keyword) DO UPDATE SET
                 verb = excluded.verb,
                 detected_at = excluded.detected_at
               WHERE override IS NULL""",
            (media_id, keyword, verb, now),
        )
        self.conn.commit()

    def set_cta_override(self, media_id: str, keyword: str, override: str):
        """Set manual override: 'disabled' or 'enabled' or None (restore auto)."""
        self.conn.execute(
            "UPDATE detected_ctas SET override = ? WHERE media_id = ? AND keyword = ?",
            (override, media_id, keyword),
        )
        self.conn.commit()

    def get_auto_enabled_media(self) -> list:
        """Get all media with active (non-disabled) CTAs."""
        cursor = self.conn.execute(
            """SELECT d.media_id, d.keyword, d.verb, m.caption, m.permalink
               FROM detected_ctas d
               LEFT JOIN media_cache m ON d.media_id = m.media_id
               WHERE d.override IS NULL OR d.override = 'enabled'
               ORDER BY d.detected_at DESC"""
        )
        columns = ["media_id", "keyword", "verb", "caption", "permalink"]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_cta_for_media(self, media_id: str) -> list:
        """Get detected CTAs for a specific media item."""
        cursor = self.conn.execute(
            "SELECT keyword, verb, override FROM detected_ctas WHERE media_id = ?",
            (media_id,),
        )
        return [{"keyword": r[0], "verb": r[1], "override": r[2]} for r in cursor.fetchall()]

    def get_detected_cta_map(self) -> dict:
        """Get all detected CTAs grouped by media_id."""
        cursor = self.conn.execute("SELECT media_id, keyword, verb, override FROM detected_ctas")
        result = {}
        for row in cursor.fetchall():
            result.setdefault(row[0], []).append({"keyword": row[1], "verb": row[2], "override": row[3]})
        return result

    # --- DM Templates ---

    def get_templates(self, tag: str = None) -> list:
        """Get all DM templates, optionally filtered by tag."""
        if tag:
            cursor = self.conn.execute(
                "SELECT * FROM dm_templates WHERE ',' || LOWER(tags) || ',' LIKE ? ORDER BY use_count DESC, updated_at DESC",
                (f"%,{tag.lower()},%",),
            )
        else:
            cursor = self.conn.execute(
                "SELECT * FROM dm_templates ORDER BY use_count DESC, updated_at DESC"
            )
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_template(self, template_id: int) -> dict:
        cursor = self.conn.execute("SELECT * FROM dm_templates WHERE id = ?", (template_id,))
        row = cursor.fetchone()
        if not row:
            return None
        columns = [desc[0] for desc in cursor.description]
        return dict(zip(columns, row))

    def add_template(self, title: str, body: str, tags: str = "") -> int:
        now = datetime.utcnow().isoformat()
        cursor = self.conn.execute(
            "INSERT INTO dm_templates (title, body, tags, use_count, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?)",
            (title, body, tags, now, now),
        )
        self.conn.commit()
        return cursor.lastrowid

    def update_template(self, template_id: int, title: str, body: str, tags: str = ""):
        now = datetime.utcnow().isoformat()
        self.conn.execute(
            "UPDATE dm_templates SET title = ?, body = ?, tags = ?, updated_at = ? WHERE id = ?",
            (title, body, tags, now, template_id),
        )
        self.conn.commit()

    def delete_template(self, template_id: int):
        self.conn.execute("DELETE FROM dm_templates WHERE id = ?", (template_id,))
        self.conn.commit()

    def increment_template_use(self, template_id: int):
        self.conn.execute(
            "UPDATE dm_templates SET use_count = use_count + 1 WHERE id = ?",
            (template_id,),
        )
        self.conn.commit()

    def match_templates_by_keyword(self, keyword: str) -> list:
        """Find all templates matching a keyword (checks tags). Exact matches first, then partial."""
        keyword = keyword.lower().strip()
        templates = self.get_templates()
        exact = []
        partial = []
        for t in templates:
            tags = [tag.strip().lower() for tag in t.get("tags", "").split(",") if tag.strip()]
            if keyword in tags:
                exact.append(t)
            elif any(_tag_matches_keyword(tag, keyword) for tag in tags):
                partial.append(t)
        return exact + partial

    # --- Insights Storage ---

    def store_daily_insights(self, data_points: list):
        """Upsert daily insight rows. Each item: {date, metric, value, breakdown_key}."""
        now = datetime.utcnow().isoformat()
        for dp in data_points:
            self.conn.execute(
                """INSERT OR REPLACE INTO insights_daily
                   (date, metric, value, breakdown_key, fetched_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (dp["date"], dp["metric"], dp["value"], dp.get("breakdown_key", ""), now),
            )
        self.conn.commit()

    def store_media_insights(self, media_id: str, metrics_list: list):
        """Upsert per-media insight rows and store daily snapshot. Each item: {metric, value, breakdown_key}."""
        now = datetime.utcnow().isoformat()
        today = datetime.utcnow().strftime("%Y-%m-%d")
        for m in metrics_list:
            self.conn.execute(
                """INSERT OR REPLACE INTO insights_media
                   (media_id, metric, value, breakdown_key, fetched_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (media_id, m["metric"], m["value"], m.get("breakdown_key", ""), now),
            )
            # Store 4x-daily snapshot (only totals, not breakdowns)
            if not m.get("breakdown_key"):
                # 6-hour quarters: 00, 06, 12, 18
                quarter = f"{(datetime.utcnow().hour // 6) * 6:02d}"
                snapshot_key = f"{today} {quarter}"
                self.conn.execute(
                    """INSERT OR REPLACE INTO insights_media_history
                       (media_id, metric, value, snapshot_date)
                       VALUES (?, ?, ?, ?)""",
                    (media_id, m["metric"], m["value"], snapshot_key),
                )
        self.conn.commit()

    def store_audience_data(self, breakdown: str, results: list, timeframe: str = "last_30_days"):
        """Replace all rows for a breakdown+timeframe. Each item: {dimension, value}."""
        now = datetime.utcnow().isoformat()
        self.conn.execute(
            "DELETE FROM insights_audience WHERE breakdown = ? AND timeframe = ?",
            (breakdown, timeframe),
        )
        for r in results:
            self.conn.execute(
                """INSERT INTO insights_audience
                   (breakdown, dimension, value, timeframe, fetched_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (breakdown, r["dimension"], r["value"], timeframe, now),
            )
        self.conn.commit()

    # --- Insights Queries ---

    def get_overview_stats(self, since_date: str, until_date: str) -> dict:
        """Sum account-level metrics over a date range. Returns {reached, engaged, follows, unfollows}."""
        result = {}
        for metric, key in [("reach", "reached"), ("accounts_engaged", "engaged"),
                            ("follows", "follows"), ("unfollows", "unfollows")]:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(value), 0) FROM insights_daily WHERE metric = ? AND breakdown_key = '' AND date >= ? AND date <= ?",
                (metric, since_date, until_date),
            ).fetchone()
            result[key] = row[0]
        return result

    def get_daily_reach(self, since_date: str, until_date: str) -> list:
        """Daily reach values for bar chart."""
        cursor = self.conn.execute(
            "SELECT date, value FROM insights_daily WHERE metric = 'reach' AND breakdown_key = '' AND date >= ? AND date <= ? ORDER BY date",
            (since_date, until_date),
        )
        return [{"date": r[0], "value": r[1]} for r in cursor.fetchall()]

    def get_content_breakdown(self, since_date: str, until_date: str) -> dict:
        """Reach/likes/comments summed by content type (REELS/POST/STORY)."""
        result = {}
        cursor = self.conn.execute(
            """SELECT breakdown_key, metric, SUM(value)
               FROM insights_daily
               WHERE breakdown_key IN ('REELS', 'POST', 'STORY')
                 AND date >= ? AND date <= ?
               GROUP BY breakdown_key, metric""",
            (since_date, until_date),
        )
        for row in cursor.fetchall():
            bk, metric, val = row
            result.setdefault(bk, {})
            result[bk][metric] = val
        # Add counts from media_cache
        for mpt in ["REELS", "POST", "STORY"]:
            media_type_filter = "media_product_type = 'REELS'" if mpt == "REELS" else (
                "media_type = 'IMAGE' AND media_product_type != 'REELS'" if mpt == "POST" else
                "media_product_type = 'STORY'"
            )
            count_row = self.conn.execute(
                f"SELECT COUNT(*) FROM media_cache WHERE {media_type_filter} AND timestamp >= ? AND timestamp <= ? AND archived = 0",
                (since_date, until_date),
            ).fetchone()
            result.setdefault(mpt, {})
            result[mpt]["count"] = count_row[0]
        return result

    def get_top_media(self, sort_by: str = "reach", limit: int = 12, order_recent: bool = False) -> list:
        """Top media by a metric, joined with media_cache for thumbnails/captions."""
        if order_recent:
            cursor = self.conn.execute(
                """SELECT DISTINCT im.media_id, 0 as sort_value,
                          mc.caption, mc.thumbnail_url, mc.media_url, mc.permalink,
                          mc.media_product_type, mc.timestamp, mc.is_shared_to_feed
                   FROM insights_media im
                   JOIN media_cache mc ON im.media_id = mc.media_id
                   WHERE im.breakdown_key = '' AND mc.archived = 0
                   GROUP BY im.media_id
                   ORDER BY mc.timestamp DESC
                   LIMIT ?""",
                (limit,),
            )
        else:
            cursor = self.conn.execute(
                """SELECT im.media_id, im.value,
                          mc.caption, mc.thumbnail_url, mc.media_url, mc.permalink,
                          mc.media_product_type, mc.timestamp, mc.is_shared_to_feed
                   FROM insights_media im
                   JOIN media_cache mc ON im.media_id = mc.media_id
                   WHERE im.metric = ? AND im.breakdown_key = '' AND mc.archived = 0
                   ORDER BY im.value DESC
                   LIMIT ?""",
                (sort_by, limit),
            )
        columns = ["media_id", "sort_value", "caption", "thumbnail_url", "media_url",
                    "permalink", "media_product_type", "timestamp", "is_shared_to_feed"]
        results = [dict(zip(columns, row)) for row in cursor.fetchall()]
        for item in results:
            item["is_trial"] = item.pop("is_shared_to_feed") == 0
            metrics_cursor = self.conn.execute(
                "SELECT metric, value FROM insights_media WHERE media_id = ? AND breakdown_key = ''",
                (item["media_id"],),
            )
            item["metrics"] = dict(metrics_cursor.fetchall())
        return results

    def get_reach_by_follow_type(self, since_date: str, until_date: str) -> dict:
        """Followers vs non-followers reach totals."""
        result = {"follower": 0, "nonfollower": 0}
        cursor = self.conn.execute(
            "SELECT breakdown_key, SUM(value) FROM insights_daily WHERE metric = 'reach' AND breakdown_key IN ('follower', 'nonfollower') AND date >= ? AND date <= ? GROUP BY breakdown_key",
            (since_date, until_date),
        )
        for row in cursor.fetchall():
            result[row[0]] = row[1]
        return result

    def get_engaged_breakdown(self, since_date: str, until_date: str) -> dict:
        """Engagement by action type."""
        result = {}
        for metric in ["likes", "comments", "shares", "saved"]:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(value), 0) FROM insights_daily WHERE metric = ? AND breakdown_key = '' AND date >= ? AND date <= ?",
                (metric, since_date, until_date),
            ).fetchone()
            result[metric] = row[0]
        return result

    def get_audience(self, breakdown: str, timeframe: str = "last_30_days") -> list:
        """Audience demographics sorted by value descending."""
        cursor = self.conn.execute(
            "SELECT dimension, value FROM insights_audience WHERE breakdown = ? AND timeframe = ? ORDER BY value DESC",
            (breakdown, timeframe),
        )
        return [{"dimension": r[0], "value": r[1]} for r in cursor.fetchall()]

    def get_media_deep_dive(self, media_id: str) -> dict:
        """All metrics for a single media item."""
        cursor = self.conn.execute(
            "SELECT metric, value, breakdown_key FROM insights_media WHERE media_id = ?",
            (media_id,),
        )
        result = {"totals": {}, "breakdowns": {}}
        for row in cursor.fetchall():
            metric, value, bk = row
            if bk == "":
                result["totals"][metric] = value
            else:
                result["breakdowns"].setdefault(metric, {})[bk] = value
        # Add caption, permalink, and trial status from media_cache
        mc = self.conn.execute(
            "SELECT caption, permalink, media_product_type, timestamp, is_shared_to_feed FROM media_cache WHERE media_id = ?",
            (media_id,),
        ).fetchone()
        if mc:
            result["caption"] = mc[0]
            result["permalink"] = mc[1]
            result["media_product_type"] = mc[2]
            result["timestamp"] = mc[3]
            result["is_trial"] = mc[4] == 0
        return result

    def get_media_history(self, media_id: str) -> list:
        """Daily metric snapshots for a media item, for the over-time chart."""
        cursor = self.conn.execute(
            """SELECT snapshot_date, metric, value
               FROM insights_media_history
               WHERE media_id = ?
               ORDER BY snapshot_date""",
            (media_id,),
        )
        # Group by date
        by_date = {}
        for row in cursor.fetchall():
            date, metric, value = row
            by_date.setdefault(date, {})[metric] = value
        return [{"date": d, **metrics} for d, metrics in sorted(by_date.items())]

    def dismiss_promote(self, media_id: str):
        """Suppress the Promote badge for a media item."""
        self.conn.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES (?, ?)",
            (f"promote_dismissed_{media_id}", "1"),
        )
        self.conn.commit()

    def is_keywords_paused(self) -> bool:
        """Check if keyword replies are paused."""
        row = self.conn.execute(
            "SELECT value FROM cache_meta WHERE key = 'keywords_paused'"
        ).fetchone()
        return row is not None and row[0] == "1"

    def set_keywords_paused(self, paused: bool):
        """Pause or resume keyword replies."""
        self.conn.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('keywords_paused', ?)",
            ("1" if paused else "0",),
        )
        self.conn.commit()

    def is_promote_dismissed(self, media_id: str) -> bool:
        """Check if Promote badge was dismissed for a media item."""
        row = self.conn.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?", (f"promote_dismissed_{media_id}",)
        ).fetchone()
        return row is not None

    def get_dismissed_promotes(self) -> set:
        """Get all media IDs with dismissed Promote badges."""
        cursor = self.conn.execute(
            "SELECT key FROM cache_meta WHERE key LIKE 'promote_dismissed_%'"
        )
        return set(row[0].replace("promote_dismissed_", "") for row in cursor.fetchall())

    def detect_plateaued_trials(self) -> list:
        """Detect Trial reels where engagement has plateaued.
        Returns list of media_ids that should get the 'Promote' badge."""
        # Get all Trial reels with history data
        cursor = self.conn.execute(
            """SELECT DISTINCT h.media_id
               FROM insights_media_history h
               JOIN media_cache mc ON h.media_id = mc.media_id
               WHERE mc.is_shared_to_feed = 0 AND mc.archived = 0"""
        )
        trial_ids = [r[0] for r in cursor.fetchall()]

        # Exclude dismissed ones
        dismissed = self.get_dismissed_promotes()
        trial_ids = [mid for mid in trial_ids if mid not in dismissed]

        plateaued = []
        for media_id in trial_ids:
            history = self.get_media_history(media_id)
            if len(history) < 6:  # Need 3+ days of data
                continue

            # Compute deltas for each metric
            weights = {"views": 0.35, "reach": 0.35, "shares": 0.20, "likes": 0.10}
            weighted_score = 0.0
            metrics_checked = 0

            for metric, weight in weights.items():
                values = [h.get(metric, 0) for h in history]
                deltas = [values[i] - values[i-1] for i in range(1, len(values))]
                deltas = [max(d, 0) for d in deltas]  # ignore negative deltas (data corrections)

                if not deltas or max(deltas) == 0:
                    # No growth at all — counts as fully plateaued
                    weighted_score += 0
                    metrics_checked += 1
                    continue

                # Early rate: first 4 deltas (first ~2 days)
                early = deltas[:4]
                early_rate = sum(early) / len(early) if early else 0

                # Recent rate: last 4 deltas
                recent = deltas[-4:]
                recent_rate = sum(recent) / len(recent) if recent else 0

                # Handle case where early rate is 0 but recent has growth (late bloomer)
                if early_rate == 0:
                    ratio = 1.0 if recent_rate > 0 else 0.0
                else:
                    ratio = recent_rate / early_rate

                weighted_score += ratio * weight
                metrics_checked += 1

            if metrics_checked > 0 and weighted_score < 0.15:
                plateaued.append(media_id)

        return plateaued

    def compute_trending_scores(self, limit: int = 60, sort_mode: str = "hot") -> list:
        """Compute trending scores for all media based on recent growth.
        sort_mode='hot': rank by raw momentum (highest absolute growth/day).
        sort_mode='viral': rank by acceleration (speeding up the fastest).
        Normalizes deltas by time gaps to avoid inflated scores from missing snapshots."""
        # Get all media with history data
        cursor = self.conn.execute(
            """SELECT DISTINCT h.media_id
               FROM insights_media_history h
               JOIN media_cache mc ON h.media_id = mc.media_id
               WHERE mc.archived = 0"""
        )
        all_ids = [r[0] for r in cursor.fetchall()]

        weights = {"views": 0.35, "reach": 0.35, "shares": 0.20, "likes": 0.10}
        scored = []

        for media_id in all_ids:
            history = self.get_media_history(media_id)
            if len(history) < 4:  # Need 2+ days of data
                continue

            # Parse snapshot dates to compute hours between each pair
            dates = []
            for h in history:
                d = h["date"]  # format: "2026-05-22 06" or "2026-05-22 18"
                parts = d.split(" ")
                day_parts = parts[0].split("-")
                hour = int(parts[1]) if len(parts) > 1 else 0
                from datetime import datetime as _dt
                dates.append(_dt(int(day_parts[0]), int(day_parts[1]), int(day_parts[2]), hour))

            # Compute hours between consecutive snapshots
            hours_between = []
            for i in range(1, len(dates)):
                diff = (dates[i] - dates[i - 1]).total_seconds() / 3600
                hours_between.append(max(diff, 1))  # floor at 1h to avoid division by zero

            weighted_recent_rate = 0.0
            weighted_accel_ratio = 0.0
            metrics_checked = 0

            for metric, weight in weights.items():
                values = [h.get(metric, 0) for h in history]
                # Compute rate per 6h (normalized by actual time gap)
                rates = []
                for i in range(1, len(values)):
                    delta = max(values[i] - values[i - 1], 0)
                    rate_per_6h = delta / hours_between[i - 1] * 6
                    rates.append(rate_per_6h)

                if not rates:
                    metrics_checked += 1
                    continue

                # Recent rate: last 4 rates (or all if fewer)
                recent = rates[-4:]
                recent_rate = sum(recent) / len(recent) if recent else 0

                # Early rate: everything before the last 4
                early = rates[:-4] if len(rates) > 4 else rates[:len(rates) // 2]
                early_rate = sum(early) / len(early) if early else 0

                # Acceleration ratio (for secondary sort)
                if early_rate > 0:
                    accel = recent_rate / early_rate
                else:
                    accel = 2.0 if recent_rate > 0 else 0.0

                weighted_recent_rate += recent_rate * weight
                weighted_accel_ratio += accel * weight
                metrics_checked += 1

            if metrics_checked > 0 and weighted_recent_rate > 0:
                scored.append({
                    "media_id": media_id,
                    "trending_score": weighted_recent_rate * 4,  # 4 snapshots/day = per-day rate
                    "accel_ratio": weighted_accel_ratio,
                })

        return self._enrich_scored(scored, sort_mode, limit)

    def _enrich_scored(self, scored, sort_mode, limit):
        """Sort, slice, and enrich scored media with cache data."""
        if sort_mode == "viral":
            # Viral: acceleration ratio primary, momentum as tiebreaker
            # Floor: exclude reels with < 100/day momentum (noise filter)
            scored = [s for s in scored if s["trending_score"] >= 100]
            scored.sort(key=lambda x: (x["accel_ratio"], x["trending_score"]), reverse=True)
        else:
            # Hot: raw momentum primary, acceleration as tiebreaker
            scored.sort(key=lambda x: (x["trending_score"], x["accel_ratio"]), reverse=True)
        scored = scored[:limit]

        # Enrich with media_cache data and all metrics (same shape as get_top_media)
        results = []
        for item in scored:
            row = self.conn.execute(
                """SELECT mc.caption, mc.thumbnail_url, mc.media_url, mc.permalink,
                          mc.media_product_type, mc.timestamp, mc.is_shared_to_feed
                   FROM media_cache mc WHERE mc.media_id = ? AND mc.archived = 0""",
                (item["media_id"],),
            ).fetchone()
            if not row:
                continue
            cols = ["caption", "thumbnail_url", "media_url", "permalink",
                    "media_product_type", "timestamp", "is_shared_to_feed"]
            entry = dict(zip(cols, row))
            entry["media_id"] = item["media_id"]
            entry["sort_value"] = item["trending_score"]
            entry["trending_score"] = item["trending_score"]
            entry["accel_ratio"] = item["accel_ratio"]
            entry["is_trial"] = entry.pop("is_shared_to_feed") == 0
            # Fetch all metrics for this media
            metrics_cursor = self.conn.execute(
                "SELECT metric, value FROM insights_media WHERE media_id = ? AND breakdown_key = ''",
                (item["media_id"],),
            )
            entry["metrics"] = dict(metrics_cursor.fetchall())
            results.append(entry)

        return results

    def get_follower_growth(self, since_date: str, until_date: str) -> list:
        """Daily new followers for the growth chart (from follower_count metric)."""
        cursor = self.conn.execute(
            """SELECT date, value
               FROM insights_daily
               WHERE metric = 'follower_count' AND breakdown_key = ''
                 AND date >= ? AND date <= ?
               ORDER BY date""",
            (since_date, until_date),
        )
        return [{"date": r[0], "new_followers": r[1]} for r in cursor.fetchall()]

    def get_follow_series(self, since_date: str, until_date: str) -> dict:
        """Daily follows, unfollows and measured follower totals, as
        {metric: {date: value}} for metrics follows / unfollows / followers_total."""
        out = {"follows": {}, "unfollows": {}, "followers_total": {}}
        for date, metric, value in self.conn.execute(
            """SELECT date, metric, value FROM insights_daily
               WHERE metric IN ('follows', 'unfollows', 'followers_total') AND breakdown_key = ''
                 AND date >= ? AND date <= ?""",
            (since_date, until_date),
        ):
            out[metric][date] = value
        return out

    def get_insights_cache_age(self) -> int:
        """Seconds since last insights fetch, or None if never fetched."""
        row = self.conn.execute(
            "SELECT value FROM cache_meta WHERE key = 'insights_fetched_at'"
        ).fetchone()
        if not row:
            return None
        fetched = datetime.fromisoformat(row[0])
        return int((datetime.utcnow() - fetched).total_seconds())

    def set_insights_cache_time(self):
        """Record that insights were just fetched."""
        self.conn.execute(
            "INSERT OR REPLACE INTO cache_meta (key, value) VALUES ('insights_fetched_at', ?)",
            (datetime.utcnow().isoformat(),),
        )
        self.conn.commit()

    def close(self):
        self.conn.close()
