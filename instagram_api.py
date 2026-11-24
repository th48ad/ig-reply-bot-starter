"""Instagram API client using Instagram Graph API (IG Login route)."""

import json
import os
import requests
from dotenv import load_dotenv

load_dotenv()

IG_API_BASE = "https://graph.instagram.com/v25.0"


def _resolve(value: str) -> str:
    """Resolve ${ENV_VAR} placeholders to environment variable values."""
    if value and value.startswith("${") and value.endswith("}"):
        env_key = value[2:-1]
        return os.environ.get(env_key, value)
    return value


class InstagramAPI:
    def __init__(self, config_path: str = "config.json"):
        with open(config_path, encoding="utf-8") as f:
            self.config = json.load(f)

        ig = self.config["instagram"]
        self.access_token = _resolve(ig["access_token"])
        self.account_id = _resolve(ig["instagram_business_account_id"])
        self.app_id = _resolve(ig.get("app_id", ""))
        self.app_secret = _resolve(ig.get("app_secret", ""))
        self.config_path = config_path
        self.api_base = IG_API_BASE

    # Rate limit tracking
    api_call_count = 0
    api_usage_pct = 0

    def _track_usage(self, resp):
        """Parse rate limit headers from API response."""
        InstagramAPI.api_call_count += 1
        import json as _json
        # Try x-app-usage first (User tokens)
        usage = resp.headers.get("x-app-usage", "")
        if usage:
            try:
                data = _json.loads(usage)
                InstagramAPI.api_usage_pct = max(
                    data.get("call_volume", 0),
                    data.get("cpu_time", 0),
                )
                return
            except Exception:
                pass
        # Fall back to x-business-use-case-usage (Business/Page tokens)
        biz_usage = resp.headers.get("x-business-use-case-usage", "")
        if biz_usage:
            try:
                data = _json.loads(biz_usage)
                max_pct = 0
                for entries in data.values():
                    for entry in entries:
                        max_pct = max(max_pct,
                                      entry.get("call_count", 0),
                                      entry.get("total_cputime", 0),
                                      entry.get("total_time", 0))
                InstagramAPI.api_usage_pct = max_pct
            except Exception:
                pass

    def is_throttled(self) -> bool:
        """Check if we should back off. Returns True if usage > 80%."""
        return InstagramAPI.api_usage_pct > 80

    def get_usage(self, refresh: bool = False) -> dict:
        """Return current API usage stats. If refresh=True, makes a lightweight API call first to get real-time usage."""
        if refresh:
            try:
                self._get(self.account_id, params={"fields": "id"})
            except Exception:
                pass
        return {
            "call_count": InstagramAPI.api_call_count,
            "usage_pct": InstagramAPI.api_usage_pct,
        }

    def _get(self, endpoint: str, params: dict = None) -> dict:
        params = params or {}
        params["access_token"] = self.access_token
        params.setdefault("locale", "en_US")
        url = f"{self.api_base}/{endpoint}"
        resp = requests.get(url, params=params, timeout=30)
        self._track_usage(resp)
        resp.raise_for_status()
        return resp.json()

    def _post(self, endpoint: str, data: dict = None) -> dict:
        data = data or {}
        data["access_token"] = self.access_token
        url = f"{self.api_base}/{endpoint}"
        resp = requests.post(url, data=data, timeout=30)
        self._track_usage(resp)
        resp.raise_for_status()
        return resp.json()

    def _save_config(self):
        """Persist current config to disk."""
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.config, f, indent=2, ensure_ascii=False)

    # --- Token Management ---

    def exchange_for_long_lived_token(self, short_lived_token: str) -> str:
        """Exchange a short-lived IG Login token for a long-lived token (60 days)."""
        resp = requests.get(
            "https://graph.instagram.com/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self.app_secret,
                "access_token": short_lived_token,
            },
            timeout=30,
        )
        resp.raise_for_status()
        result = resp.json()
        new_token = result["access_token"]
        expires_in = result.get("expires_in", 5184000)

        self.access_token = new_token
        self.config["instagram"]["access_token"] = new_token
        self._save_config()

        print(f"Token exchanged successfully. Expires in {expires_in // 86400} days.")
        return new_token

    def verify_token(self) -> dict:
        """Check if the current token is valid by making a lightweight API call.
        IG Login tokens don't support debug_token — we verify by calling /me."""
        try:
            info = self.get_account_info()
            if not info.get("username"):
                return {"is_valid": False, "error": "No username returned"}

            # Try refresh to get expires_in (non-destructive — refresh returns new token)
            resp = requests.get(
                "https://graph.instagram.com/refresh_access_token",
                params={"grant_type": "ig_refresh_token", "access_token": self.access_token},
                timeout=30,
            )
            if resp.status_code == 200:
                expires_in = resp.json().get("expires_in", 5184000)
                days_left = expires_in // 86400
                # Update token with the refreshed one
                new_token = resp.json().get("access_token", self.access_token)
                if new_token != self.access_token:
                    self.access_token = new_token
                    self.config["instagram"]["access_token"] = new_token
                    self._save_config()
                    self._update_env(new_token, self.account_id)
            else:
                days_left = 0

            return {
                "is_valid": True,
                "username": info.get("username", "unknown"),
                "days_until_expiry": days_left,
                "scopes": ["instagram_business_basic", "instagram_business_manage_comments",
                           "instagram_business_manage_messages", "instagram_business_manage_insights"],
            }
        except Exception as e:
            return {"is_valid": False, "error": str(e)}

    # --- Media (Reels/Posts) ---

    def get_media(self, limit: int = 25, after_cursor: str = None) -> dict:
        """Get recent media with pagination. Set limit=0 to fetch all.
        Returns dict with 'data' and 'next_cursor' keys."""
        fields = "id,caption,media_type,media_product_type,is_shared_to_feed,timestamp,permalink,thumbnail_url,media_url,like_count,comments_count"
        page_size = min(limit, 50) if limit > 0 else 50
        params = {"fields": fields, "limit": page_size}
        if after_cursor:
            params["after"] = after_cursor

        result = self._get(f"{self.account_id}/media", params=params)
        all_media = result.get("data", [])
        next_cursor = result.get("paging", {}).get("cursors", {}).get("after")
        has_next = "next" in result.get("paging", {})

        if limit == 0:
            # Fetch everything
            while True:
                next_url = result.get("paging", {}).get("next")
                if not next_url:
                    break
                resp = requests.get(next_url, timeout=30)
                resp.raise_for_status()
                result = resp.json()
                all_media.extend(result.get("data", []))
            return {"data": all_media, "next_cursor": None}

        return {
            "data": all_media[:limit] if limit > 0 else all_media,
            "next_cursor": next_cursor if has_next else None,
        }

    # --- Comments ---

    def get_comments(self, media_id: str, limit: int = 100) -> list:
        """Get comments on a specific media item, including who already replied.
        If limit > 100, paginates through all comments up to the limit."""
        all_comments = []
        per_page = min(limit, 100)
        result = self._get(
            f"{media_id}/comments",
            params={
                "fields": "id,text,timestamp,from,parent_id,replies{id,text}",
                "limit": per_page,
            },
        )
        all_comments.extend(result.get("data", []))

        # Paginate if we need more
        while len(all_comments) < limit:
            next_url = result.get("paging", {}).get("next")
            if not next_url:
                break
            import requests as _req
            resp = _req.get(next_url, timeout=30)
            self._track_usage(resp)
            if resp.status_code != 200:
                break
            result = resp.json()
            all_comments.extend(result.get("data", []))

        # Normalize: IG Login returns username under "from", extract to top-level
        for c in all_comments:
            if "from" in c and "username" not in c:
                c["username"] = c["from"].get("username", "unknown")

        return all_comments[:limit]

    def reply_to_comment(self, comment_id: str, message: str) -> dict:
        """Reply to a specific comment."""
        return self._post(
            f"{comment_id}/replies",
            data={"message": message},
        )

    def delete_comment(self, comment_id: str) -> bool:
        """Delete a comment. Returns True on success."""
        url = f"{self.api_base}/{comment_id}"
        resp = requests.delete(url, params={"access_token": self.access_token}, timeout=30)
        self._track_usage(resp)
        return resp.status_code == 200

    # --- Account Info ---

    def get_account_info(self) -> dict:
        """Get basic account info to verify connection."""
        return self._get(
            self.account_id,
            params={"fields": "id,username,name,profile_picture_url,followers_count,media_count"},
        )


    def refresh_if_needed(self, refresh_days_before: int = 7) -> bool:
        """Check token expiry and refresh if it expires within refresh_days_before days."""
        token_info = self.verify_token()
        if not token_info.get("is_valid"):
            print("Token is invalid — cannot refresh. Re-authorize via OAuth.")
            return False

        days_left = token_info.get("days_until_expiry", 999)
        if days_left <= refresh_days_before:
            print(f"Token expires in {days_left} days — refreshing...")
            return self._refresh_token()
        else:
            print(f"Token OK — {days_left} days remaining.")
            return True

    def _refresh_token(self) -> bool:
        """Refresh the current long-lived IG Login token (60-day rolling)."""
        try:
            resp = requests.get(
                "https://graph.instagram.com/refresh_access_token",
                params={
                    "grant_type": "ig_refresh_token",
                    "access_token": self.access_token,
                },
                timeout=30,
            )
            resp.raise_for_status()
            result = resp.json()
            new_token = result["access_token"]
            expires_in = result.get("expires_in", 5184000)

            self.access_token = new_token
            self.config["instagram"]["access_token"] = new_token
            self._save_config()
            self._update_env(new_token, self.account_id)

            print(f"Token refreshed. Expires in {expires_in // 86400} days.")
            return True
        except Exception as e:
            print(f"Token refresh failed: {e}")
            return False

    # --- Insights ---

    def get_daily_reach(self, since_ts: int, until_ts: int) -> dict:
        """Fetch daily reach time series (for bar chart).
        Returns values[] array with {value, end_time} per day."""
        return self._get(
            f"{self.account_id}/insights",
            params={"metric": "reach", "period": "day", "since": since_ts, "until": until_ts},
        )

    def get_account_totals(self, metrics: list, since_ts: int, until_ts: int, breakdown: str = None) -> dict:
        """Fetch account-level total_value metrics for a date range.
        metrics: ['accounts_engaged', 'follows_and_unfollows', 'likes', 'comments', 'shares', 'saves', ...]
        Use breakdown='follow_type' or 'media_product_type' for splits."""
        params = {
            "metric": ",".join(metrics),
            "period": "day",
            "metric_type": "total_value",
            "since": since_ts,
            "until": until_ts,
        }
        if breakdown:
            params["breakdown"] = breakdown
        return self._get(f"{self.account_id}/insights", params=params)

    def get_follower_demographics(self, breakdown: str, timeframe: str = "last_30_days") -> dict:
        """Fetch follower demographics. breakdown: 'city', 'country', 'age', or 'gender'."""
        return self._get(
            f"{self.account_id}/insights",
            params={
                "metric": "follower_demographics",
                "period": "lifetime",
                "metric_type": "total_value",
                "timeframe": timeframe,
                "breakdown": breakdown,
            },
        )

    def get_media_insights(self, media_id: str) -> dict:
        """Fetch per-post insights. Note: follows/profile_visits not available for Reels."""
        return self._get(
            f"{media_id}/insights",
            params={"metric": "views,reach,likes,comments,shares,saved"},
        )

    def _update_env(self, token: str, account_id: str):
        """Update .env file with new token and account ID."""
        import re
        env_path = os.path.join(os.path.dirname(self.config_path) or ".", ".env")
        if os.path.exists(env_path):
            with open(env_path) as f:
                env_content = f.read()
            env_content = re.sub(r"IG_ACCESS_TOKEN=.*", f"IG_ACCESS_TOKEN={token}", env_content)
            env_content = re.sub(r"IG_ACCOUNT_ID=.*", f"IG_ACCOUNT_ID={account_id}", env_content)
            with open(env_path, "w") as f:
                f.write(env_content)
