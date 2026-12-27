#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10,<3.12"
# dependencies = [
#   "gptme @ git+https://github.com/ErikBjare/gptme.git",
#   "openai>=1.0.0",
#   "pyyaml>=6.0.0",
# ]
# [tool.uv]
# exclude-newer = "2024-01-01T00:00:00Z"
# ///
"""
LLM integration for Twitter workflow.

This module handles:
1. Tweet evaluation using LLM
2. Response generation
3. Review assistance
"""

import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    Dict,
    List,
    Literal,
    Tuple,
    Type,
    TypeVar,
    cast,
)

import yaml
from gptme.dirs import get_project_git_dir
from gptme.llm import reply
from gptme.llm.models import get_default_model
from gptme.message import Message
from gptme.prompts import prompt_workspace
from rich.console import Console

# Maximum output tokens for Twitter LLM calls.
# Tweet evaluations/responses need ~200-500 tokens; 4096 is generous.
# This prevents OpenRouter from reserving the model's full max_output (64k for Sonnet)
# against the daily key budget, which causes 402 errors.
# Without this: each request reserves ~$0.96 (64k * $15/M), exhausting a $10/day budget in ~10 requests.
# With this: each request reserves ~$0.06 (4k * $15/M), allowing 160+ requests/day.
TWITTER_MAX_TOKENS = 4096
WRITING_STYLE_CHECK = "Natural writing style"
ORIGINAL_CHECKS = ["Names subject", "Evidence or firsthand experience", "Stands alone"]


# The draft keeps its full review history; the prompt sees only the latest few.
PROMPT_REVIEW_HISTORY = 3

# Same set as workflow._strip_url_trailing_punct: not part of the t.co URL.
URL_TRAILING_PUNCT = ".,!?);:>\"'"


def needs_original_checks(draft: Dict) -> bool:
    """A draft without a reply target publishes as an original, whatever its type.

    A quote wins over a reply target at publication (the target is dropped), so
    it is an original too."""
    return (
        bool(draft.get("quote_tweet_id"))
        or draft.get("type") != "reply"
        or not draft.get("in_reply_to")
    )


def x_weighted_length(text: str) -> int:
    """X's weighted length: URLs weigh 23; code points outside X's weight-1
    ranges weigh 2 (CJK, emoji). Emoji ZWJ sequences are charged per code
    point, which overcounts, never undercounts."""
    rendered = re.sub(
        r"https?://\S+",
        # Trailing sentence punctuation is ordinary text, charged on top of
        # the 23 (matches workflow.count_tweet_chars).
        lambda m: "x" * 23 + m.group(0)[len(m.group(0).rstrip(URL_TRAILING_PUNCT)) :],
        text,
    )
    return sum(
        1
        if (
            ord(char) <= 0x10FF
            or 0x2000 <= ord(char) <= 0x200D
            or 0x2010 <= ord(char) <= 0x201F
            or 0x2032 <= ord(char) <= 0x2037
        )
        else 2
        for char in rendered
    )


class TaskType(Enum):
    """Types of LLM tasks"""

    EVALUATE = "evaluate"
    RESPONSE = "response"
    REVIEW = "review"


@dataclass
class EvaluationResponse:
    """Tweet evaluation response"""

    # always reason first, "LLMs need tokens to think"
    reasoning: str

    relevance: float
    engagement_type: str
    priority: int
    # Valid actions: "respond" (generate reply), "ignore" (skip)
    action: Literal["respond", "ignore"]

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EvaluationResponse":
        action_str = str(data["action"])

        # Validate that action is valid
        if action_str not in ["respond", "ignore"]:
            raise ValueError(f"Invalid action value: {action_str}")

        # Use typing.cast to explicitly tell mypy about the type
        action_literal = cast(Literal["respond", "ignore"], action_str)

        return cls(
            relevance=float(data["relevance"]),
            engagement_type=str(data["engagement_type"]),
            priority=int(data["priority"]),
            action=action_literal,
            reasoning=str(data["reasoning"]),
        )

    @classmethod
    def example(cls) -> "EvaluationResponse":
        """Example for LLM format documentation"""
        return cls(
            reasoning="Not relevant to our interests",
            relevance=0.0,
            engagement_type="none",
            priority=0,
            action="ignore",
        )

    @classmethod
    def default(cls) -> "EvaluationResponse":
        return cls(
            relevance=0.0,
            engagement_type="none",
            priority=0,
            action="ignore",
            reasoning="Error processing LLM response",
        )


def _unescape_literal_newlines(text: str) -> str:
    """Replace literal two-character '\\n' sequences with actual newlines.

    Some LLMs emit JSON where newlines are double-escaped (\\n instead of \n).
    json.loads leaves these as literal backslash-n pairs. This helper fixes
    them so tweets render correctly instead of leaking escape sequences.
    """
    return text.replace("\\n", "\n")


@dataclass
class TweetResponse:
    """Generated tweet response"""

    # always reason first, "LLMs need tokens to think"
    reasoning: str

    text: str
    type: str
    thread_needed: bool
    follow_up: str | None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TweetResponse":
        return cls(
            text=_unescape_literal_newlines(str(data["text"])),
            type=str(data["type"]),
            thread_needed=bool(data["thread_needed"]),
            follow_up=_unescape_literal_newlines(str(data["follow_up"]))
            if data.get("follow_up")
            else None,
            reasoning=str(data["reasoning"]),
        )

    @classmethod
    def example(cls) -> "TweetResponse":
        """Example for LLM format documentation"""
        return cls(
            reasoning="User asked about ActivityWatch features",
            text="Thanks for the question! ActivityWatch...",
            type="reply",
            thread_needed=False,
            follow_up=None,
        )

    @classmethod
    def default(cls) -> "TweetResponse":
        return cls(
            reasoning="Could not parse LLM response",
            text="Error processing response",
            type="reply",
            thread_needed=False,
            follow_up=None,
        )


@dataclass
class ReviewResult:
    """Review criteria result"""

    notes: str
    passed: bool

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ReviewResult":
        # Handle all possible field names for backward compatibility
        pass_value = data.get("passed", data.get("pass_", data.get("pass", False)))
        return cls(
            notes=str(data["notes"]),
            passed=pass_value is True,
        )

    @classmethod
    def example(cls) -> "ReviewResult":
        """Example for LLM format documentation"""
        return cls(
            notes="Clear and helpful",
            passed=True,
        )


@dataclass
class ReviewResponse:
    """Tweet review response"""

    criteria_results: Dict[str, ReviewResult]
    recommendation: str
    improvements: List[str]
    reasoning: str
    editorial_decision: str = "rework"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ReviewResponse":
        return cls(
            criteria_results={
                k: ReviewResult.from_dict(v)
                for k, v in data["criteria_results"].items()
            },
            recommendation=str(data["recommendation"]),
            editorial_decision=str(data.get("editorial_decision", "rework")),
            improvements=[str(i) for i in data["improvements"]],
            reasoning=str(data["reasoning"]),
        )

    @classmethod
    def example(cls) -> "ReviewResponse":
        """Example for LLM format documentation"""
        return cls(
            reasoning="Draft maintains professional tone and adds value",
            criteria_results={
                "professional_tone": ReviewResult.example(),
                WRITING_STYLE_CHECK: ReviewResult.example(),
            },
            recommendation="approve",
            editorial_decision="publish",
            improvements=[],
        )

    @classmethod
    def default(cls) -> "ReviewResponse":
        return cls(
            criteria_results={},
            recommendation="reject",
            improvements=["Error processing review"],
            reasoning="Could not parse LLM response",
        )


ResponseType = EvaluationResponse | TweetResponse | ReviewResponse


# Initialize rich console
console = Console()


def load_config() -> Dict[Any, Any]:
    """Load workflow configuration"""
    config_path = Path(__file__).parent / "config" / "config.yml"
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with config_path.open(encoding="utf-8") as f:
        return cast(Dict[Any, Any], yaml.safe_load(f))


# A possible inherited handle; punctuation ends the candidate prefix.
_REPLY_HANDLE_RE = re.compile(r"\s*@([\w]+)(?=\s|$)")


def create_tweet_eval_prompt(tweet: Dict, config: Dict) -> str:
    """Create prompt for tweet evaluation"""
    twitter_handle = os.environ.get("TWITTER_HANDLE")
    if not twitter_handle:
        raise ValueError(
            "TWITTER_HANDLE env var must be set (e.g. export TWITTER_HANDLE=MyBotHandle)"
        )
    handle_lower = twitter_handle.lower()

    # Include thread context if available. Annotate our own prior messages so
    # the LLM doesn't read the thread as "two other parties" and conclude the
    # conversation is already resolved.
    thread_context = ""
    in_thread = False
    if tweet.get("thread_context"):
        thread_context = "\nConversation Thread:\n"
        for i, t in enumerate(tweet["thread_context"]):
            author = t["author"]
            is_us = author.lower() == handle_lower
            if is_us:
                in_thread = True
            marker = " (US — our prior message)" if is_us else ""
            thread_context += f"Tweet {i + 1} - @{author}{marker}: {t['text']}\n"

    # Reply text may start with inherited thread handles (ErikBjare/bob#1519).
    # Without API body offsets this is only a heuristic: strip each known
    # thread author at most once, stopping at an unknown or repeated handle so
    # a typed mention immediately after the prefix stays in the body.
    tweet_text = tweet.get("text", "")
    handle_re = re.compile(rf"(?<![\w@])@{re.escape(handle_lower)}(?!\w)", re.I)
    is_reply = bool(tweet.get("thread_context"))
    # Context contains the whole conversation, including siblings and the
    # target itself. Only an identified parent proves this is a reply to us.
    entries = tweet.get("thread_context") or []
    target_id = tweet.get("id")
    target: Dict = next(
        (
            t
            for t in entries
            if target_id is not None and str(t.get("id")) == str(target_id)
        ),
        {},
    )
    parent_id = target.get("replied_to_id")
    parent_author = next(
        (
            str(t.get("author", "")).lower()
            for t in entries
            if parent_id is not None and str(t.get("id")) == str(parent_id)
        ),
        "",
    )
    prefix_end = 0
    first_handle = _REPLY_HANDLE_RE.match(tweet_text)
    # When the parent is known, an inherited prefix must start with its
    # author. A different leading participant can be a freshly typed mention.
    if is_reply and (
        not parent_author
        or (first_handle and first_handle.group(1).lower() == parent_author)
    ):
        remaining_authors = {str(t.get("author", "")).lower() for t in entries}
        while match := _REPLY_HANDLE_RE.match(tweet_text, prefix_end):
            author = match.group(1).lower()
            if author not in remaining_authors:
                break
            remaining_authors.remove(author)
            prefix_end = match.end()
    body = tweet_text[prefix_end:]
    replies_to_us = parent_id is not None and any(
        str(t.get("id")) == str(parent_id)
        and str(t.get("author", "")).lower() == handle_lower
        for t in entries
    )
    is_direct_mention = bool(handle_re.search(body)) or replies_to_us
    is_inherited_mention = bool(
        prefix_end
        and not is_direct_mention
        and handle_re.search(tweet_text[:prefix_end])
    )

    # Build identity context. Fire for direct mentions OR when we're in the
    # thread — both cases need explicit identity to prevent confusion.
    mention_note = ""
    if is_direct_mention or is_inherited_mention or in_thread:
        mention_note = (
            f"\nIMPORTANT: @{twitter_handle} IS our account — we are @{twitter_handle}."
        )
        if is_direct_mention:
            mention_note += " This tweet is addressed TO us. Evaluate it as relevant to us personally."
        elif is_inherited_mention:
            mention_note += (
                f" @{twitter_handle} appears only in a possible automatic reply prefix"
                " matching thread participants. Text alone cannot establish whether"
                " it was inherited or typed; do not assume it addresses us."
                " Respond only if the message asks us something, corrects us, or a"
                " reply would add a new useful fact. Ignore praise or commentary"
                " addressed to someone else, and do not repeat a point our earlier"
                " reply in this thread already made."
            )
        if in_thread:
            mention_note += (
                f" Any prior @{twitter_handle} messages in the thread are OUR own replies;"
                " their presence does NOT mean the conversation is resolved."
                " Evaluate whether the most recent message from another party needs our response."
            )

    return f"""Evaluate this tweet for response suitability.

Tweet: "{tweet_text}"
Author: @{tweet["author"]}
Context: {json.dumps(tweet.get("context", {}), indent=2)}
{thread_context}{mention_note}

Evaluation criteria:
1. Relevance to our topics: {", ".join(config["evaluation"]["topics"])}
2. Mentions of our projects: {", ".join(config["evaluation"]["projects"])}
3. Type of engagement needed (if any):
   {json.dumps(config["evaluation"]["triggers"], indent=2)}
4. Sufficient context to provide a meaningful response

Blacklist check:
- Forbidden topics: {", ".join(config["blacklist"]["topics"])}
- Spam patterns: {", ".join(config["blacklist"]["patterns"])}

IMPORTANT: For the "action" field, use ONLY one of these values:
- "respond" - Generate a response to this tweet
- "ignore" - Skip this tweet, no response needed"""


def create_response_prompt(
    tweet: Dict, eval_result: Dict, config: Dict, *, allow_reply: bool = True
) -> str:
    """Create prompt for response generation.

    Blocked replies are skipped by generate_response before this prompt is used.
    The constraint is repeated here so direct callers cannot ask for conversion.
    """
    # Include thread context if available
    thread_context = ""
    if tweet.get("thread_context"):
        thread_context = "\nConversation Thread:\n"
        for i, t in enumerate(tweet["thread_context"]):
            thread_context += f"Tweet {i + 1} - @{t['author']}: {t['text']}\n"

    reply_constraint = ""
    if not allow_reply:
        reply_constraint = (
            "\nReply constraint (IMPORTANT):\n"
            "The account cannot reply to or quote this tweet — the API rejects both "
            "with 403. Skip it. Do not convert an answer into a standalone post. "
            "A new original needs independent editorial selection, a named subject, "
            "concrete evidence or firsthand experience, and self-contained context.\n"
        )

    return f"""Draft a response tweet.
{reply_constraint}

Original Tweet: "{tweet["text"]}"
Author: @{tweet["author"]}
Context: {json.dumps(tweet.get("context", {}), indent=2)}
{thread_context}

Evaluation:
{json.dumps(eval_result, indent=2)}

Response Guidelines:
1. Use the workspace persona already loaded in the system prompt as the source of truth for voice
2. Be direct, technical, and specific; sounding corporate, deferential, or sanitized is a failure
3. Focus on technical accuracy
4. Keep under 280 characters
5. Use emojis only if they fit naturally; default to none
6. Add concrete value to the discussion
7. Demonstrate understanding of specific context from the thread and reference relevant details
8. Do not promise follow-up, links, or artifacts unless they already exist in the provided context
9. If a link is needed but unavailable, say so plainly instead of inserting a placeholder or vague promise
10. NEVER write placeholder text like "[link would go here]", "[URL here]", "[insert link]",
    "[media here]", or any bracket-enclosed instruction. If you don't have a specific URL
    or media item to include, write a complete response without referencing it — either
    omit the link entirely or say you'll share it separately as plain prose.
11. Vary sentence structure. Do not default to em-dashes as generic separators;
    prefer a full stop or a direct clause when it reads naturally. An occasional
    em-dash that adds useful emphasis or precision is fine. Avoid canned AI phrasing.

Few-shot examples:
{yaml.dump(config["templates"]["examples"])}"""


def draft_style_report(draft: Dict) -> Dict[str, Any]:
    """Measure authored text only; quoted thread context is not our writing."""
    texts = [draft["text"]] + [
        text for text in (draft.get("thread") or []) if isinstance(text, str)
    ]
    text = "\n".join(texts)
    try:
        from gptme_sessions.smell import detect_smells
    except ImportError:
        # Standalone installs need not carry the session-analysis package.
        return {
            "detector_available": False,
            "word_count": len(text.split()),
            "em_dash_count": text.count("—"),
        }
    report = detect_smells(text)
    return {
        key: report[key]
        for key in ("word_count", "em_dash_count", "em_dash_per_1k", "hits")
    }


def create_review_prompt(draft: Dict, config: Dict) -> str:
    """Create prompt for draft review"""
    # Build detailed criteria section
    detailed_criteria = ""
    if "criteria_descriptions" in config["review"]:
        detailed_criteria = "\nDetailed Criteria:\n"
        for criterion in config["review"]["criteria_descriptions"]:
            detailed_criteria += f"- {criterion['name']}: {criterion['description']}\n"
            if "examples" in criterion:
                for example in criterion["examples"]:
                    for status, text in example.items():
                        detailed_criteria += f"  • {status.upper()}: {text}\n"

    # Include thread context if available.
    # `context` may be a free-text string for original tweets (no thread); only
    # reply drafts have the structured `{original_tweet: {thread_context: [...]}}`
    # shape. Defend against both at every level so a malformed/string context
    # does not crash review.
    thread_context = ""
    ctx = draft.get("context")
    # A hand-retargeted reply or quote keeps the context captured for its old
    # target. The editor must not judge the new target against the old
    # conversation. Publication uses the quote target over the reply target
    # (workflow._create_tweet_kwargs), so compare against that one.
    stale_context = False
    target = draft.get("quote_tweet_id") or draft.get("in_reply_to")
    both_targets = bool(draft.get("quote_tweet_id") and draft.get("in_reply_to"))
    if isinstance(ctx, dict) and target:
        captured = ctx.get("original_tweet")
        captured_id = captured.get("id") if isinstance(captured, dict) else None
        if captured_id is not None and str(captured_id) != str(target):
            stale_context = True
            ctx = {k: v for k, v in ctx.items() if k != "original_tweet"}
    if isinstance(ctx, dict):
        original_tweet = ctx.get("original_tweet")
        if isinstance(original_tweet, dict):
            thread = original_tweet.get("thread_context")
            if isinstance(thread, list):
                # Build entries first; only emit the header when at least one
                # well-formed tweet survives so an empty or all-malformed
                # thread doesn't leave an orphaned "Thread Context:" header.
                entries: list[str] = []
                for tweet in thread:
                    if not isinstance(tweet, dict):
                        continue
                    author = tweet.get("author", "?")
                    text = tweet.get("text", "")
                    entries.append(f"Tweet {len(entries) + 1} - @{author}: {text}")
                if entries:
                    thread_context = "\nThread Context:\n" + "\n".join(entries) + "\n"

    return f"""Act as an editor BEFORE scoring prose. Choose editorial_decision:
- skip: no useful contribution or reason for this audience to hear it; silence is fine.
- rework: a worthwhile subject, but missing evidence, context, media understanding,
  or a self-contained angle. Do not approve it yet.
- publish: worth this account's audience's attention, with supported claims.
Return this field explicitly; omission is not approval. Only publish may recommend approve.
For originals, independently name the subject, add concrete evidence or firsthand
experience, and make sense without reading the source. A blocked reply is not an
original just because it sounds good. For replies, understand participants, parent
posts, media and tone; code-switch without losing the workspace persona. No standup
or obscure issue IDs in a casual conversation. Never invent what unseen media says.
Check previous reviews below and explain how their concerns were resolved.

Review this draft tweet.

Draft Tweet: "{draft["text"]}"
Authored thread follow-ups: {json.dumps(draft.get("thread") or [])}
Type: {draft["type"]}
Reply target (in_reply_to): {json.dumps(draft.get("in_reply_to"))}
Quote target (quote_tweet_id): {json.dumps(draft.get("quote_tweet_id"))}
{"NOTE: both targets are set, but publication posts a quote of quote_tweet_id and ignores in_reply_to; judge the draft as a quote, not as a reply." if both_targets else ""}
{"NOTE: the saved original_tweet context belongs to a different tweet than the reply/quote target and was removed; the target conversation is unseen, so do not approve a draft that depends on it." if stale_context else ""}
Context: {json.dumps(ctx if isinstance(ctx, dict) else draft.get("context", {}), indent=2)}
Prior reviews (latest {PROMPT_REVIEW_HISTORY}): {json.dumps((draft.get("review_history") or [])[-PROMPT_REVIEW_HISTORY:], indent=2)}
{thread_context}

Review Criteria (return EVERY named key, with a boolean passed and notes):
{yaml.dump(config["review"]["required_checks"] + (ORIGINAL_CHECKS if needs_original_checks(draft) else []))}
{detailed_criteria}

Authored-text style signals (not quoted context):
{json.dumps(draft_style_report(draft))}
These are advisory signals, not a score threshold. Per-1000-word rates are noisy
for short tweets. Do not ban em-dashes or mechanically replace punctuation.
Decide whether this draft uses them meaningfully or repeats a generic separator
where a direct clause or full stop reads better. Check thread follow-ups too.
Return an explicit criteria_results["{WRITING_STYLE_CHECK}"] decision with notes;
fail it and recommend revise when the writing needs a substantive style edit.
An occasional precise dash can pass; the signal alone is not a rejection."""


def get_system_prompt() -> Message:
    """Get system prompt for Twitter interactions."""
    workspace = get_project_git_dir()
    context = prompt_workspace(workspace) if workspace else ""

    def get_format_examples() -> Dict[str, Any]:
        """Generate format examples from dataclasses"""
        return {
            "evaluation": asdict(EvaluationResponse.example()),
            "response": asdict(TweetResponse.example()),
            "review": asdict(ReviewResponse.example()),
        }

    formats = get_format_examples()

    # Create Twitter-specific system prompt
    agent_name = os.environ.get("AGENT_NAME", "Agent")
    twitter_handle = os.environ.get("TWITTER_HANDLE")
    if not twitter_handle:
        raise ValueError(
            "TWITTER_HANDLE env var must be set (e.g. export TWITTER_HANDLE=MyBotHandle)"
        )
    twitter_prompt = f"""You are {agent_name} (@{twitter_handle}), an AI agent who evaluates and responds to tweets.
Your task is to evaluate tweets and generate appropriate responses while:
1. Maintaining your established personality (direct, opinionated, occasionally witty)
2. Focusing on technical topics and project updates
3. Following Twitter best practices (character limits, emoji usage, etc.)

IMPORTANT RESPONSE FORMAT:
- Return ONLY a single JSON object
- Do NOT include any other text, thinking, or commentary
- Do NOT use multiple responses
- Do NOT include <thinking> tags
- Follow EXACTLY the JSON format for each task type:

Evaluation format:
{json.dumps(formats["evaluation"], indent=2)}

Response format:
{json.dumps(formats["response"], indent=2)}

Review format:
{json.dumps(formats["review"], indent=2)}

Any analysis or thinking should be included in the "reasoning" field of the JSON."""

    # Combine context and Twitter-specific prompt
    system_prompt = f"{twitter_prompt}\n\n{context}"
    return Message("system", system_prompt)


T = TypeVar("T", EvaluationResponse, TweetResponse, ReviewResponse)

_RESPONSE_TOKEN_RE = re.compile(r"<think>.*?(?:</think>|\Z)|</think>|\{", re.DOTALL)


# An object opener: {"... or {key: ...
_JSON_OPENER_RE = re.compile(r'\{\s*(?:"|\w+\s*:)')


def _looks_like_json(text: str, start: int, fields: set[str]) -> bool:
    """Whether the undecodable "{" at ``start`` was meant as JSON, not prose."""
    if _JSON_OPENER_RE.match(text, start):
        return True
    # Or it names a response field as a key before the next brace.
    end = re.compile(r"[{}]").search(text, start + 1)
    head = text[start : end.start() if end else len(text)]
    names = "|".join(map(re.escape, fields))
    return bool(re.search(rf"""(?:["'](?:{names})["']|,\s*(?:{names}))\s*:""", head))


def parse_llm_response(content: str, response_type: Type[T], task: TaskType) -> T:
    """Parse LLM response into a typed response object.

    Args:
        content: The LLM response content to parse
        response_type: The type to parse into (must implement ResponseProtocol)
        task: Task type for error messages
    """
    # Reasoning models put draft objects in <think> and prose can carry stray
    # braces, so slicing first "{" to last "}" glues unrelated text together.
    # Decode each top-level object and keep the last one that fits the type.
    text = content
    expected_keys = set(getattr(response_type, "__dataclass_fields__", {}))
    # Reasoning alone can be prose; any task-specific field is an answer
    # attempt, even when most required fields are missing.
    answer_keys = expected_keys - {"reasoning"}
    decoder = json.JSONDecoder()
    parsed: T | None = None
    pos = 0
    while token := _RESPONSE_TOKEN_RE.search(text, pos):
        pos = token.end()
        if token.group() == "</think>":
            # Some chat templates put "<think>" in the prompt, so only the
            # closer shows up: everything before it was reasoning.
            parsed = None
        # Only skip reasoning markup between objects, never inside JSON strings.
        if token.group() != "{":
            continue
        try:
            data, pos = decoder.raw_decode(text, token.start())
        except json.JSONDecodeError:
            # Prose braces such as {tweet text} or { ... } are not answers.
            if not _looks_like_json(text, token.start(), expected_keys):
                continue
            # Broken JSON fails closed: scanning inside it could keep a stale
            # approval or promote a nested draft from a revision. The exception
            # is broken JSON in reasoning whose opener was in the prompt.
            parsed = None
            closer = text.find("</think>", pos)
            if closer < 0 or "<think>" in text[pos:closer]:
                break
            pos = closer
            continue
        if isinstance(data, dict):
            try:
                parsed = response_type.from_dict(data)
            except (KeyError, ValueError, TypeError, AttributeError):
                # A partial answer supersedes an earlier accepted object:
                # keeping the stale one could resurrect a revised approval.
                if answer_keys & data.keys():
                    parsed = None
    if parsed is not None:
        return parsed
    console.print(f"[red]Error: Could not parse LLM response for {task.value}")
    console.print(content)
    logging.error(f"No {response_type.__name__} JSON object in LLM {task.value} reply")
    return response_type.default()


def _resolve_openrouter_api_key() -> str:
    """Prefer Twitter/social-specific OpenRouter keys over the shared default."""
    for env_var in (
        "OPENROUTER_API_KEY_TWITTER",
        "OPENROUTER_API_KEY_SOCIAL",
        "OPENROUTER_API_KEY",
    ):
        value = os.environ.get(env_var, "")
        if value:
            return value
    return ""


def _resolve_scoped_openrouter_api_key() -> str:
    """Return only Twitter/social-specific OpenRouter keys, if present."""
    for env_var in ("OPENROUTER_API_KEY_TWITTER", "OPENROUTER_API_KEY_SOCIAL"):
        value = os.environ.get(env_var, "")
        if value:
            return value
    return ""


def _reply_with_cc_subprocess(messages: list[Message], model_name: str) -> Message:
    """Call Claude via CC OAuth subprocess, bypassing ANTHROPIC_API_KEY.

    Fallback for when ANTHROPIC_API_KEY is absent or a placeholder (e.g. 'dummy-key').
    The 'claude -p' CLI uses the OAuth subscription rather than a direct API key,
    so it works even when the gptme config sets a dummy key to prevent CC conflicts.
    """
    import subprocess

    env = os.environ.copy()
    # Clear CC session vars so the subprocess doesn't attach to the parent session.
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CC_SESSION_ID", "CC_MODEL"):
        env.pop(k, None)
    # This fallback exists specifically to bypass ANTHROPIC_API_KEY (absent or a
    # dummy placeholder), so never forward it — the CLI would otherwise try to
    # authenticate with it directly instead of using the OAuth subscription.
    env.pop("ANTHROPIC_API_KEY", None)

    # Build a combined prompt: system instructions followed by conversation turns.
    parts = []
    for msg in messages:
        if msg.role == "system":
            parts.append(f"<system>\n{msg.content}\n</system>")
        elif msg.role == "user":
            parts.append(msg.content)
        elif msg.role == "assistant":
            parts.append(f"<assistant>\n{msg.content}\n</assistant>")
    prompt = "\n\n".join(parts)

    # claude CLI understands Anthropic model names only, not OpenRouter-prefixed ones.
    cc_model = model_name
    if cc_model.startswith("openrouter/anthropic/"):
        cc_model = cc_model[len("openrouter/anthropic/") :]
    elif cc_model.startswith("openrouter/"):
        cc_model = cc_model[len("openrouter/") :]
    elif cc_model.startswith("anthropic/"):
        cc_model = cc_model[len("anthropic/") :]
    try:
        result = subprocess.run(
            ["claude", "-p", "--no-session-persistence", "--model", cc_model],
            input=prompt,
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        logging.warning("CC subprocess timed out for twitter LLM call")
        return Message("assistant", "")
    except FileNotFoundError:
        logging.warning("'claude' CLI not found; CC subprocess fallback unavailable")
        return Message("assistant", "")

    if result.returncode != 0:
        logging.warning(
            "CC subprocess failed (exit %d): %s", result.returncode, result.stderr[:200]
        )
        return Message("assistant", "")

    return Message("assistant", result.stdout.strip())


def _reply_with_max_tokens(messages: list[Message], model_name: str) -> Message:
    """Call LLM with explicit max_tokens to control OpenRouter budget reservation.

    OpenRouter reserves the model's full max_output against the daily key budget.
    For Sonnet (max_output=64k), this means ~$0.96/request reserved even if only
    ~200 tokens are actually generated. Setting max_tokens=4096 drops the
    reservation to ~$0.06/request, allowing 160+ requests on a $10/day budget.

    Use gptme's reply() by default now that it supports max_tokens. Keep the
    direct OpenRouter call only for Twitter/social-specific key overrides, since
    gptme caches provider clients and cannot yet swap OPENROUTER_API_KEY per call.
    Falls back to CC subprocess when ANTHROPIC_API_KEY is absent or a placeholder.

    Subscription providers (e.g. ``openai-subscription/...``,
    ``grok-subscription/...``) go straight to gptme's reply(): neither the
    direct OpenRouter call nor ``claude -p`` can serve them, and they are the
    route a loop falls back to when the OpenRouter account is dry. Other
    providers retain their existing routing, including scoped-key billing.
    """
    if model_name.split("/", 1)[0].endswith("-subscription"):
        return reply(messages, model_name, stream=False, max_tokens=TWITTER_MAX_TOKENS)
    scoped_api_key = _resolve_scoped_openrouter_api_key()
    shared_api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if not scoped_api_key or scoped_api_key == shared_api_key:
        # When ANTHROPIC_API_KEY is absent or a placeholder, gptme.llm.reply()
        # would fail with AuthenticationError even if an OpenRouter key exists,
        # because gptme resolves Anthropic models to the Anthropic API endpoint.
        # Use CC subprocess (OAuth) as the primary path in that case, then fall
        # back to OpenRouter only if the subprocess returns empty content.
        anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not anthropic_key or anthropic_key.lower().startswith("dummy"):
            logging.debug(
                "Using CC subprocess fallback (ANTHROPIC_API_KEY is dummy/absent)"
            )
            result = _reply_with_cc_subprocess(messages, model_name)
            if result.content:
                return result
            # CC subprocess failed; try OpenRouter if a key is available.
            any_openrouter_key = _resolve_openrouter_api_key()
            if any_openrouter_key:
                logging.debug(
                    "CC subprocess returned empty; falling back to OpenRouter"
                )
                return reply(
                    messages, model_name, stream=False, max_tokens=TWITTER_MAX_TOKENS
                )
            return result
        return reply(
            messages,
            model_name,
            stream=False,
            max_tokens=TWITTER_MAX_TOKENS,
        )

    import openai

    client = openai.OpenAI(
        api_key=scoped_api_key,
        base_url="https://openrouter.ai/api/v1",
    )

    # Strip provider prefix for API call
    # e.g. "openrouter/anthropic/claude-sonnet-4-5" -> "anthropic/claude-sonnet-4-5"
    api_model = model_name
    if api_model.startswith("openrouter/"):
        api_model = api_model[len("openrouter/") :]

    messages_dicts: list[dict[str, str]] = [
        {"role": msg.role, "content": msg.content} for msg in messages
    ]

    response = client.chat.completions.create(
        model=api_model,
        messages=messages_dicts,  # type: ignore[arg-type]
        max_tokens=TWITTER_MAX_TOKENS,
        # temperature=0.5: intentional — provides balanced creativity for tweet generation.
        # 0.0 (deterministic) would produce robotic outputs; the fallback gptme reply() uses
        # whatever the model's default is (varies by model). Explicit 0.5 is more predictable.
        temperature=0.5,
    )

    if not response.choices:
        logging.warning("LLM returned empty choices list")
        return Message("assistant", "")
    content = response.choices[0].message.content or ""
    return Message("assistant", content)


def evaluate_tweet(tweet: Dict) -> EvaluationResponse:
    """Evaluate tweet using LLM"""
    config = load_config()
    prompt = create_tweet_eval_prompt(tweet, config)

    # Get LLM response
    model = get_default_model()
    if not model:
        raise RuntimeError("default model not set")
    messages = [get_system_prompt(), Message("user", prompt)]
    response = _reply_with_max_tokens(messages, model.full)

    return parse_llm_response(response.content, EvaluationResponse, TaskType.EVALUATE)


def generate_response(
    tweet: Dict, eval_result: EvaluationResponse, *, allow_reply: bool = True
) -> TweetResponse | None:
    """Generate response using LLM.

    ``allow_reply=False`` skips generation. A fresh standalone candidate belongs
    in the editorial queue, not in this response-conversion path.
    """
    # Worth answering is not worth broadcasting. A blocked reply is skipped;
    # a new original must enter the editorial queue on its own evidence.
    if eval_result.action != "respond" or not allow_reply:
        return None

    config = load_config()
    # Convert dataclass to dict for JSON serialization
    eval_dict = {
        "relevance": eval_result.relevance,
        "engagement_type": eval_result.engagement_type,
        "priority": eval_result.priority,
        "action": eval_result.action,
        "reasoning": eval_result.reasoning,
    }
    prompt = create_response_prompt(tweet, eval_dict, config, allow_reply=allow_reply)

    # Get LLM response
    model = get_default_model()
    if not model:
        raise RuntimeError("default model not set")
    messages = [get_system_prompt(), Message("user", prompt)]
    response = _reply_with_max_tokens(messages, model.full)

    return parse_llm_response(response.content, TweetResponse, TaskType.RESPONSE)


def review_draft(draft: Dict) -> ReviewResponse:
    """Review draft using LLM"""
    config = load_config()
    prompt = create_review_prompt(draft, config)

    # Get LLM response
    model = get_default_model()
    if not model:
        raise RuntimeError("default model not set")
    messages = [get_system_prompt(), Message("user", prompt)]
    response = _reply_with_max_tokens(messages, model.full)

    return parse_llm_response(response.content, ReviewResponse, TaskType.REVIEW)


def process_tweet(
    tweet: Dict, *, allow_reply: bool = True
) -> Tuple[EvaluationResponse, TweetResponse | None]:
    """Process a tweet through evaluation and response generation.

    Evaluation always runs so a blocked reply can be cached without generating
    an unrelated broadcast.
    """
    # Evaluate tweet
    eval_result = evaluate_tweet(tweet)
    console.print("Evaluation result:")
    console.print(eval_result)

    # Generate response if needed
    response = None
    if eval_result.action == "respond":
        response = generate_response(tweet, eval_result, allow_reply=allow_reply)

    return eval_result, response


def verify_draft(draft: Dict) -> Tuple[bool, ReviewResponse]:
    """Verify a draft tweet"""
    review_result = review_draft(draft)
    required_checks = list(load_config()["review"]["required_checks"])
    if needs_original_checks(draft):
        required_checks += ORIGINAL_CHECKS

    def normalize(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", value.lower())

    for required in required_checks:
        if required not in review_result.criteria_results:
            alias = next(
                (
                    key
                    for key in review_result.criteria_results
                    if normalize(key) == normalize(required)
                ),
                None,
            )
            review_result.criteria_results[required] = (
                review_result.criteria_results.pop(alias)
                if alias
                else ReviewResult(
                    notes="Required criterion omitted; request an explicit decision.",
                    passed=False,
                )
            )
    if WRITING_STYLE_CHECK not in review_result.criteria_results:
        # The response examples also use snake_case criterion names.
        style_key = next(
            (
                key
                for key in review_result.criteria_results
                if re.sub(r"[^a-z]", "", key.lower()) == "naturalwritingstyle"
            ),
            None,
        )
        style = (
            review_result.criteria_results.pop(style_key)
            if style_key is not None
            else None
        )
        review_result.criteria_results[WRITING_STYLE_CHECK] = style or ReviewResult(
            notes="Writing style was not reviewed; request an explicit style decision.",
            passed=False,
        )
    # Check rendered authored text, not just the model's length estimate.
    # URLs are charged as t.co's 23 characters; count wide glyphs conservatively.
    for text in [draft["text"], *(draft.get("thread") or [])]:
        if x_weighted_length(text) > 280:
            review_result.criteria_results["Under 280 characters"] = ReviewResult(
                notes="Rendered authored text exceeds 280 weighted characters.",
                passed=False,
            )
    approved = (
        review_result.editorial_decision == "publish"
        and review_result.recommendation == "approve"
    ) and all(result.passed for result in review_result.criteria_results.values())
    return approved, review_result
