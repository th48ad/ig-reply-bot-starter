"""Comment matching and auto-reply engine with per-reel rules and auto-CTA detection."""

import json
import os
import random
import re

from openai import OpenAI
from instagram_api import InstagramAPI
from tracker import ReplyTracker


# --- CTA Detection (AI-powered with regex fallback) ---

CTA_AI_PROMPT = """You are a CTA (Call-to-Action) keyword detector for Instagram captions.

Given a caption, determine if the creator is asking followers to comment a specific keyword to receive something (DM, link, prompt, freebie, etc.).

Rules:
- Only detect EXPLICIT call-to-action keywords (e.g., "Comment WHO", "Write QUESTIONS", "Type LOVE")
- The keyword must be something the user is asked to type in the comments
- Do NOT flag generic engagement ("comment below", "tell me what you think")
- Do NOT flag single characters or common words used in normal sentences

If a CTA keyword is found, respond with ONLY a JSON object:
{"keyword": "THE_KEYWORD", "verb": "comment"}

If no CTA keyword is found, respond with ONLY:
{"keyword": null}

Examples:
- "Comment WHO and I'll send you a prompt" → {"keyword": "WHO", "verb": "comment"}
- "Write «QUESTIONS» in the comments, and I'll send you 10 tips" → {"keyword": "QUESTIONS", "verb": "write"}
- "Drop LOVE to get the full video" → {"keyword": "LOVE", "verb": "drop"}
- "My love and I are so excited to celebrate" → {"keyword": null}
- "Comment below what you think!" → {"keyword": null}
- "Share this with someone who needs it" → {"keyword": null}"""


def detect_ctas_ai(caption: str, tracker=None) -> list:
    """Use OpenAI to detect CTA keywords in a caption. Returns list of dicts or empty list.
    `tracker`, if given, gets per-call token usage logged (bot_logs level OPENAI_USAGE)."""
    if not caption or len(caption) < 10:
        return []

    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        return []

    try:
        client = OpenAI(api_key=api_key)
        response = client.chat.completions.create(
            model="gpt-5-nano",
            messages=[
                {"role": "system", "content": CTA_AI_PROMPT},
                {"role": "user", "content": caption[:500]},
            ],
            max_completion_tokens=100,  # gpt-5-nano: max_tokens is rejected on this model
            reasoning_effort="minimal",  # avoid burning the token budget on hidden reasoning
            # no temperature — gpt-5-nano only supports the default
        )
        if tracker:
            tracker.log_openai_usage("cta_detection", response, model="gpt-5-nano")
        raw = response.choices[0].message.content.strip()

        # Parse JSON response
        data = json.loads(raw)
        if data.get("keyword"):
            return [{"keyword": data["keyword"], "verb": data.get("verb", "comment")}]
        return []
    except Exception:
        return []


# --- CTA Detection (regex fallback) ---

CTA_PATTERN = re.compile(
    r'(?:comment|write|drop|type)\s+'
    r'(?:the\s+word\s+)?'
    r'[\"\u201c\u201d\u2018\u2019\'\u0022\u00ab\u00bb]'
    r'([A-Za-z0-9!@#\s]+?)'
    r'[\"\u201c\u201d\u2018\u2019\'\u0022\u00ab\u00bb]'
    r'[\s\S]{0,30}?(?:and|to|below|&|,)',
    re.IGNORECASE
)

# Unquoted variant: "Comment WHO and..." / "Type READY to..."
# Keyword must be ALL CAPS (2+ chars) to avoid matching normal words
CTA_PATTERN_UNQUOTED = re.compile(
    r'(?i:comment|write|drop|type)\s+'
    r'(?:the\s+word\s+)?'
    r'([A-Z][A-Z0-9]{1,20})'
    r'\s+(?:and|to|below|&|,)',
)

CTA_VERB_PATTERN = re.compile(r'(comment|write|drop|type|say|send)', re.IGNORECASE)


def detect_ctas_in_caption(caption: str, tracker=None) -> list:
    """Extract CTA keywords from a caption.
    Uses AI detection first, falls back to regex if AI unavailable.
    Returns list of {"keyword": "TONIGHT", "verb": "comment"} dicts."""
    if not caption:
        return []

    # Try AI detection first (more accurate, handles edge cases)
    ai_results = detect_ctas_ai(caption, tracker=tracker)
    if ai_results:
        return ai_results

    # Fallback: regex-based detection
    results = []
    seen = set()
    for pattern in (CTA_PATTERN, CTA_PATTERN_UNQUOTED):
        for match in pattern.finditer(caption):
            keyword = match.group(1).strip()
            verb_match = CTA_VERB_PATTERN.match(match.group(0))
            verb = verb_match.group(1).lower() if verb_match else "comment"
            if keyword and len(keyword) >= 2 and len(keyword) <= 30 and keyword.upper() not in seen:
                results.append({"keyword": keyword, "verb": verb})
                seen.add(keyword.upper())
    return results


def _pick_reply(rule: dict) -> str:
    """Pick a reply from a rule, supporting both single 'reply' and multiple 'replies' formats."""
    replies = rule.get("replies", [])
    if replies:
        return random.choice(replies)
    return rule.get("reply", "")


def keyword_as_word(keyword: str, text: str, at_end: bool = False) -> bool:
    """True if `keyword` appears in `text` as a whole word, not inside another
    word: "me" matches "send me!" but not "compliment" or "awesome". A simple
    plural ("compliments" for "compliment") and a stretched last letter
    ("whooo") still count. Both arguments must already be lower-cased if the
    match should ignore case. With at_end, it must be the last word."""
    import re
    keyword = keyword.strip()
    if not keyword:
        return False
    last = re.escape(keyword[-1])
    tail = f"(?:{last})*(?:e?s)?" if keyword[-1].isalpha() else ""
    pattern = r"(?<![^\W_])" + re.escape(keyword) + tail + r"(?![^\W_])"
    if at_end:
        pattern += r"[\W_]*$"
    return re.search(pattern, text) is not None


def match_comment_against_rules(comment_text: str, rules: list) -> tuple:
    """Check if a comment matches any rule.
    Returns (rule_dict, matched_keyword) or (None, None)."""
    for rule in rules:
        case_sensitive = rule.get("case_sensitive", False)
        match_mode = rule.get("match_mode", "contains")
        check_text = comment_text if case_sensitive else comment_text.lower()

        for keyword in rule["keywords"]:
            check_keyword = keyword if case_sensitive else keyword.lower()

            matched = False
            if match_mode == "contains":
                matched = check_keyword in check_text
            elif match_mode == "exact":
                matched = check_keyword == check_text
            elif match_mode == "startswith":
                # Try normal match first, then spaceless match for typos like "to night" → "tonight"
                for ct, ck in [(check_text, check_keyword), (check_text.replace(" ", ""), check_keyword.replace(" ", ""))]:
                    if ct.startswith(ck):
                        rest = ct[len(ck):]
                        if not rest or not rest[0].isalpha():
                            matched = True
                            break
            elif match_mode == "cta_flexible":
                # Match if: starts with keyword (+ repeated last char like "whooo" or punctuation)
                # OR comment is short (<=60 chars) and contains keyword
                # OR comment ends with keyword
                import re
                stripped = check_text.strip()
                if stripped.startswith(check_keyword):
                    rest = stripped[len(check_keyword):]
                    # Allow repeated last char (whooo), punctuation, or nothing
                    last_char = check_keyword[-1] if check_keyword else ""
                    if not rest or not rest[0].isalpha() or all(c == last_char for c in rest):
                        matched = True
                    elif re.match(r'^' + re.escape(last_char) + r'*[^a-z]*$', rest):
                        matched = True
                # Otherwise the keyword must stand as its own word: a plain
                # substring test made "ME" fire on "compliment", "awesome", "come"...
                if not matched and len(stripped) <= 60 and keyword_as_word(check_keyword, stripped):
                    matched = True
                if not matched and keyword_as_word(check_keyword, stripped, at_end=True):
                    matched = True

            if matched:
                return rule, keyword

    return None, None


class ReplyEngine:
    def __init__(self, config_path: str = "config.json", db_path: str = "replies.db"):
        self.api = InstagramAPI(config_path)
        self.tracker = ReplyTracker(db_path)
        self.config_path = config_path
        self._load_config()

    def _load_config(self):
        with open(self.config_path, encoding="utf-8") as f:
            config = json.load(f)

        self.reel_configs = config.get("reel_configs", {})
        self.global_rules = config.get("global_rules", [])
        self.keyword_replies = config.get("keyword_replies", [])
        self.features = config.get("features", {})

        # AI reply settings
        ai = config.get("ai_replies", {})
        self.ai_enabled = ai.get("enabled", False) and os.environ.get("FEATURE_AI_REPLIES", "false").lower() == "true"
        self.ai_max_per_reel = ai.get("max_per_reel_per_poll", 3)
        self.ai_delay_min = ai.get("delay_min_seconds", 30)
        self.ai_delay_max = ai.get("delay_max_seconds", 120)
        self.ai_skip_users = set(u.lower() for u in ai.get("skip_users", []))
        self.ai_friends_list = set(u.lower() for u in ai.get("friends_list", []))

        # Lazy-load AI replier
        self.ai_replier = None
        if self.ai_enabled:
            try:
                from ai_replier import AIReplier, load_persona
                self.ai_replier = AIReplier(custom_prompt=ai.get("system_prompt"),
                                            custom_friends_prompt=ai.get("friends_prompt"),
                                            custom_moderation_prompt=ai.get("moderation_prompt"),
                                            persona=load_persona(self.config_path),
                                            tracker=self.tracker)
            except Exception as e:
                print(f"  [AI] Failed to init: {e}")
                self.ai_enabled = False

    def is_managed_externally(self, media_id: str) -> bool:
        """Whether this reel's keyword comments are handled by another tool (e.g.
        ManyChat), set per reel on its Content page. The bot then sends no keyword
        reply there; other comments still get Smart Replies."""
        return bool(self.reel_configs.get(media_id, {}).get("managed_externally"))

    def get_rules_for_media(self, media_id: str) -> list:
        """Get the rules that apply to a specific media item.
        Priority: per-reel rules > auto-detected CTA with global keyword_replies > legacy global_rules."""
        # Handled by another tool (e.g. ManyChat handles comment-to-DM): suppress ALL
        # of our keyword/CTA replies. Non-keyword comments still fall through to
        # Smart Replies (AI); keyword comments are left alone, see
        # get_keyword_rules_ignoring_managed().
        if self.is_managed_externally(media_id):
            return []
        return self.get_keyword_rules_ignoring_managed(media_id)

    def get_keyword_rules_ignoring_managed(self, media_id: str) -> list:
        """The reel's keyword rules as if it were not managed externally.

        On a managed reel these are never used to reply; they only tell a
        keyword comment (left for the other tool) apart from one Smart Replies should
        answer."""
        reel_cfg = self.reel_configs.get(media_id, {})
        reel_rules = reel_cfg.get("rules", [])
        use_global = reel_cfg.get("use_global_rules", True)
        manually_enabled = reel_cfg.get("enabled", False)

        # If there are per-reel rules, use those (override)
        if reel_rules:
            if use_global:
                return reel_rules + self.global_rules
            return reel_rules

        # Check for auto-detected CTA keywords
        detected = self.tracker.get_cta_for_media(media_id)
        detected_keywords = [
            d["keyword"] for d in detected
            if d["override"] != "disabled"
        ]

        # Build a synthetic rule from detected keywords + global keyword_replies
        if detected_keywords and self.keyword_replies:
            return [{
                "keywords": detected_keywords,
                "replies": self.keyword_replies,
                "reply": self.keyword_replies[0] if self.keyword_replies else "",
                "case_sensitive": False,
                "match_mode": "cta_flexible",
            }]

        # Manually enabled with use_global: return legacy global rules
        if manually_enabled and use_global:
            return self.global_rules

        return []

    def match_comment(self, comment_text: str, media_id: str = None) -> tuple:
        """Match a comment against rules for a specific media item (or global).
        Returns (reply_text, keyword) for backward compatibility."""
        if media_id:
            rules = self.get_rules_for_media(media_id)
        else:
            rules = self.global_rules
        rule, keyword = match_comment_against_rules(comment_text, rules)
        if rule:
            return _pick_reply(rule), keyword
        return None, None
