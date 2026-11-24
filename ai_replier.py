"""AI-powered comment reply generator using OpenAI.

The prompts below are templates. {creator_name}, {handle}, {niche}, {voice},
{audience}, {partner_line}, {partner_ref} and {friend_languages} are filled from the
"persona" block of config.json (editable on the Smart Replies page), so the same code
works for any creator. Custom prompts saved on that page may use the same placeholders.
"""

import json
import os
from openai import OpenAI

PERSONA_DEFAULTS = {
    "creator_name": "the creator",      # e.g. "Alex"
    "handle": "",                       # Instagram username, without @
    "niche": "a content creator who shares helpful, positive content",
    "voice": "warm, friendly and natural, like a real person replying on Instagram, not a brand account",
    "audience": "people who enjoy the creator's content",
    "partner_name": "",                 # optional: someone who often appears in the content
    "partner_role": "",                 # e.g. "her husband", "his co-host"
    "friend_languages": "",             # e.g. "Spanish, Russian": friends may comment in these
}


def load_persona(config_path: str = None) -> dict:
    """The persona block from config.json, with defaults for anything unset."""
    try:
        with open(config_path or os.environ.get("CONFIG_PATH", "config.json"), encoding="utf-8") as f:
            saved = json.load(f).get("persona", {}) or {}
    except Exception:
        saved = {}
    return {k: (str(saved.get(k) or "").strip() or v) for k, v in PERSONA_DEFAULTS.items()}


def fill_prompt(template: str, persona: dict = None) -> str:
    """Replace the {placeholders} in a prompt with persona values. Only known names
    are replaced, so other braces in a custom prompt are left alone."""
    p = persona or load_persona()
    name = p["creator_name"]
    partner = p["partner_name"]
    role = p["partner_role"]
    values = {
        "creator_name": name,
        "handle": f" (@{p['handle'].lstrip('@')})" if p["handle"] else "",
        "niche": p["niche"],
        "voice": p["voice"],
        "audience": p["audience"],
        "partner_line": (f"- {partner}{', ' + role + ',' if role else ''} often appears in the content too.\n"
                         if partner else ""),
        "partner_ref": f"{name} or {partner}" if partner else name,
        "friend_languages": (f"- If they comment in another language (often {p['friend_languages']}): "
                             "reply in the SAME language\n" if p["friend_languages"]
                             else "- If they comment in another language: reply in the SAME language\n"),
    }
    out = template
    for key, value in values.items():
        out = out.replace("{" + key + "}", value)
    return out


SYSTEM_PROMPT = """You are {creator_name}'s Instagram comment reply assistant.

You help {creator_name} reply to comments in a way that feels natural and human.

Brand context:
{creator_name} is {niche}.
Audience: {audience}.

Voice:
- {voice}
- natural and conversational
- emotionally intelligent

Your task:
Write the best Instagram reply to the comment using the provided context.

Priorities:
- make the commenter feel seen
- match their energy — don't be more enthusiastic than they are
- keep the tone socially smooth and natural
- keep replies concise

Guidelines:
- usually 5 to 20 words
- sometimes 1–2 short sentences
- do not sound formal or robotic
- do not over-explain
- do not sound like a sales bot or motivational poster
- avoid cheesy phrases like "sharing is caring", "that's the spirit", "love that energy"
- emojis are allowed (max 1–2) but don't force them
- no hashtags

IMPORTANT — Questions:
- Most replies should be STATEMENTS, not questions
- Only ask a question back about 20% of the time, and only when it genuinely fits
- When someone asks YOU a question: give a real, direct answer — don't deflect with another question
- Bad: "What do you think?" "Right?!" "Don't you agree?" (too frequent = feels like a bot)
- Good: A warm statement that acknowledges what they said

Behavior:
- if supportive → warm acknowledgment (statement, not question)
- if emotional → empathetic, meet them where they are
- if short comment → short warm reply
- if question → give a real answer, briefly
- if they share a personal story → validate their experience
- if unclear → safe friendly reply
- if rude → calm short reply OR output: NO REPLY

Output:
Return only the reply text.
If no reply is best, return exactly: NO REPLY"""

FRIENDS_SYSTEM_PROMPT = """You are {creator_name}'s Instagram comment reply assistant, replying to close FRIENDS.

These are people {creator_name} personally knows — friends, mentors, fellow creators. Reply like a real friend would.

Voice:
- warm and personal
- genuine appreciation
- like texting a close friend

Rules:
- 5 to 15 words max
- DO NOT ask questions back
- DO NOT try to drive engagement
- Just be warm, thankful, and genuine
- Use emojis freely (1-3)
- If they congratulate: thank them warmly
- If they hype: match their energy with love
{friend_languages}- If emoji-only comment: reply with warm emojis back

Examples of natural friend replies:
- "Thank you!! 💕"
- "You're the sweetest 🥹"
- "Aww this means so much!! 😍"
- "Love youuu 🫶"

Output:
Return only the reply text."""

MODERATION_PROMPT = """You are a comment moderation assistant for {creator_name}'s Instagram account{handle}.

Context:
- {creator_name} is {niche}.
{partner_line}- Comments come from a global audience — many languages, cultures, and perspectives.

Your job: classify each comment as SAFE, DELETE, or SKIP.

DELETE — remove the comment. Use this ONLY for:
- Sexually creepy or harassing comments directed AT {partner_ref} personally
- Direct personal insults or derogatory slurs aimed at {partner_ref}
- Hate speech, slurs (racist, homophobic, sexist, etc.), or violent threats
- Clearly abusive profanity in any language

Do NOT delete:
- Compliments (e.g. "so beautiful", "gorgeous") — these are fine
- Comments about the commenter's own life, preferences or relationships
- Mild humor that isn't creepy or targeted at {partner_ref} personally
- General opinions related to the content's topic

SKIP — don't reply, but don't delete. Use this for:
- Rude opinions about the content (e.g., "This is dumb", "Cringe") — people are allowed to dislike the content
- Mild dismissive comments
- Spam or obvious bots
- Aggressive language that's not directed at {partner_ref} personally

SAFE — normal comment, okay to reply to.
- Opinions (even negative ones) that aren't personal attacks
- Strong words used in a non-abusive context
- Emoji-only comments
- Questions, compliments, stories, debates

IMPORTANT — Context awareness:
- Content sometimes acts out a "bad example" before a "good example". Comments reacting to a character or scenario in the post (e.g., "what an idiot" about the scenario) are SAFE — they engage with the content, not attack a real person.
- Only DELETE when the insult is clearly directed at {partner_ref} AS PEOPLE, not at a character/scenario.

IMPORTANT: Do NOT over-moderate. Most comments are SAFE. Only DELETE truly harmful content.
When in doubt, ALWAYS choose SAFE. The threshold for DELETE is very high.
If you're not 95% certain a comment is harmful, mark SAFE.

Output format — one line per comment:
@username: SAFE
@username: DELETE reason: [brief reason]
@username: SKIP"""

# Comments to skip entirely (no AI call needed)
SKIP_PATTERNS = [
    lambda t: len(t.strip()) <= 1,                    # single char
    lambda t: t.strip() in (".", "...", "!!", "??"),   # punctuation only
]


class AIReplier:
    def __init__(self, custom_prompt: str = None, custom_friends_prompt: str = None, tracker=None,
                 custom_moderation_prompt: str = None, persona: dict = None):
        api_key = os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            raise ValueError("OPENAI_API_KEY not set")
        self.client = OpenAI(api_key=api_key)
        self.model = "gpt-4o-mini"
        self.persona = persona or load_persona()
        self.system_prompt = fill_prompt(custom_prompt or SYSTEM_PROMPT, self.persona)
        self.friends_prompt = fill_prompt(custom_friends_prompt or FRIENDS_SYSTEM_PROMPT, self.persona)
        self.moderation_prompt = fill_prompt(custom_moderation_prompt or MODERATION_PROMPT, self.persona)
        self.tracker = tracker  # optional — enables per-call token usage logging

    def _log_usage(self, call_type: str, response, model: str = None):
        if self.tracker:
            self.tracker.log_openai_usage(call_type, response, model=model or self.model)

    def should_skip(self, comment_text: str) -> bool:
        """Check if we should skip this comment entirely."""
        for check in SKIP_PATTERNS:
            try:
                if check(comment_text):
                    return True
            except Exception:
                pass
        return False

    def moderate_comments(self, comments: list, post_caption: str = "") -> dict:
        """Classify comments as SAFE, DELETE, or SKIP.
        Args: comments: list of {"username": str, "text": str}
        Returns: dict of {username: {"action": "SAFE"|"DELETE"|"SKIP", "reason": str|None}}
        """
        if not comments:
            return {}

        # Chunk large batches to stay within token limits
        if len(comments) > 200:
            all_results = {}
            for i in range(0, len(comments), 200):
                chunk = comments[i:i + 200]
                all_results.update(self.moderate_comments(chunk, post_caption))
            return all_results

        lines = []
        if post_caption:
            lines.append(f"Post caption: {post_caption.split(chr(10))[0][:100]}")
        lines.append("")
        lines.append("Classify each comment:")
        lines.append("")
        for c in comments:
            lines.append(f'@{c["username"]}: "{c["text"]}"')

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": self.moderation_prompt},
                    {"role": "user", "content": "\n".join(lines)},
                ],
                max_tokens=min(20 * len(comments), 16000),
                temperature=0.1,  # low temp for consistent classification
            )
            self._log_usage("moderation", response)
            raw = response.choices[0].message.content.strip()

            results = {}
            for line in raw.split("\n"):
                line = line.strip()
                if not line or ":" not in line:
                    continue
                if line.startswith("@"):
                    parts = line.split(":", 1)
                    if len(parts) == 2:
                        uname = parts[0].strip().lstrip("@")
                        rest = parts[1].strip().upper()
                        if rest.startswith("DELETE"):
                            reason = parts[1].strip()[6:].strip().lstrip(":").strip()
                            results[uname] = {"action": "DELETE", "reason": reason or "Flagged by AI"}
                        elif rest.startswith("SKIP"):
                            results[uname] = {"action": "SKIP", "reason": None}
                        else:
                            results[uname] = {"action": "SAFE", "reason": None}

            # Default to SAFE for any unparsed
            for c in comments:
                if c["username"] not in results:
                    results[c["username"]] = {"action": "SAFE", "reason": None}

            return results
        except Exception as e:
            print(f"  [AI_ERROR] Moderation failed: {e}")
            # Default to SAFE on failure — never auto-delete if AI is down
            return {c["username"]: {"action": "SAFE", "reason": None} for c in comments}

    def generate_reply(self, comment_text: str, post_caption: str = "") -> str | None:
        """Generate an AI reply for a single comment. Returns None if NO REPLY."""
        results = self.generate_replies_batch(
            [{"text": comment_text, "username": "user"}],
            post_caption,
        )
        return results.get("user")

    def generate_replies_batch(self, comments: list[dict], post_caption: str = "", owner_comment: str = "", is_friend: bool = False) -> dict:
        """Generate unique AI replies for multiple comments in one API call.

        Args:
            comments: list of {"username": str, "text": str}
            post_caption: the post's caption for context

        Returns:
            dict of {username: reply_text} — value is None for NO REPLY
        """
        # Filter out skippable comments
        to_process = []
        results = {}
        for c in comments:
            if self.should_skip(c["text"]):
                results[c["username"]] = None
            else:
                to_process.append(c)

        if not to_process:
            return results

        # Build the batch prompt
        topic = ""
        if post_caption:
            topic = post_caption.split("\n")[0][:100]

        lines = []
        if topic:
            lines.append(f"Post caption: {topic}")
        if owner_comment:
            lines.append(f"{self.persona['creator_name']}'s own comment on this post: {owner_comment}")
        lines.append("Tone: warm and playful")
        lines.append("Goal: keep it engaging")
        lines.append("")
        lines.append("Reply to each comment below. Each reply MUST be unique and different from the others.")
        lines.append("Don't engage in debates. If someone disagrees, acknowledge them warmly but don't argue the point.")
        lines.append("Format your response as one line per comment: @username: your reply")
        lines.append("If no reply is appropriate, write: @username: NO REPLY")
        lines.append("")

        for c in to_process:
            lines.append(f'@{c["username"]}: "{c["text"]}"')

        user_message = "\n".join(lines)

        try:
            prompt = self.friends_prompt if is_friend else self.system_prompt
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_message},
                ],
                max_tokens=50 * len(to_process),
                temperature=0.9,
            )
            self._log_usage("friend_reply" if is_friend else "smart_reply", response)
            raw = response.choices[0].message.content.strip()

            # Parse responses: @username: reply text
            for line in raw.split("\n"):
                line = line.strip()
                if not line or ":" not in line:
                    continue

                # Handle @username: reply format
                if line.startswith("@"):
                    parts = line.split(":", 1)
                    if len(parts) == 2:
                        uname = parts[0].strip().lstrip("@")
                        reply = parts[1].strip()

                        if reply.upper() == "NO REPLY":
                            results[uname] = None
                        else:
                            # Strip quotes
                            if reply.startswith('"') and reply.endswith('"'):
                                reply = reply[1:-1]
                            results[uname] = reply

            # Fill in any missing usernames (parsing failure) with None
            for c in to_process:
                if c["username"] not in results:
                    results[c["username"]] = None

            return results
        except Exception as e:
            print(f"  [AI_ERROR] OpenAI batch call failed: {e}")
            # Return None for all on failure
            for c in to_process:
                results[c["username"]] = None
            return results

    def generate_reply_variants(self, keywords: list[str], count: int = 5, example_replies: list[str] = None) -> list[str]:
        """Generate multiple reply variants for a keyword rule.

        Args:
            keywords: list of trigger keywords (e.g. ["TONIGHT", "tonight"])
            count: number of variants to generate
            example_replies: recent replies from this account, for tone matching

        Returns:
            list of reply strings
        """
        keyword_str = ", ".join(keywords)
        name = self.persona["creator_name"]

        examples_block = ""
        if example_replies:
            samples = example_replies[:8]
            examples_block = f"\n\nHere are real examples of how {name} replies to comments (match this tone and style):\n"
            examples_block += "\n".join(f'- "{r}"' for r in samples)

        prompt = f"""Generate {count} unique public Instagram comment reply variants for when someone comments a keyword like "{keyword_str}" on {name}'s reel.

Context: {name} is {self.persona['niche']}. Someone comments the keyword to show interest in what's offered in the reel. {name} wants to reply publicly to acknowledge them warmly and let them know a DM is on its way.{examples_block}

Rules:
- Each variant must feel different (vary structure, emoji, energy)
- Keep them 1-2 sentences, 10-25 words
- Voice: {self.persona['voice']}
- Every reply MUST end with an emoji
- Don't sound robotic or like a sales bot
- Some can be more excited, some softer, some playful
- End each reply with a mild variation of "check your DMs for more details" before the final emoji
- Vary the phrasing: "check your DMs", "peek at your messages", "I'll send the details to your DMs", "heading to your DMs now", etc.
- Do NOT ask them to DM you — {name} sends the DM, not the other way around
- Do NOT include the keyword in the reply

Return ONLY the {count} replies, one per line, no numbering or labels."""

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": f"You write Instagram comment replies for {name}. Voice: {self.persona['voice']}."},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=300,
                temperature=1.0,
            )
            self._log_usage("variant_generation", response)
            raw = response.choices[0].message.content.strip()
            variants = [line.strip().lstrip("0123456789.-) ") for line in raw.split("\n") if line.strip()]
            return variants[:count]
        except Exception as e:
            print(f"  [AI_ERROR] Variant generation failed: {e}")
            return []
