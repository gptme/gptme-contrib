#!/usr/bin/env python3
"""Announce a new stable release on X, then quote-tweet it from Bob.

Flow (idempotent, state-ledgered):
  1. Read the latest release of --repo via `gh release view`.
  2. Skip prereleases and already-announced tags.
  3. Compose a short announcement from the release notes (feat-line
     extraction, no LLM) and post it from the org account
     (``twitter.py --account gptmeorg post``), with the release URL in a
     reply tweet (links depress reach in the main tweet). A text that has the
     URL in it gets no reply, and Discord does not get the URL a second time.
  4. Quote-tweet the announcement from the default account (Bob).

Designed to run from a timer: exits 0 quickly when there is nothing new.

State file schema (one record per ``"<repo>#<tag>"`` key):
  ``org_tweet_id``          id of the org announcement (None = posted, id lost)
  ``link_reply_id``         id of the release-URL reply, or None when skipped
  ``link_reply_skip_reason`` why there is no reply (only when skipped)
  ``bob_quote_id``          id of Bob's quote-tweet, or None when skipped
  ``bob_quote_skip_reason`` why the quote was skipped (only when skipped)
  ``discord_<channel>_id``  id of the Discord message posted to that channel
  ``announced_at``          ISO timestamp; presence means "do not re-announce"
  ``copy``                  whose words went out: "editor", "default" or "none"
  ``text``                  the words themselves, once one channel has them
  ``picture``               "posted", or why it was left out (only if there was one)
  ``no_post_reason``        why the editor wanted no post (only then)
  ``summary_refused``       refusal message when release-page summary write was denied; delete this key from the state file to retry
  ``copy_trouble``          accumulating union of copy-fetch/publish troubles already reported for this release; cleared on a clean run
  ``*_pending_at``          in-flight marker; blocks blind retry until cleared

Bob can only quote a post he authored or is mentioned in, so cross-account
announcements (Bob quoting @gptmeorg / @ActivityWatchIt) are rejected by X.
That is permanent for the lane, so the quote step records the skip and the
run still exits 0 rather than looping on the pending marker.

Usage:
    release_announce.py                       # announce latest stable, if new
    release_announce.py --tag v0.33.0         # announce a specific tag
    release_announce.py --dry-run             # print tweets, post nothing
    release_announce.py --skip-quote          # org tweet only
    release_announce.py --skip-x --discord-channel 123   # Discord only (needs DISCORD_TOKEN)

An editor can write the text (``--copy-from``, format in ``release_copy.py``). A new
release then waits for it for ``--copy-wait-hours``, and after that goes out with the
factual default, so a late editor never holds up an announcement for good (two hours
later if GitHub's rate limit is all that keeps the file from being read):
    release_announce.py --copy-from OWNER/REPO:editorial/releases
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_copy import (  # type: ignore[import-not-found]  # noqa: E402
    CopyUnavailable,
    RateLimited,
    ReleaseCopy,
    SummaryRefused,
    fetch_copy,
    fetch_picture,
    has_summary,
    publish_summary,
)

_USER_CONTEXT_VARS = (
    "TWITTER_OAUTH2_ACCESS_TOKEN",
    "TWITTER_OAUTH2_REFRESH_TOKEN",
    "TWITTER_OAUTH2_EXPIRES_AT",
    "TWITTER_ACCESS_TOKEN",
    "TWITTER_ACCESS_SECRET",
    "TWITTER_EXPECTED_USERNAME",
)
_AUTOMATION_UNSAFE_OAUTH_VARS = (
    "TWITTER_OAUTH_CALLBACK_FILE",
    "TWITTER_OAUTH_CALLBACK_TIMEOUT",
)

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - non-Windows
    _msvcrt = None  # type: ignore[assignment]

TWITTER_CLI = Path(__file__).resolve().parent / "twitter.py"
STATE_FILE = (
    Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    / "gptwitter"
    / "release-announcements.json"
)

STABLE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
# Release notes carry lines like:
#   * feat(cli): add `gptme explain` for offline concept answers by @Bob in #3542
#   - feat(tools): read-only audit preset (#3543)
_FEAT_RE = re.compile(r"^[*-]\s*feat(?:\(([^)]*)\))?!?:\s*(.+)$")
_AUTHOR_LIST = r"@[\w-]+(?:\s+(?:and|&)\s+@[\w-]+)*"
_AUTHOR_TRAIL_RE = re.compile(rf"\s+by {_AUTHOR_LIST}[.,;:!?]*\s*$")
_PR_NUMBER_TRAIL_RE = re.compile(r"\s+(?:in\s+)?\(?#\d+\)?[.,;:!?]*\s*$")
_RELEASE_URL_TRAIL_RE = re.compile(
    r"\s+(?:in\s+)?\(?https?://(?:www\.)?github\.com/[^/\s]+/[^/\s]+/"
    r"(?:pull|issues)/\d+/?\)?[.,;:!?]*\s*$"
)
# git-cliff (the notes generator gptme releases use) renders the PR reference and
# the commit hash as markdown links:
#   add OpenCode Go DeepSeek support ([#4516](https://github.com/o/r/issues/4516)) ([`46a43eb40`](https://github.com/o/r/commit/...))
# X has no markdown, so those would post literally. Only the PR-number and
# commit-sha variants are stripped; a parenthetical holding other link text is
# left alone rather than guessed at.
_CLIFF_LINK_TRAIL_RE = re.compile(r"\s+\(\[(?:#\d+|`[0-9a-f]{7,40}`)\]\([^)\s]*\)\)")

MAX_TWEET = 270  # headroom under 280

_URL_RE = re.compile(r"https?://\S+")


def weighted_length(text: str) -> int:
    """X's weighted length: URLs weigh 23; code points outside X's weight-1
    ranges weigh 2. ``len()`` undercounts CJK and emoji; emoji ZWJ sequences
    are charged per code point here, which overcounts, never undercounts.
    """
    urls = _URL_RE.findall(text)
    # Trailing sentence punctuation is ordinary text, charged on top of the 23.
    rest = _URL_RE.sub(
        lambda m: m.group(0)[len(m.group(0).rstrip(".,!?);:>\"'")) :], text
    )
    return 23 * len(urls) + sum(
        1
        if (
            ord(char) <= 0x10FF
            or 0x2000 <= ord(char) <= 0x200D
            or 0x2010 <= ord(char) <= 0x201F
            or 0x2032 <= ord(char) <= 0x2037
        )
        else 2
        for char in rest
    )


# X rejects a quote-tweet when the quoting account is neither the author of nor
# mentioned in the quoted post. Every cross-account announcement hits this, so
# it is a permanent property of the lane rather than a transient failure.
_UNQUOTABLE_RE = re.compile(
    r"you can only reply to or quote posts where you are mentioned or are the author",
    re.IGNORECASE,
)


def _is_unquotable(output: str) -> bool:
    """True when twitter.py failed because Bob may not quote that post."""
    return bool(_UNQUOTABLE_RE.search(output))


# A 4xx from ``create_tweet`` means X rejected the call itself, so no tweet was
# created. (403 monthly spend cap, 401 expired auth, 429 rate limit.) Contrast
# with a timeout or a 5xx, where the request may have been accepted before the
# failure and retrying blind could duplicate a post.
_DEFINITE_REJECTION_RE = re.compile(
    r"tweepy\.errors\.(?:Forbidden|Unauthorized|BadRequest|TooManyRequests):\s+4\d\d\b"
)


# ``twitter.py`` exits before it builds an API client when its credentials are
# absent from the environment (a unit that lost its EnvironmentFile, a moved
# secrets file). No request was sent, so nothing can have been posted. Two exit
# paths: a missing bearer token, and a missing OAuth 1.0a user token after the
# headless OAuth 2.0 attempt found no saved token ("Missing credentials:
# TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET").
_MISSING_CREDENTIALS_RE = re.compile(
    r"Missing TWITTER_[A-Z0-9_]+ in \.env|Missing credentials: TWITTER_[A-Z0-9_]+"
)


# ``twitter.py post`` also refuses before it builds an API client when its
# outbound secret gate blocks the text (or the scanner is unavailable), and when
# a URL in the text is dead. All three exit 1 before any request is sent.
_PRE_API_REFUSAL_RE = re.compile(
    r"Outbound secret gate blocked publication"
    r"|Outbound secret scan unavailable; refusing to post"
    r"|Aborting post\s*[\u2014-]+\s*fix dead URLs before tweeting"
)


# twitter.py posted the text, but without the picture it was given.
_LEFT_OUT_RE = re.compile(r"^Left out the picture: (.*)$", re.MULTILINE)


def _is_post_never_created(output: str) -> bool:
    """True when the post provably does not exist.

    Either the API refused the request outright, or ``twitter.py`` refused
    before sending anything (missing credentials, outbound secret gate, dead
    URLs). Such a failure must not leave
    an ambiguous-side-effect marker behind: the marker would only wedge this tag
    until someone reconciles it by hand. Transient failures stay ambiguous and
    keep their marker.
    """
    return bool(
        _DEFINITE_REJECTION_RE.search(output)
        or _MISSING_CREDENTIALS_RE.search(output)
        or _PRE_API_REFUSAL_RE.search(output)
    )


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{STATE_FILE.name}.", dir=STATE_FILE.parent
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(STATE_FILE)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def state_lock() -> Iterator[None]:
    """Serialize the full post-and-record transaction across timer runs."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_file = STATE_FILE.with_name(f"{STATE_FILE.name}.lock")
    with lock_file.open("ab") as lock:
        if _fcntl is not None:
            _fcntl.flock(lock, _fcntl.LOCK_EX)
        elif _msvcrt is not None:  # pragma: no cover - Windows only
            if lock.tell() == 0:
                lock.write(b"\x00")
                lock.flush()
            lock.seek(0)
            _msvcrt.locking(lock.fileno(), _msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if _fcntl is not None:
                _fcntl.flock(lock, _fcntl.LOCK_UN)
            elif _msvcrt is not None:  # pragma: no cover - Windows only
                lock.seek(0)
                _msvcrt.locking(lock.fileno(), _msvcrt.LK_UNLCK, 1)


def latest_release(repo: str, tag: str | None) -> dict | None:
    cmd = ["gh", "release", "view"]
    if tag:
        cmd.append(tag)
    cmd += ["--repo", repo, "--json", "tagName,isPrerelease,body,url,publishedAt"]
    r = _run(cmd)
    if r.returncode != 0:
        print(f"gh release view failed: {r.stderr.strip()}", file=sys.stderr)
        return None
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError as exc:
        print(f"gh release view returned invalid JSON: {exc}", file=sys.stderr)
        return None
    return data if isinstance(data, dict) else None


def extract_features(body: str, limit: int = 5) -> list[str]:
    """Pull the most user-facing feat lines out of auto-generated notes."""
    feats: list[str] = []
    for line in body.splitlines():
        m = _FEAT_RE.match(line.strip())
        if not m:
            continue
        desc = m.group(2)
        while True:
            stripped = _AUTHOR_TRAIL_RE.sub("", desc)
            stripped = _PR_NUMBER_TRAIL_RE.sub("", stripped)
            stripped = _CLIFF_LINK_TRAIL_RE.sub("", stripped)
            stripped = _RELEASE_URL_TRAIL_RE.sub("", stripped).strip()
            if stripped == desc:
                break
            desc = stripped
        desc = desc.rstrip(".")
        # Strip markdown backticks/bold but keep the text
        desc = desc.replace("**", "")
        if desc:
            feats.append(desc)
    return feats[:limit]


# Human-readable product names; falls back to the repo name.
PRODUCT_NAMES = {
    "gptme": "gptme",
    "activitywatch": "ActivityWatch",
    "aw-android": "ActivityWatch for Android",
}


def product_name(repo: str) -> str:
    name = repo.split("/")[-1]
    return PRODUCT_NAMES.get(name.lower(), name)


# Per-item bullet emoji, matched on the feature text (first hit wins). X renders
# the em dash used as a bullet wider than a normal one and it reads as an AI tell,
# so each item gets an emoji that matches its vibe instead. Keep each emoji to
# one codepoint so the prefix uses the same character budget as the old bullet.
_BULLET_EMOJI: tuple[tuple[str, str], ...] = (
    (r"\b(?:security|auth|oauth|token|credential|sign(?:ing|ed)?|encrypt\w*)\b", "🔒"),
    (r"\b(?:perf\w*|fast\w*|speed\w*|latency|cache\w*|optimi[sz]\w*)\b", "⚡"),
    (r"\b(?:android|ios|mobile|phone|tablet)\b", "📱"),
    (r"\b(?:windows|macos|linux|installer|install\w*|package|msi|dmg)\b", "📦"),
    (
        r"\b(?:ui|tui|gui|webui|dashboard|theme|layout|view|chart|timeline|screen)\b",
        "💻",
    ),
    (r"\b(?:cli|command|terminal|shell|flag)\b", "🐚"),
    (r"\b(?:mcp|plugin|tool|tools|integration|api|sdk|extension)\b", "🔌"),
    (
        r"\b(?:model|llm|provider|openai|anthropic|deepseek|gemini|claude|grok|gpt)\b",
        "🧠",
    ),
    (r"\b(?:agent|agents|subagent|autonomous|session|sessions)\b", "🤖"),
    (r"\b(?:lesson|skill|skills|memory|knowledge|docs?|documentation)\b", "📚"),
    (r"\b(?:translat\w*|locale|language|i18n|l10n)\b", "🌍"),
    (r"\b(?:sync|backup|export|import|upload|download|share)\b", "🔄"),
    (r"\b(?:test|tests|ci|benchmark|eval\w*)\b", "🧪"),
)
_DEFAULT_BULLET_EMOJI = "✨"


def bullet_emoji(feature: str) -> str:
    """Pick an emoji matching the feature's vibe; fall back to a sparkle."""
    for pattern, emoji in _BULLET_EMOJI:
        if re.search(pattern, feature, re.IGNORECASE):
            return emoji
    return _DEFAULT_BULLET_EMOJI


def compose_announcement(
    tag: str, body: str, repo: str, copy: ReleaseCopy | None = None
) -> str:
    if copy and copy.post:
        return str(copy.post)
    version = tag.lstrip("v")
    header = f"{product_name(repo)} v{version} is out 🎉"
    # Release-author editorial copy, not a model's guess at which five commit
    # subjects matter. Missing/oversized copy keeps the factual fallback.
    benefit = re.search(
        r"^## User benefit[^\S\n]*\n(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL
    )
    if benefit:
        text = f"{header}\n\n{benefit.group(1).strip()}"
        if benefit.group(1).strip() and weighted_length(text) <= MAX_TWEET:
            return text
    return f"{header}\n\nRelease notes in the reply."


def compose_quote(tag: str, repo: str) -> str:
    repo_name = product_name(repo)
    return (
        f"{repo_name} {tag} is out, release notes below. "
        "Built with gptme, reviewed by agents, shipped by CI."
    )


def _post(args: list[str], account: str | None = None) -> tuple[bool, str | None, str]:
    """Run twitter.py post ... and return success, the tweet id, and the output.

    The combined stdout+stderr is returned so callers can distinguish a
    permanent API rejection (see ``_is_unquotable``) from a transient failure.
    """
    cmd = [sys.executable, str(TWITTER_CLI)]
    env = os.environ.copy()
    for var in _AUTOMATION_UNSAFE_OAUTH_VARS:
        env.pop(var, None)
    if account:
        cmd += ["--account", account]
    else:
        env["TWITTER_ACCOUNT"] = ""
        for var in _USER_CONTEXT_VARS:
            env.pop(var, None)
    if args and args[0] == "post" and len(args) > 1:
        # Protect the tweet text from being parsed as a CLI option when it starts
        # with '-'. Restructure to: post [options] --headless -- TEXT.
        # CALLER CONTRACT: args[1] must be the tweet text; all trailing options
        # (--reply-to, --quote …) must come at args[2:]. Placing an option at
        # args[1] silently corrupts the command line, so _post callers must not
        # start with an option at position 1.
        text = args[1]
        rest = args[2:]  # any trailing options like --reply-to, --quote
        args = ["post", *rest, "--headless", "--", text]
    elif args and args[0] == "post":
        args = [*args, "--headless"]
    cmd += args
    r = _run(cmd, env=env)
    out = r.stdout + r.stderr
    if r.returncode != 0:
        print(f"twitter.py failed ({r.returncode}):\n{out}", file=sys.stderr)
        return False, None, out
    # Strip ANSI so a Rich-colored "Tweet ID: N" still matches. Line-anchored
    # last match wins: tweet text containing "Tweet ID: 123" must not steal
    # the created id (the CLI prints the id on its own line after the body).
    clean = re.sub(r"\x1b\[[0-9;]*m", "", out)
    ids = re.findall(r"(?m)^\s*Tweet ID: (\d+)\s*$", clean)
    if not ids:
        print(
            "twitter.py succeeded but did not report a tweet ID; "
            "recording the step as posted and refusing to retry",
            file=sys.stderr,
        )
        return True, None, out
    return True, ids[-1], out


DISCORD_API = "https://discord.com/api/v10"
MAX_DISCORD = 2000


# 4xx codes that are permanent rejections: no message was created, and
# retrying will fail identically forever.
_PERMANENT_DISCORD_CODES = {400, 401, 403, 404, 405}
# Rate limited: no message was created, but a later run can succeed, so the
# pending marker is cleared and the step stays open for retry. 5xx and
# timeouts are ambiguous (the message may exist) and keep the marker.
_DISCORD_RATE_LIMITED = 429


def _post_discord(channel: str, text: str) -> tuple[bool, str | None, int | None]:
    """POST one message as the bot in DISCORD_TOKEN.

    Return (success, message id, HTTP status code). The code is None for
    non-HTTP failures (missing token, timeout, OSError) and on success.
    """
    token = os.environ.get("DISCORD_TOKEN", "")
    if not token:
        print("DISCORD_TOKEN not set; cannot post to Discord", file=sys.stderr)
        return False, None, None
    req = urllib.request.Request(
        f"{DISCORD_API}/channels/{channel}/messages",
        data=json.dumps({"content": text, "allowed_mentions": {"parse": []}}).encode(),
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://github.com/gptme/gptme-contrib, 1.0)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        print(
            f"discord POST failed ({exc.code}): {exc.read()[:300]!r}", file=sys.stderr
        )
        return False, None, exc.code
    except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
        # OSError covers URLError/timeouts; HTTPException covers low-level
        # protocol errors (BadStatusLine, IncompleteRead) that are not OSError.
        print(f"discord POST failed: {exc}", file=sys.stderr)
        return False, None, None
    return True, str(data.get("id")) if data.get("id") else None, None


def _discord_step(
    args: argparse.Namespace, state: dict, key: str, record: dict, text: str
) -> bool:
    """Post to each --discord-channel once; False means at least one channel failed.

    Channels are independent: a failure on one is recorded but does not stop the
    others (nor the X steps that follow), so a single misconfigured or briefly
    unreachable channel cannot starve the rest of the announcement.
    """
    if not os.environ.get("DISCORD_TOKEN", ""):
        # A missing token is a deterministic configuration error: no HTTP
        # request is made, so there is no ambiguous remote side effect to guard
        # against. Fail without recording a pending marker (which would wedge
        # the channel until --force, risking duplicate X posts); the timer still
        # sees a non-zero exit and can retry once the token is configured.
        print("DISCORD_TOKEN not set; cannot post to Discord", file=sys.stderr)
        return False
    ok = True
    for channel in args.discord_channel:
        step = f"discord_{channel}_id"
        if step in record:
            continue
        if not _begin_post(state, key, record, step):
            # A pending marker from a previous run: retrying this channel is not
            # safe (the message may already exist). Skip it and keep the others.
            ok = False
            continue
        posted, msg_id, code = _post_discord(channel, text[:MAX_DISCORD])
        if not posted and code in _PERMANENT_DISCORD_CODES:
            # Permanent rejection (e.g. missing bot access): no message was
            # created and retrying fails identically forever. Record the skip
            # so the pending marker clears and the rest of the pipeline
            # (X steps) still runs — a misconfigured channel must not stall
            # every future announcement for this tag.
            print(
                f"{key}: discord channel {channel} permanently rejected "
                f"(HTTP {code}); skipping",
                file=sys.stderr,
            )
            record[f"{step.removesuffix('_id')}_skip_reason"] = f"HTTP {code}"
            _finish_post(state, record, step, None)
            # Surface the permanent rejection this run so the timer/operator is
            # alerted even when every channel is rejected. Later runs skip the
            # now-ledgered step and return success, so this is a one-shot signal,
            # not a stalling loop.
            ok = False
            continue
        if not posted and code == _DISCORD_RATE_LIMITED:
            print(
                f"{key}: discord channel {channel} rate limited (HTTP 429); "
                "a later run will retry",
                file=sys.stderr,
            )
            record.pop(_pending_key(step), None)
            save_state(state)
            ok = False
            continue
        if not posted:
            # Ambiguous (5xx, or a timeout after send?) — keep the marker so a
            # later run refuses blind retry, but do not starve other channels.
            ok = False
            continue
        _finish_post(state, record, step, msg_id)
        print(f"{key}: discord channel {channel} message={msg_id}")
    return ok


def _pending_key(step: str) -> str:
    return f"{step.removesuffix('_id')}_pending_at"


def _begin_post(state: dict, key: str, record: dict, step: str) -> bool:
    """Persist post intent, refusing to repeat an ambiguous remote side effect.

    The pending marker is cleared only on confirmed success (``_finish_post``).
    If the post step failed (subprocess non-zero) or the process was killed
    after ``_begin_post`` but before the result was recorded, the marker remains
    so a later timer run refuses to retry blindly.

    Recovery: if you are certain the tweet was NOT posted (e.g. the crash
    happened before the subprocess started), run with ``--force`` to reset all
    state for this tag and retry from scratch.  If the tweet WAS posted but the
    ID was never recorded, reconcile the state file manually (set the tweet ID
    and remove the pending key) before running without ``--force``.
    """
    pending_key = _pending_key(step)
    if pending_key in record:
        print(
            f"{key}: {step} may already have been posted at "
            f"{record[pending_key]}; refusing to retry without reconciliation. "
            "Run with --force to reset all state for this tag (risk: duplicate "
            "tweet if the post succeeded), or edit the state file manually.",
            file=sys.stderr,
        )
        return False
    record[pending_key] = datetime.now(timezone.utc).isoformat()
    state[key] = record
    save_state(state)
    return True


def _finish_post(state: dict, record: dict, step: str, tweet_id: str | None) -> None:
    record[step] = tweet_id
    record.pop(_pending_key(step), None)
    save_state(state)


def _keep_words(
    state: dict, record: dict, announcement: str, copy: ReleaseCopy | None
) -> None:
    """Remember the text that went out, so that every later channel gets the same.

    The editor's file may be unreadable or changed by the time the next one is tried.
    """
    if "text" in record or "announced_at" in record:
        return
    record["text"] = announcement
    record["copy"] = "editor" if copy and copy.post else "default"
    save_state(state)


_RATE_LIMITED = "rate-limited"
# GitHub's limit starts anew every hour, so this leaves a refused read two more chances.
_RATE_LIMIT_GRACE = timedelta(hours=2)


def _load_copy(
    args: argparse.Namespace, tag: str
) -> tuple[ReleaseCopy | None, list[str]]:
    """The editor's copy, and what is wrong with it, if anything."""
    try:
        copy = fetch_copy(args.copy_from, args.repo, tag)
    except CopyUnavailable as exc:
        print(f"{args.repo}#{tag}: editor's copy unusable: {exc}", file=sys.stderr)
        return None, [_RATE_LIMITED if isinstance(exc, RateLimited) else "unusable"]
    if copy and copy.post and weighted_length(copy.post) > MAX_TWEET:
        print(
            f"{args.repo}#{tag}: editor's post is too long "
            f"({weighted_length(copy.post)} of {MAX_TWEET})",
            file=sys.stderr,
        )
        return ReleaseCopy(summary=copy.summary), ["too long"]
    return copy, []


def _get_picture(
    args: argparse.Namespace, copy: ReleaseCopy | None, announcement: str, target: Path
) -> tuple[list[str], str | None]:
    """The editor's picture as options for twitter.py, and why there is none.

    It belongs to the editor's post, so it never goes out with other words.
    """
    if not copy or not copy.picture or copy.post != announcement:
        return [], None
    try:
        path, alt = fetch_picture(args.copy_from, copy.picture, target)
    except CopyUnavailable as exc:
        return [], " ".join(str(exc).split())
    return [f"--media={path}", f"--alt={alt}", "--media-optional"], None


def _copy_deadline(args: argparse.Namespace, rel: dict) -> datetime | None:
    """Until when to wait for the editor; None when the release has no usable date."""
    try:
        published = datetime.fromisoformat(
            str(rel.get("publishedAt") or "").replace("Z", "+00:00")
        )
    except ValueError:
        return None
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    return published + timedelta(hours=args.copy_wait_hours)


def _add_summary(args: argparse.Namespace, rel: dict, copy: ReleaseCopy) -> bool:
    """Put the editor's summary on the release page, unless there is one already."""
    key, body = f"{args.repo}#{rel['tagName']}", rel.get("body") or ""
    if not copy.summary:
        return True
    if has_summary(body):
        if copy.summary not in body.replace("\r\n", "\n"):
            print(f"{key}: the page has a summary already, the editor's was not added")
        return True
    if args.dry_run:
        print(f"--- summary for the release page ---\n{copy.summary}\n")
        return True
    state = load_state()
    record = state.get(key, {})
    if "summary_refused" in record:
        print(
            f"{key}: summary not tried again, refused: {record['summary_refused']} "
            "(delete summary_refused from the state file to retry)"
        )
        return True
    try:
        added, message = publish_summary(args.repo, rel["tagName"], copy.summary)
    except SummaryRefused as exc:
        added, message = False, str(exc)
        record["summary_refused"] = message
        state[key] = record
        save_state(state)
    if added:
        print(f"{key}: summary added to the page")
        return True
    print(f"{key}: summary NOT added to the page: {message}", file=sys.stderr)
    return False


def _is_announced(args: argparse.Namespace, record: dict) -> bool:
    """Whether this run's channels are done. A Discord-only run never sets announced_at."""
    if record.get("announced_at"):
        return True
    return args.skip_x and all(
        f"discord_{c}_id" in record for c in args.discord_channel
    )


def _is_news(args: argparse.Namespace, key: str, trouble: list[str]) -> bool:
    """Whether trouble with the copy should fail this run.

    Until the release is announced, always. After that only a late summary is left to
    do, so trouble fails the first run that has it: the same alarm every half hour for
    two weeks would hide the next real failure. What was reported stays known until a
    run without any trouble: an unusable file says nothing about the summary.
    """
    state = load_state()
    record = state.get(key, {})
    if args.dry_run or not _is_announced(args, record):
        return bool(trouble)
    known = record.get("copy_trouble", [])
    reported = sorted({*known, *trouble}) if trouble else []
    if reported != known:
        record["copy_trouble"] = reported
        save_state(state)
    return bool(set(trouble) - set(known))


def _announce_with_editor(args: argparse.Namespace, rel: dict) -> int:
    """Take the editor's copy if it is there, wait for it if it is early, else go on."""
    copy, trouble = _load_copy(args, rel["tagName"])
    key = f"{args.repo}#{rel['tagName']}"
    if trouble == [_RATE_LIMITED] and _is_announced(args, load_state().get(key, {})):
        # Already out, and nothing learned about the editor's file: neither an alarm
        # nor a reason to forget the trouble that is known.
        return _post_or_wait(args, rel, copy)
    grace = _RATE_LIMIT_GRACE if trouble == [_RATE_LIMITED] else timedelta(0)
    if copy and not _add_summary(args, rel, copy):
        trouble.append("summary")
    result = _post_or_wait(args, rel, copy, grace)
    return 1 if _is_news(args, key, trouble) else result


def _post_or_wait(
    args: argparse.Namespace,
    rel: dict,
    copy: ReleaseCopy | None,
    grace: timedelta = timedelta(0),
) -> int:
    """Announce, or wait for the editor until the deadline.

    ``grace`` is added to the deadline when the editor's file may well be there but
    could not be read just now.
    """
    key = f"{args.repo}#{rel['tagName']}"
    state = load_state()
    record = state.get(key, {})
    started = any(k in record for k in ("announced_at", "org_tweet_id")) or any(
        k.endswith("_pending_at") or k.startswith("discord_") for k in record
    )
    if copy and copy.no_post and not started and not args.force:
        print(f"{key}: no post, the editor's decision: {copy.no_post}")
        if not args.dry_run:
            record["no_post_reason"] = copy.no_post
            record["copy"] = "none"
            record["announced_at"] = datetime.now(timezone.utc).isoformat()
            state[key] = record
            save_state(state)
        return 0
    decided = bool(copy and copy.decided)
    # A tag given by hand, or --force, is somebody announcing now: don't make them wait.
    if not decided and not started and not args.tag and not args.force:
        deadline = _copy_deadline(args, rel)
        if deadline and datetime.now(timezone.utc) < deadline + grace:
            until = f"{deadline + grace:%Y-%m-%d %H:%M} UTC"
            print(f"{key}: waiting for the editor until {until}")
            return 0
    return _main(args, rel, copy)


def _main(args: argparse.Namespace, rel: dict, copy: ReleaseCopy | None = None) -> int:
    tag = rel["tagName"]
    state = load_state()
    key = f"{args.repo}#{tag}"
    record = state.get(key, {}) if not args.force else {}
    if record.get("no_post_reason"):
        print(f"{key}: no post, the editor's decision: {record['no_post_reason']}")
        return 0
    announcement = record.get("text") or compose_announcement(
        tag, rel.get("body", ""), args.repo, copy
    )
    has_link = rel["url"] in announcement
    discord_ok = True
    if args.discord_channel and not args.dry_run:
        text = announcement.removesuffix("\n\nRelease notes in the reply.")
        if not has_link:
            text = f"{text}\n\n{rel['url']}"
        if not _discord_step(args, state, key, record, text):
            # Discord is an independent channel: a failure here must not
            # suppress the X announcement. Record it so the exit code still
            # reports the failure for the timer, but keep going to the X steps.
            discord_ok = False
        if any(record.get(f"discord_{c}_id") for c in args.discord_channel):
            _keep_words(state, record, announcement, copy)
    if args.skip_x:
        return 0 if discord_ok else 1
    # "org_tweet_id" in record with value None = posted but ID unknown; quote is
    # not recoverable without the ID, so treat this as a complete (degraded) state.
    _org_id_unknown = "org_tweet_id" in record and record["org_tweet_id"] is None
    if record.get("announced_at") and (
        args.skip_quote or "bob_quote_id" in record or _org_id_unknown
    ):
        # Clear stale quote-pending marker when skip_quote is in effect so a
        # later normal run can post the missing quote without --force.
        if args.skip_quote and _pending_key("bob_quote_id") in record:
            record.pop(_pending_key("bob_quote_id"))
            save_state(state)
        print(f"{key}: already announced ({record.get('org_tweet_id')})")
        return 0 if discord_ok else 1

    link_reply = rel["url"]
    quote_text = compose_quote(tag, args.repo)

    print(f"--- announcement (@{args.org_account}) ---\n{announcement}\n")
    if not has_link:
        print(f"--- link reply ---\n{link_reply}\n")
    if not args.skip_quote:
        print(f"--- Bob quote ---\n{quote_text}\n")
    if args.dry_run:
        with tempfile.TemporaryDirectory() as folder:
            picture, lost = _get_picture(args, copy, announcement, Path(folder))
        if picture or lost:
            print(f"--- picture ---\n{lost or ' '.join(picture[:2])}\n")
        print("dry-run: nothing posted")
        return 0

    org_id = record.get("org_tweet_id")
    if "org_tweet_id" not in record:
        with tempfile.TemporaryDirectory() as folder:
            # Before the pending marker: a run killed in here has posted nothing.
            picture, lost = _get_picture(args, copy, announcement, Path(folder))
            if not _begin_post(state, key, record, "org_tweet_id"):
                return 1
            posted, org_id, out = _post(
                ["post", announcement, *picture], account=args.org_account
            )
        if not posted:
            if _is_post_never_created(out):
                # X rejected the request (e.g. 403 monthly spend cap), so no
                # tweet exists. Clear the marker so a later run retries instead
                # of refusing forever over a side effect that never happened.
                # This run still exits non-zero: the rejection is real and the
                # timer should surface it.
                print(
                    f"{key}: X rejected the announcement (nothing was posted); "
                    "cleared the pending marker so a later run can retry",
                    file=sys.stderr,
                )
                record.pop(_pending_key("org_tweet_id"), None)
                save_state(state)
            # Otherwise keep the pending marker so a later run refuses blind
            # retry. Use --force to reset if certain no tweet was posted.
            return 1
        _keep_words(state, record, announcement, copy)
        if left_out := _LEFT_OUT_RE.search(out):
            lost = left_out[1]
        if lost:
            print(f"{key}: posted without its picture: {lost}", file=sys.stderr)
        if picture or lost:
            record["picture"] = f"left out: {lost}" if lost else "posted"
        _finish_post(state, record, "org_tweet_id", org_id)
    if org_id is None:
        # The org tweet was posted but its ID was not captured.  The reply and
        # quote steps both need the ID, so they cannot be posted automatically.
        # Mark as announced (degraded: no reply or quote) so that subsequent
        # timer runs do not permanently fail.
        # To add the missing reply and quote: edit the state file to set
        # org_tweet_id to the actual tweet ID and remove announced_at, then re-run.
        print(
            f"{key}: org tweet was posted but its ID is unknown; "
            "reply and quote skipped — marking as announced (degraded). "
            f"Recovery: set org_tweet_id in {STATE_FILE}, remove announced_at, then re-run.",
            file=sys.stderr,
        )
        record["announced_at"] = datetime.now(timezone.utc).isoformat()
        save_state(state)
        return 0 if discord_ok else 1

    if has_link and not {"link_reply_id", _pending_key("link_reply_id")} & set(record):
        record["link_reply_skip_reason"] = "the post has the link"
        _finish_post(state, record, "link_reply_id", None)
    link_reply_id = record.get("link_reply_id")
    if "link_reply_id" not in record:
        if not _begin_post(state, key, record, "link_reply_id"):
            return 1
        posted, link_reply_id, out = _post(
            ["post", link_reply, "--reply-to", org_id], account=args.org_account
        )
        if not posted:
            if _is_post_never_created(out):
                # Same reasoning as the announcement step: a definite rejection
                # means no reply exists, so the marker would only wedge the tag.
                print(
                    f"{key}: X rejected the link reply (nothing was posted); "
                    "cleared the pending marker so a later run can retry",
                    file=sys.stderr,
                )
                record.pop(_pending_key("link_reply_id"), None)
                save_state(state)
            # Otherwise keep the pending marker so a later run refuses blind retry.
            return 1
        _finish_post(state, record, "link_reply_id", link_reply_id)

    quote_id = record.get("bob_quote_id")
    if not args.skip_quote and "bob_quote_id" not in record:
        if not _begin_post(state, key, record, "bob_quote_id"):
            return 1
        posted, quote_id, out = _post(["post", quote_text, "--quote", org_id])
        if not posted and _is_unquotable(out):
            # Permanent for this lane, not an ambiguous side effect: no tweet
            # was created, and retrying will fail identically forever. Record
            # the skip so the pending marker clears and later runs exit 0.
            reason = (
                "X API rejects the quote: Bob is neither the author of nor "
                f"mentioned in the @{args.org_account} announcement"
            )
            print(f"{key}: bob_quote skipped — {reason}", file=sys.stderr)
            record["bob_quote_skip_reason"] = reason
            quote_id = None
        elif not posted:
            if _is_post_never_created(out):
                # No quote exists: retry only this step after credentials or
                # API access recover, preserving the announcement and reply.
                print(
                    f"{key}: quote failed (nothing was posted); "
                    "cleared the pending marker so a later run can retry",
                    file=sys.stderr,
                )
                record.pop(_pending_key("bob_quote_id"), None)
                save_state(state)
            # Otherwise keep the pending marker so a later run refuses blind retry.
            return 1
        _finish_post(state, record, "bob_quote_id", quote_id)

    # When --skip-quote is in effect, clear any stale quote-pending marker so
    # a later run without --skip-quote can post the missing quote without --force.
    if args.skip_quote:
        record.pop(_pending_key("bob_quote_id"), None)
    record["announced_at"] = datetime.now(timezone.utc).isoformat()
    save_state(state)
    quote_note = quote_id
    if quote_id is None and record.get("bob_quote_skip_reason"):
        quote_note = "skipped"
    print(f"announced {key}: org={org_id} quote={quote_note}")
    return 0 if discord_ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default="gptme/gptme")
    ap.add_argument("--tag", default=None, help="announce this tag (default: latest)")
    ap.add_argument("--org-account", default="gptmeorg")
    ap.add_argument("--skip-quote", action="store_true")
    ap.add_argument(
        "--discord-channel",
        action="append",
        default=[],
        metavar="CHANNEL_ID",
        help="also post the announcement to this Discord channel (repeatable; "
        "needs DISCORD_TOKEN); each channel is ledgered and posted once",
    )
    ap.add_argument(
        "--skip-x",
        action="store_true",
        help="skip the X/Twitter steps (Discord-only run or backfill)",
    )
    ap.add_argument(
        "--copy-from",
        metavar="OWNER/REPO:FOLDER",
        help="take the post and the release-page summary from the editor's file in "
        "this folder (read with gh); see release_copy.py for the format",
    )
    ap.add_argument(
        "--copy-wait-hours",
        type=float,
        default=6,
        help="with --copy-from: how long after its publication a release waits for the "
        "editor before it goes out with the default text (default 6); up to two hours "
        "more while GitHub's rate limit keeps the file from being read",
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--max-age-days",
        type=int,
        default=14,
        help="skip releases published more than this many days ago (default 14; "
        "ignored when --tag is given explicitly)",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help=(
            "re-announce a done tag or clear stale pending markers left by a "
            "crashed run; resets all per-tag state, so a partially-completed "
            "announcement may re-post already-sent tweets"
        ),
    )
    args = ap.parse_args()

    rel = latest_release(args.repo, args.tag)
    if rel is None:
        return 1
    tag = rel["tagName"]
    if rel.get("isPrerelease"):
        print(f"{tag}: prerelease — skipping")
        return 0
    # Freshness gate: gh's "latest release" is the newest NON-prerelease, which
    # for repos whose recent releases are all betas can be YEARS old (incident
    # 2026-08-24: announced ActivityWatch v0.13.2, a June-2024 release, as new
    # from @ActivityWatchIt; deleted 2026-08-26). Only announce releases
    # published within --max-age-days unless a --tag was given explicitly.
    # Also skip the gate when --force is used: force is the documented recovery
    # path for clearing stale pending markers (handles crashed runs), and it
    # must reach _main regardless of release age.
    if not args.tag and not args.force:
        from datetime import datetime, timezone

        published = rel.get("publishedAt") or ""
        try:
            age_days = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(published.replace("Z", "+00:00"))
            ).total_seconds() / 86400
        except (ValueError, TypeError):
            age_days = None
        if age_days is None or age_days > args.max_age_days:
            print(
                f"{tag}: published {published or 'unknown'} ({age_days} days old) "
                f"exceeds --max-age-days={args.max_age_days} — skipping"
            )
            return 0
    if not STABLE_TAG_RE.match(tag):
        print(f"{tag}: not a stable vX.Y.Z tag — skipping")
        return 0
    announce = _announce_with_editor if args.copy_from else _main
    if args.dry_run:
        return announce(args, rel)
    with state_lock():
        return announce(args, rel)


if __name__ == "__main__":
    sys.exit(main())
