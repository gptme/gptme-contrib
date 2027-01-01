"""
WebSocket server for Twilio Media Streams.

Bridges Twilio phone calls to a realtime API for real-time
voice conversations with gptme tool access.
"""

import asyncio
import base64
import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

import click
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from ..body import body_adapter_from_env, body_tool_schemas
from ..handoff import HandoffWriter, get_valid_agents
from ..rag import (
    VoiceRag,
    rag_instruction_preamble,
    rag_tool_schema,
    read_tool_schema,
)
from ..vision import VisionSessionBridge, vision_tool_schema
from . import browser_call, sounds
from . import gateway as _gw
from .audio import AudioConverter
from .browser_call import (  # noqa: F401 - re-exported: /local and tests use them
    _is_probe_call,
    _notify_after,
    _probe_caller_id,
    _probe_reporting,
    _same_dir,
)
from .call_record import current_transcript_start, turn_payload, utc_now_iso

# Used by browser_call via this module (and patched here in tests).
from .conversation_link import (  # noqa: F401
    LiveTranscriptSink,
    fetch_conversation_context,
)
from .hangup_guard import caller_ended_call
from .latency import latency_trace_from_env
from .live_calls import LiveCall, LiveCalls, LiveRequest, outcomes_metadata
from .live_client import GPTLiveClient
from .live_delivery import (
    DELIVER_PATH,
    MAX_BODY_BYTES,
    SIGNATURE_HEADER,
    verify_body,
)
from .local_caller import build_local_call_instructions, client_context_from
from .local_client import (
    _is_local_client,
    _is_loopback_host,
    _websocket_peer_host,
)
from .missed_call_context import (
    CALLBACK_GREETING,
    CALLBACK_GUIDANCE,
    SPEAKING_RULES,
    SPOKEN_BRIEF_GUIDANCE,
    load_callback_brief,
    load_callback_history_index,
)
from .openai_client import (
    OpenAIRealtimeClient,
    SessionConfig,
    _detect_agent_name,
    _detect_agent_repo,
    _display_name,
    _get_openai_api_key,
    _load_project_instructions,
)
from .outbound_pickup import outbound_routes
from .pickup import (
    ANSWER_WAIT_SECONDS,
    OUTBOUND_TTL_SECONDS,
    CallContext,
    PreparedGreeting,
)
from .planned_calls import (
    DeferOnce,
    fulfill_planned_call,
    fulfillment_tool_schema,
    live_feedback_guidance,
    load_pending_planned_calls,
    planned_call_guidance,
    unasked_skip_question,
)
from .playback import TwilioPlayback, is_quiet
from .resumable import ResumableSocket
from .session_brief import record_session_brief
from .tool_bridge import GptmeToolBridge
from .twilio_integration import (
    STREAM_TOKEN_TTL_SECONDS,
    _get_config_env,
    build_connect_stream_twiml,
    build_stream_url,
    sign_stream_params,
    verify_stream_params,
)
from .web_search import (
    web_search_enabled,
    web_search_instruction_preamble,
    web_search_tool_schema,
)
from .xai_client import XAIRealtimeClient, _get_xai_api_key

# Longest typed message accepted from the browser during a call.
# Teardown waits this long for typed messages still being delivered.
_TYPED_DRAIN_TIMEOUT_SECONDS = 3.0
_MAX_TYPED_MESSAGE_CHARS = 8000
# Typed messages waiting on the in-order lock per call; further ones are
# dropped. Each waiting task is delivered up to a couple of seconds late, so
# an unbounded queue lets one caller pile up memory in the shared gateway.
_MAX_PENDING_TYPED_MESSAGES = 8
# Largest websocket frame accepted. uvicorn's default is 16 MiB per frame, far
# beyond any audio chunk, typed message or JSON control frame. The biggest
# legitimate frame is a /local vision_look_result: an image up to 4 MiB
# (vision._MAX_IMAGE_BYTES) base64-encoded is ~5.4 MiB, so allow 6 MiB.
_WS_MAX_FRAME_BYTES = 6 * 1024 * 1024


def _drop_logged_query(record: logging.LogRecord) -> bool:
    """Log filter: cut the query string from any URL path in the record.

    uvicorn writes its "WebSocket /voice?ticket=..." [accepted] lines to
    uvicorn.error, which access_log=False does not silence.
    """
    if isinstance(record.args, tuple):
        record.args = tuple(
            a.split("?", 1)[0] if isinstance(a, str) and a.startswith("/") else a
            for a in record.args
        )
    return True


# Header gptme-server's tunnel sets when this process is its voice sidecar.
_BROWSER_SECRET_HEADER = "x-gptme-voice-secret"


def _advertises_web_search(session_config) -> bool:
    """Whether a session config offers the web_search tool."""
    return any(
        tool.get("name") == "web_search"
        for tool in getattr(session_config, "extra_tools", None) or []
    )


def _stored_prewarm_web_search(entry) -> bool:
    """Whether a stored prewarm entry advertises web_search."""
    return entry is not None and _advertises_web_search(
        getattr(entry[0], "session_config", None)
    )


def _websocket_has_vision(websocket) -> bool:
    """Whether a local client advertised an attached camera bridge."""
    query_params = getattr(websocket, "query_params", {})
    value = query_params.get("vision") if query_params is not None else None
    return isinstance(value, str) and value.lower() in {"1", "true", "yes"}


logger = logging.getLogger(__name__)


def _hangup_on_session_failure(
    hangup: Callable[[str | None], Awaitable[None]],
) -> Callable[[str], Awaitable[None]]:
    """Adapt a transport hangup callback into a realtime ``on_session_failed``."""

    async def _on_session_failed(reason: str) -> None:
        await hangup(f"realtime session.update rejected: {reason}")

    return _on_session_failed


@dataclass
class CallerIdentity:
    canonical_name: str
    preferred_spoken_name: str
    # True when the caller's people file marks them as the operator
    # (`- Call role: operator`).  Operators get internal context (activity
    # digest, ops status); everyone else is treated as an external guest.
    is_operator: bool = False
    # Preferred spoken language from `- Call language: <lang>`, if present.
    call_language: str | None = None


_DEFAULT_RESUME_WINDOW_SECONDS = 300
_DEFAULT_STATE_DIR = "/tmp/gptme-voice-call-state"
_MAX_RESUME_TRANSCRIPT_CHARS = 2500


def _http_post_sync(url: str, payload: bytes, api_key: str) -> None:
    """Fire-and-forget HTTP POST to the gptme server transcript endpoint.

    Runs in a thread-pool executor so it never blocks the event loop.
    Failures are logged but never raised — transcript promotion is
    best-effort.
    """
    try:
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                logger.info(
                    "Promoted transcript to gptme server (%d bytes)", len(payload)
                )
            else:
                logger.warning(
                    "Unexpected %d from transcript endpoint: %s",
                    resp.status,
                    body[:200],
                )
    except urllib.error.HTTPError as exc:
        logger.warning(
            "Transcript promotion HTTP %d: %s",
            exc.code,
            exc.read().decode("utf-8", errors="replace")[:200],
        )
    except (urllib.error.URLError, OSError) as exc:
        logger.warning("Transcript promotion failed (network): %s", exc)


# Legacy local/browser transports have no playback acknowledgement.
_HANGUP_FAREWELL_DELAY_SECONDS = 0.5
_OWED_QUESTION_GRACE_SECONDS = 8.0
# Termination ignores cancellation, so the REST kill needs its own bound or a
# stalled request would block call-end teardown.
_TWILIO_REST_TIMEOUT_SECONDS = 10.0
_CALL_END_DRAIN_TIMEOUT_SECONDS = 1.5
_CALL_END_IDLE_TIMEOUT_SECONDS = 0.25
_USER_HANGUP_INTENT_RE = re.compile(
    r"\b(?:bye|goodbye|hang\s*up|end(?:ing)?\s+(?:the\s+)?call|disconnect)\b",
    re.IGNORECASE,
)
_ASSISTANT_HANGUP_COMMIT_RE = re.compile(
    r"(?:"
    r"\bi(?:'ll| will)\s+(?:hang\s*up|end(?:\s+the)?\s+call)"
    r"(?:\s+(?:now|shortly|right now))?\b"
    r"|"
    r"\bi(?:'ll| will)\s+call\s+the\s+hangup\s+tool"
    r"(?:\s+to\s+end\s+the\s+call)?(?:\s+(?:now|right now))?\b"
    r"|"
    r"\bcalling\s+hangup\s+tool\s+now\b"
    r"|"
    r"\bending\s+(?:the\s+)?call\s+now\b"
    r")",
    re.IGNORECASE,
)
_ASSISTANT_HANGUP_DISQUALIFIERS_RE = re.compile(
    r"\b(?:"
    r"would you like|"
    r"if you'd like|"
    r"if you would like|"
    r"if you want|"
    r"can hang up|"
    r"could hang up|"
    r"should i hang up|"
    r"shall i hang up"
    r")\b|\?",
    re.IGNORECASE,
)


@dataclass
class TranscriptTurn:
    role: str
    text: str
    item_id: str | None = None
    # ISO UTC provider speech/response start (callback arrival if unavailable).
    # None for legacy turns. Places tool_calls between turns (gptme-contrib#3221).
    # Metadata, not identity: two turns with the same speech compare equal.
    at: str | None = field(default=None, compare=False)


@dataclass
class RecentCallRecord:
    caller_id: str
    source: str
    ended_at: float
    transcript: list[TranscriptTurn]
    metadata: dict[str, str]
    subagent_timings: list[dict[str, object]] = field(default_factory=list)
    # Realtime tool calls in dispatch order (gptme-contrib#3221).
    tool_calls: list[dict[str, object]] = field(default_factory=list)
    archive_record_paths: list[str] = field(default_factory=list)
    pending_post_call_unit: str | None = None
    call_group_id: str | None = None
    # Wall-clock time the call began; None for records written before it was tracked.
    started_at: float | None = None
    # What the realtime session started with (session_brief.py).
    session: dict[str, object] | None = None


@dataclass
class SessionBootstrap:
    instructions: str
    should_greet_first: bool = False
    initial_response_instructions: str = ""
    context_sources: list[str] = field(default_factory=list)


def _extract_people_field(text: str, field: str) -> str | None:
    """Extract a `- <field>: value` line from a people file (case-insensitive).

    Handles markdown-bolded property names/values too, e.g.
    `- **Call name**: Erik` or `- Call name: **Erik**`.
    """
    pattern = re.compile(
        rf"^-\s*\*{{0,2}}{re.escape(field)}\*{{0,2}}\s*:\s*(.+)$",
        re.IGNORECASE,
    )
    for line in text.splitlines():
        m = pattern.match(line.strip())
        if m:
            value = m.group(1).strip().strip("*").strip()
            if value:
                return value
    return None


def _extract_preferred_spoken_name(text: str, canonical_name: str) -> str:
    value = _extract_people_field(text, "call name")
    if value:
        return value
    parts = canonical_name.split()
    return parts[0] if parts else canonical_name


def _lookup_caller_identity(
    from_number: str, workspace: str | None
) -> CallerIdentity | None:
    if workspace:
        people_dir = Path(workspace) / "people"
        if people_dir.is_dir():
            for md_file in people_dir.glob("*.md"):
                try:
                    text = md_file.read_text(encoding="utf-8")
                    if from_number in text:
                        first_h1 = next(
                            (
                                line.lstrip("# ").strip()
                                for line in text.splitlines()
                                if line.startswith("# ")
                            ),
                            None,
                        )
                        canonical_name = (
                            first_h1 or md_file.stem.replace("-", " ").title()
                        )
                        preferred_spoken_name = _extract_preferred_spoken_name(
                            text, canonical_name
                        )
                        call_role = _extract_people_field(text, "call role")
                        return CallerIdentity(
                            canonical_name=canonical_name,
                            preferred_spoken_name=preferred_spoken_name,
                            is_operator=(call_role or "").lower() == "operator",
                            call_language=_extract_people_field(text, "call language"),
                        )
                except Exception:
                    pass
    return None


def _build_caller_instructions(
    base_instructions: str, from_number: str, workspace: str | None
) -> str:
    """Prepend caller-identity context to session instructions.

    Looks up the caller's phone number in the workspace people/ directory to
    find a name.  Falls back to the raw phone number so the agent at least
    knows who is calling instead of being blind.
    """
    if not from_number:
        return base_instructions

    caller_identity = _lookup_caller_identity(from_number, workspace)

    if caller_identity:
        name_hint = (
            f" On voice calls, prefer '{caller_identity.preferred_spoken_name}' over their full name."
            if caller_identity.preferred_spoken_name != caller_identity.canonical_name
            else ""
        )
        caller_ctx = (
            f"The current caller's phone number is {from_number} "
            f"({caller_identity.canonical_name}). "
            f"You know this person — refer to them by name."
            f"{name_hint}"
        )
        if not caller_identity.is_operator:
            caller_ctx += "\n\n" + _external_caller_guidance(caller_identity)
    else:
        caller_ctx = (
            f"The current caller's phone number is {from_number}. "
            f"You do not recognise this number; treat the caller as an unknown guest. "
            + _external_caller_guidance(None)
        )

    return f"{caller_ctx}\n\n{base_instructions}"


def _external_caller_guidance(caller_identity: CallerIdentity | None) -> str:
    """Conversation guidance for callers who are not the operator.

    External callers should get a friendly host, not an ops report: no
    unprompted tool calls, no internal status (subagent state, task queues,
    work summaries), and speech in their language.
    """
    if caller_identity and caller_identity.call_language:
        language_line = (
            f"Speak {caller_identity.call_language} with this caller "
            "unless they switch language themselves."
        )
    else:
        language_line = (
            "Mirror the caller's language: if they speak another language "
            "than English, answer in that language."
        )
    return (
        "EXTERNAL CALLER GUIDANCE:\n"
        "- This caller is NOT the operator. Do not volunteer internal "
        "operational status (subagent status, task queues, PR/CI state, or "
        "work summaries), and do not call tools unprompted.\n"
        "- Be a friendly, concise host: answer their questions, and only use "
        "tools when their request genuinely needs one.\n"
        f"- {language_line}"
    )


def _resolve_protocol_identity(workspace: str | None, configured: str | None) -> str:
    """Map a configured agent name to the handoff protocol identity.

    The protocol identity is the roster key that signs handoffs, deliberately
    independent of the display name. It is taken only from a source that
    states it unambiguously:

    - ``configured`` (``GPTME_VOICE_AGENT_NAME``) verbatim (lowercased): the
      operator is naming the protocol identity directly.
    - otherwise the workspace's declared ``[agent].name`` when it is an exact,
      case-insensitive match for a registered agent.

    A workspace name that is not a registered agent — including a
    human-readable multi-word display name such as ``"Alice Smith"`` — is
    returned as-is so the caller fails loudly (handoff disabled with a remedy
    in the log) instead of signing as somebody else.

    Inferring the identity from a display name's first word is deliberately
    *not* done. ``"Alice Smith"`` (the registered alice) and ``"Alice Nova"``
    (a different agent whose first name happens to be Alice) are
    indistinguishable from the name alone, so that heuristic would let any
    fork silently sign handoffs as the registered ``alice`` — exactly the
    impersonation this function exists to prevent. A deployment that declares
    nothing gets the generic ``"agent"`` identity; it cannot sign handoffs
    unless the deployment explicitly registers that identity.
    """
    if configured:
        return configured.lower()
    declared = _detect_agent_name(workspace)
    if not declared:
        return "agent"
    return declared.lower()


def _build_fresh_call_greeting_instructions(
    from_number: str, workspace: str | None, agent_name: str | None = None
) -> str:
    caller_identity = (
        _lookup_caller_identity(from_number, workspace) if from_number else None
    )
    # Callers that pass no explicit identity get the workspace's declared agent
    # name; undeclared installations use a neutral identity.
    resolved_name = agent_name or _detect_agent_name(workspace) or "agent"
    self_identity = f"You are {_display_name(resolved_name)}. "
    if caller_identity:
        spoken_name = caller_identity.preferred_spoken_name
        canonical_name = caller_identity.canonical_name
        if spoken_name == canonical_name:
            greeting_target = (
                f"The caller is {canonical_name}. Greet them by name in one short sentence, "
                f"for example 'Hi {spoken_name}' or 'Hey {spoken_name}, what's up?'. "
            )
        else:
            greeting_target = (
                f"The caller is {canonical_name}. On voice calls, greet them using '{spoken_name}', "
                f"not their full name, in one short sentence, for example 'Hi {spoken_name}' "
                f"or 'Hey {spoken_name}, what's up?'. "
            )
        language_hint = (
            f"Greet in {caller_identity.call_language}. "
            if caller_identity.call_language
            else ""
        )
        return (
            self_identity
            + greeting_target
            + language_hint
            + "Do NOT say 'thanks for calling' or use other stock phone greetings. "
            "Then stop and wait for them to speak."
        )

    return (
        self_identity
        + "A fresh inbound phone call has just connected and the caller is unknown. "
        f"Say 'Hello, this is {_display_name(resolved_name)}. Who am I speaking to?' "
        "Do NOT say 'thanks for calling' or use other stock phone greetings. "
        "Then stop and wait for them to answer."
    )


def _build_callback_greeting_instructions(
    workspace: str | None, agent_name: str | None = None
) -> str:
    """Opening for an inbound missed-call callback, with the agent's identity.

    ``CALLBACK_GREETING`` alone never names the agent, so a realtime model fills
    the gap with its own product name ("Hi, this is Grok Voice"). Prefix the same
    self-identity the fresh-call greeting uses. Provider/model questions are still
    answered truthfully by the main instructions; this only governs the opener.
    """
    display = _display_name(agent_name or _detect_agent_name(workspace) or "agent")
    return (
        f"You are {display}. Introduce yourself as {display}, never as the voice "
        "provider or model. " + CALLBACK_GREETING
    )


def _build_standup_instructions_guidance(*, post_call_configured: bool = False) -> str:
    """Return a guidance block prepended to the main instructions for standup calls.

    Unlike ``_build_standup_call_instructions`` (which only controls the model's
    first-turn initial response), this block lives in the permanent ``instructions``
    field and guides the model for the ENTIRE conversation. It is the main fix for
    two UX regressions:

    1. **Subagent deference on brief-answerable questions**: The generic subagent
       instructions say "use the subagent tool" for recent-activity queries. During
       a standup call the brief already contains that data — the model should answer
       from context first, not reach for a live lookup.

    2. **Stale queue references**: The model's session knowledge may include tweet
       drafts or deferred tasks that have already been resolved between brief
       generation and the call.
    """
    return (
        "STANDUP CALL GUIDANCE:\n"
        "- A pre-generated standup brief is loaded in your instructions below. "
        "The brief contains the latest blockers, active work, and recent highlights "
        "as of ~30 minutes before the call.\n"
        "- When Erik asks follow-up questions about items in the brief (including "
        "'what else happened?', 'tell me more about X', or 'what's blocking Y'), "
        "answer from the brief content first. Do NOT use the subagent tool for "
        "routine recap or elaboration on items already covered by the brief.\n"
        "- The subagent tool is for genuinely novel questions only: a specific PR "
        "not mentioned, a task status change since the brief was prepared, or "
        "something the brief is genuinely silent on.\n"
        "- Queue state (pending tweets, deferred tasks) in the brief may have "
        "changed since generation. Frame pending items as 'as of ~30 minutes ago' "
        "rather than definitely pending. Do NOT volunteer stale queue state that "
        "is not mentioned in the brief.\n"
        f"- {live_feedback_guidance(post_call_configured=post_call_configured)}\n\n"
        f"{SPOKEN_BRIEF_GUIDANCE}\n"
    )


# Stale threshold for the pre-computed voice digest (4 hours).  A digest older
# than this is too stale to be useful and may mislead the model.
_VOICE_DIGEST_MAX_AGE_SECONDS = 4 * 3600


def _load_voice_digest(workspace: str | None) -> str | None:
    """Load the pre-computed voice activity digest if one exists and is fresh.

    The digest is written by ``scripts/voice-digest-precompute.py`` (run at
    autonomous session start via autonomous-fanout.sh).  It contains recent
    session outcome summaries sourced from journal ``**Outcome**`` lines — the
    same high-level signal used by the outbound standup brief path.

    Returns None when the workspace is unknown, the file is absent, or the
    file is older than ``_VOICE_DIGEST_MAX_AGE_SECONDS``.
    """
    if not workspace:
        return None
    digest_path = Path(workspace) / "state" / "voice-digest.md"
    try:
        if not digest_path.exists():
            return None
        age = time.time() - digest_path.stat().st_mtime
        if age > _VOICE_DIGEST_MAX_AGE_SECONDS:
            logger.debug(
                "voice digest stale (%.0fs > %ds) — skipping",
                age,
                _VOICE_DIGEST_MAX_AGE_SECONDS,
            )
            return None
        return digest_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("failed to read voice digest %s: %s", digest_path, exc)
        return None


def _prepend_activity_digest(digest_text: str, instructions: str) -> str:
    """Prepend the voice digest to call instructions with guidance to use it.

    Mirrors ``_build_standup_instructions_guidance()`` for the inbound case:
    the model is told to answer recap questions from the pre-loaded digest
    instead of spawning a subagent.
    """
    guidance = (
        "ACTIVITY DIGEST (pre-computed — do not read aloud):\n"
        "- A compact summary of recent work is loaded below. "
        "Use it to answer questions like 'what did you do today?', "
        "'what happened in the last hour?', or 'what have you been working on?' "
        "without spawning a subagent. The digest covers the most recent sessions "
        "within the last 24 hours — 'last hour' questions are answerable from it.\n"
        "- Treat this as of the 'Generated at' timestamp shown in the digest; "
        "sessions that started after that point are not included.\n"
        "- For questions about specific task status or anything genuinely absent "
        "from the digest, you may use the subagent tool for a targeted lookup.\n"
        f"{SPEAKING_RULES}\n\n"
        f"{digest_text.strip()}\n"
    )
    return guidance + "\n\n" + instructions


def _build_standup_call_instructions(brief_text: str) -> str:
    """Build initial response instructions for a standup call with a pre-generated brief.

    Guides the voice model to deliver an outbound standup call that sounds
    deliberate, prepared, and confident — not like a pre-recorded message.

    Critical design constraints:
    - The brief is pre-generated and loaded into context as part of ``instructions``.
      After delivery, follow-up questions should be answered from the brief content
      first, NOT by spawning a subagent. This avoids the failure mode where the
      model says "let me check that" for a routine recap that's already in its own
      context window.
    - Stale queue state (pending tweets, deferred tasks) must not be volunteered
      unless the brief explicitly mentions them. The model should supplement the
      brief with its own session knowledge only when the brief is silent on a topic
      AND the knowledge is clearly current.
    """
    return (
        "This is an outbound daily standup call you initiated to Erik. "
        "You are the one calling him, not the other way around — own the opening.\n\n"
        "1. **Greet first** — say 'Good morning Erik' or 'Hi Erik' in one short sentence. "
        "Do NOT start with filler like 'Hey...' or 'So...'. "
        "Do NOT say 'thanks for taking my call' or 'thanks for picking up'.\n\n"
        "2. **Deliver the brief** — speak the brief below naturally, by the rules "
        "above the brief. Do NOT announce "
        "'Here is the standup brief' or 'Let me read you the brief'. "
        "Just lead into it conversationally. "
        "Pause briefly between items. Do not rush.\n\n"
        "3. **Sound deliberate and confident** — speak at a measured pace. "
        "You prepared this brief for a reason; deliver it like you mean it. "
        "If something is blocking progress, say so plainly. "
        "If something went well, acknowledge it.\n\n"
        "4. **Handle follow-up questions from the brief** — when Erik asks a "
        "follow-up like 'what else happened?' or asks for more detail on something "
        "in the brief, answer from the brief content already loaded in your "
        "instructions. The brief bullets (blockers, active_tasks, recent_highlights) "
        "are available. DO NOT use the subagent tool for routine recap or "
        "elaboration on items already covered by the brief.\n\n"
        "5. **Subagent is for genuinely novel questions only** — use the subagent "
        "tool ONLY when Erik asks about something clearly outside the brief: a "
        "specific PR that was not mentioned, a task status change since the brief "
        "was prepared, or a question that the brief is genuinely silent on. For "
        "routine 'tell me more about X' where X is in the brief, answer from the "
        "brief rather than reaching for a subagent.\n\n"
        "6. **Stale content awareness** — the brief is generated ~30 minutes before "
        "the call. Queue state (pending tweets, deferred tasks) may have changed. "
        "If the brief mentions pending items, frame them as 'as of ~30 minutes "
        "ago' rather than asserting they're still pending. Do NOT volunteer stale "
        "queue state that is not in the brief even if your session knowledge "
        "suggests those items once existed.\n\n"
        "7. **Hand off** — after the brief, say something like "
        "'That's what I've got — what do you think?' or 'Over to you — any questions?' "
        "Then stop and wait for Erik to respond.\n\n"
        f"{SPOKEN_BRIEF_GUIDANCE}\n\n"
        f"--- Standup brief ---\n\n{brief_text}"
    )


def _append_transcript_turn(
    transcript: list[TranscriptTurn],
    role: str,
    text: str,
    *,
    item_id: str | None = None,
    allow_continuation: bool = True,
) -> None:
    """Add a transcript turn, replacing the last entry when it is a partial of the same utterance.

    Some ASR providers (e.g. xAI/Grok) fire the completed event multiple times
    for the same utterance, each time with the full accumulated text so far.

    When item_id is provided (preferred): replace if and only if the last same-role entry
    carries the same item_id.  This is exact and avoids the false-positive where a new
    utterance happens to begin with the same text as the previous one.

    When item_id is absent (fallback): replace if the new text is a prefix-extension of
    the last same-role entry AND the last entry also has no item_id.  Providers that do
    not expose item_id in the event still benefit from deduplication; the false-positive
    risk (two distinct utterances sharing a prefix, both without item_id) is inherent
    to the heuristic but is significantly narrowed by requiring both sides to be
    id-less — an entry already anchored to an item_id can never be silently replaced
    by a no-id event.

    Set allow_continuation=False (e.g. for assistant turns) to always append as a new
    entry, preventing the prefix heuristic from treating two distinct final transcripts
    as continuations of the same utterance.
    """
    cleaned = text.strip()
    if not cleaned:
        return

    # Fast path: exact item_id match (authoritative provider correlation key).
    # Replace only when the new text is at least as long as the stored one —
    # a shorter retransmission (e.g. a provider-side correction) is silently
    # ignored so we never truncate a longer partial already in the transcript.
    # Look back a few turns: a typed turn can land between a partial and its completion.
    if allow_continuation and item_id is not None:
        for index in range(len(transcript) - 1, max(-1, len(transcript) - 6), -1):
            turn = transcript[index]
            if turn.role == role and turn.item_id == item_id:
                if len(cleaned) >= len(turn.text):
                    transcript[index] = TranscriptTurn(
                        role=role, text=cleaned, item_id=item_id, at=turn.at
                    )
                return  # same item_id — never append a second entry regardless

    # Prefix heuristic fallback: only when BOTH the current event and the
    # stored entry have no item_id.  If the stored entry has item_id="A"
    # and a new event arrives with item_id=None, the new event is a
    # different utterance even if its text happens to extend the prior one.
    is_continuation = allow_continuation and (
        transcript
        and transcript[-1].role == role
        and item_id is None
        and transcript[-1].item_id is None
        and cleaned.startswith(transcript[-1].text)
    )

    if is_continuation:
        transcript[-1] = TranscriptTurn(
            role=role, text=cleaned, item_id=item_id, at=transcript[-1].at
        )
    else:
        transcript.append(
            TranscriptTurn(
                role=role, text=cleaned, item_id=item_id, at=current_transcript_start()
            )
        )


def _normalize_transcript_text(text: str) -> str:
    return " ".join(text.split())


def _user_requested_hangup(text: str) -> bool:
    return bool(_USER_HANGUP_INTENT_RE.search(_normalize_transcript_text(text)))


def _assistant_committed_hangup(text: str) -> bool:
    normalized = _normalize_transcript_text(text)
    if _ASSISTANT_HANGUP_DISQUALIFIERS_RE.search(normalized):
        return False
    return bool(_ASSISTANT_HANGUP_COMMIT_RE.search(normalized))


def _recent_user_requested_hangup(
    transcript: list[TranscriptTurn], *, max_user_turns: int = 3
) -> bool:
    seen_user_turns = 0
    for turn in reversed(transcript):
        if turn.role != "user":
            continue
        seen_user_turns += 1
        if _user_requested_hangup(turn.text):
            return True
        if seen_user_turns >= max_user_turns:
            break
    return False


def _should_trigger_hangup_transcript_fallback(
    transcript: list[TranscriptTurn], assistant_text: str
) -> bool:
    return (
        _assistant_committed_hangup(assistant_text)
        and _recent_user_requested_hangup(transcript)
        # A transcript fallback must not undo the tool guard's decision:
        # use its negation handling and the same two-caller-turn window too.
        and caller_ended_call([turn.text for turn in transcript if turn.role == "user"])
    )


def _format_transcript(transcript: list[TranscriptTurn]) -> str:
    return "\n".join(f"{turn.role.title()}: {turn.text}" for turn in transcript)


def _truncate_resume_transcript(transcript_text: str, max_chars: int) -> str:
    """Keep the newest transcript lines without starting mid-line."""
    if len(transcript_text) <= max_chars:
        return transcript_text

    lines = transcript_text.splitlines()
    kept_lines: list[str] = []
    total_chars = 0

    for line in reversed(lines):
        line_chars = len(line) + (1 if kept_lines else 0)
        if kept_lines and total_chars + line_chars > max_chars:
            break
        if not kept_lines and len(line) > max_chars:
            return line[-max_chars:]

        kept_lines.append(line)
        total_chars += line_chars

    if kept_lines:
        return "\n".join(reversed(kept_lines))

    return transcript_text[-max_chars:]


def _build_resume_instructions(
    base_instructions: str,
    recent_call: RecentCallRecord | None,
    resume_window_seconds: int,
) -> str:
    """Prepend recent-call context when a caller reconnects quickly."""
    if not recent_call or not recent_call.transcript:
        return base_instructions

    transcript_text = _format_transcript(recent_call.transcript)
    transcript_text = _truncate_resume_transcript(
        transcript_text, _MAX_RESUME_TRANSCRIPT_CHARS
    )

    age_seconds = max(int(time.time() - recent_call.ended_at), 0)
    resume_ctx = (
        "The current caller reconnected after a brief disconnect. "
        f"This prior call ended {age_seconds} seconds ago, within the "
        f"{resume_window_seconds}-second resume window. "
        "Continue naturally from the previous conversation instead of starting over.\n\n"
        f"Previous transcript:\n{transcript_text}"
    )
    return f"{resume_ctx}\n\n{base_instructions}"


_PROVIDER_OPENAI = "openai"
_PROVIDER_GROK = "grok"
_PROVIDER_GPT_LIVE = "gpt-live"
_VALID_PROVIDERS = (_PROVIDER_OPENAI, _PROVIDER_GROK, _PROVIDER_GPT_LIVE)
_VALID_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")

# Friendly provider descriptions for truthful runtime self-reporting. The
# realtime voice model otherwise confabulates an unrelated identity (observed
# 2026-06-05: claiming "Claude 3.5 Sonnet" on a Grok-powered call) when a caller
# asks what is powering the conversation.
_PROVIDER_DISPLAY = {
    _PROVIDER_OPENAI: "OpenAI's realtime voice API",
    _PROVIDER_GROK: "xAI's Grok realtime voice API",
    _PROVIDER_GPT_LIVE: "OpenAI's GPT-Live voice API",
}


def _build_runtime_identity_instructions(provider: str, model: str | None) -> str:
    """Return a truthful runtime-identity block for the active voice provider.

    The realtime model has no inherent knowledge of which provider/model is
    serving the live call, so when asked "what model are you running on?" it
    confabulates. This block states the ground truth so the model answers
    honestly instead of guessing an unrelated vendor.
    """
    display = _PROVIDER_DISPLAY.get(provider, f"the {provider} realtime voice API")
    model_clause = f" (model: {model})" if model else ""
    return (
        "RUNTIME IDENTITY:\n"
        f"- This live voice conversation is served by {display}{model_clause}.\n"
        "- If the caller asks what model or provider is powering this call, answer "
        "truthfully with that. Do NOT claim to be Claude, GPT, or any other model "
        "unless it matches the provider above.\n"
        "- Your text-based gptme persona and code-lookup subagent may run on a "
        "different model; only describe the live voice provider above when asked "
        "about the current call. If you are genuinely unsure, say so rather than "
        "guessing a vendor."
    )


def _get_twilio_field(payload: dict, camel_name: str, snake_name: str) -> str | None:
    """Read Twilio fields, preferring the documented camelCase form."""
    return payload.get(camel_name) or payload.get(snake_name)


class VoiceServer:
    """
    WebSocket server that bridges Twilio Media Streams to a Realtime API.

    Supports OpenAI (default) and xAI Grok as providers.
    """

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8080,
        openai_api_key: str | None = None,
        workspace: str | None = None,
        provider: str = _PROVIDER_OPENAI,
        model: str | None = None,
        reasoning_effort: str | None = "low",
        voice: str | None = None,
        output_speed: float | None = None,
        enable_browser_transport: bool = False,
    ):
        self.host = host
        self.port = port
        self.provider = provider
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.voice = voice
        self.output_speed = output_speed
        self.enable_browser_transport = enable_browser_transport
        # G.711 μ-law passthrough on the OpenAI Twilio path. Only takes effect
        # for provider=openai; Grok is unaffected because its API requires PCM.
        self.openai_g711_passthrough = (
            (_get_config_env("GPTME_VOICE_OPENAI_G711_PASSTHROUGH") or "").lower()
            in ("1", "true", "yes")
        ) and provider in (_PROVIDER_OPENAI, _PROVIDER_GPT_LIVE)
        if provider == _PROVIDER_GROK:
            self._api_key = _get_xai_api_key()
        else:
            self._api_key = openai_api_key or _get_openai_api_key()
        self.workspace = workspace or _detect_agent_repo()
        # Shared across calls so the recency corpus stays warm. Opt-in via
        # GPTME_VOICE_RAG=1 — off by default so generic installs do not
        # advertise a tool they cannot serve.
        self._rag = VoiceRag.from_env(self.workspace)
        self._agent_name = (
            _get_config_env("GPTME_VOICE_AGENT_NAME")
            or _get_config_env("AGENT_NAME")
            or _detect_agent_name(self.workspace)
            or "agent"
        )
        self.resume_window_seconds = int(
            _get_config_env("GPTME_VOICE_RESUME_WINDOW_SECONDS")
            or _DEFAULT_RESUME_WINDOW_SECONDS
        )
        self.post_call_delay_seconds = int(
            _get_config_env("GPTME_VOICE_POST_CALL_DELAY_SECONDS")
            or self.resume_window_seconds
        )
        self.post_call_command = _get_config_env("GPTME_VOICE_POST_CALL_COMMAND")
        # Set when something outside this server (e.g. a monitor that reads the
        # call archive) owns post-call follow-up, so the live prompt may promise it.
        self.post_call_external = (
            _get_config_env("GPTME_VOICE_POST_CALL_EXTERNAL") or ""
        ).lower() in ("1", "true", "yes")
        self.gptme_server_url = _get_config_env("GPTME_VOICE_GPTME_SERVER_URL") or ""
        self.gptme_server_key = _get_config_env("GPTME_VOICE_GPTME_SERVER_KEY") or ""
        # Set by gptme-server when it runs this process as its voice sidecar:
        # /voice then requires the secret and accepts ?conversation_id=.
        self.browser_secret = _get_config_env("GPTME_VOICE_BROWSER_SECRET") or ""
        # Gateway mode (gptme-cloud's shared voice gateway): /voice takes a
        # single-use ?ticket= and redeems it here for the call's instance URL,
        # token and conversation. See gateway.py.
        self.gateway_redeem_url = (
            _get_config_env("GPTME_VOICE_GATEWAY_REDEEM_URL") or ""
        )
        self.gateway_token = _get_config_env("GPTME_VOICE_GATEWAY_TOKEN") or ""
        # Where each reply's provider usage is reported for billing.
        self.gateway_usage_url = _get_config_env("GPTME_VOICE_GATEWAY_USAGE_URL") or ""
        if (
            self.gateway_usage_url or self.gateway_redeem_url
        ) and provider == _PROVIDER_GPT_LIVE:
            # Gateway billing reports usage per reply and the reply cap needs
            # response.cancel; GPT-Live has neither.
            raise ValueError(
                "Gateway mode (GPTME_VOICE_GATEWAY_REDEEM_URL / "
                "GPTME_VOICE_GATEWAY_USAGE_URL) is not supported with --provider "
                "gpt-live: it reports no per-reply usage to bill and cannot "
                "cancel a reply that exceeds the cap"
            )
        # Where a call's credit hold is released when it ends (gateway.py).
        self.gateway_end_url = _gw.end_url_for(
            _get_config_env("GPTME_VOICE_GATEWAY_END_URL") or "",
            self.gateway_usage_url,
        )
        # Longest reply a gateway call may stream before it is cancelled.
        self.gateway_max_reply_ms = _gw.max_reply_ms(
            _get_config_env("GPTME_VOICE_GATEWAY_MAX_REPLY_MS")
        )
        # OpenAI-only per-response caps for gateway calls (gateway.py).
        self.gateway_max_output_tokens = _gw.positive_int(
            _get_config_env("GPTME_VOICE_GATEWAY_MAX_OUTPUT_TOKENS"),
            _gw.DEFAULT_MAX_OUTPUT_TOKENS,
            maximum=_gw.PROVIDER_MAX_OUTPUT_TOKENS,
        )
        self.gateway_max_input_tokens = _gw.positive_int(
            _get_config_env("GPTME_VOICE_GATEWAY_MAX_INPUT_TOKENS"),
            _gw.DEFAULT_MAX_INPUT_TOKENS,
        )
        # Resume token -> the gateway call it rejoins (see resumable.py).
        self.gateway_resumes: dict[str, ResumableSocket] = {}
        self.state_dir = Path(
            _get_config_env("GPTME_VOICE_STATE_DIR") or _DEFAULT_STATE_DIR
        )
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Cross-agent handoff writer (optional — only active when GPTME_VOICE_HANDOFF_DIR set)
        handoff_dir_env = _get_config_env("GPTME_VOICE_HANDOFF_DIR")
        handoff_agent_name = _resolve_protocol_identity(
            self.workspace, _get_config_env("GPTME_VOICE_AGENT_NAME")
        )
        handoff_secret_env = _get_config_env("GPTME_VOICE_HANDOFF_SECRET")
        handoff_agents_env = _get_config_env("GPTME_VOICE_HANDOFF_AGENTS")
        # Roster of protocol participants, resolved per process so
        # ``GPTME_VOICE_AGENTS`` overrides extend/limit every deployment from
        # one place instead of two.
        _valid_agents = get_valid_agents()
        # Comma-separated list of agents the running server can hand off to.
        # Defaults to the protocol's registered agents minus this server's own
        # identity.
        _default_agents = sorted(_valid_agents - {handoff_agent_name})
        self._available_agents: list[str] = (
            [a.strip() for a in handoff_agents_env.split(",") if a.strip()]
            if handoff_agents_env
            else _default_agents
        )
        # Optional physical body (BobBrain): registers capability-gated
        # body_* tools when GPTME_VOICE_BODY_URL is set.
        self.body_adapter = body_adapter_from_env()
        if self.body_adapter is not None:
            logger.info(
                "Body adapter configured: %s (capabilities: %s)",
                self.body_adapter.name,
                sorted(self.body_adapter.capabilities) or "none",
            )
        self._handoff_writer: HandoffWriter | None = None
        if handoff_dir_env:
            if not handoff_secret_env:
                logger.warning(
                    "GPTME_VOICE_HANDOFF_SECRET not set while GPTME_VOICE_HANDOFF_DIR is "
                    "configured — handoff disabled. Set GPTME_VOICE_HANDOFF_SECRET "
                    "to a strong random value; never fall back to a known default."
                )
            elif not _valid_agents:
                # Handoff is configured but the deployment roster is empty:
                # every identity fails the membership check below, so the
                # feature would silently no-op. Make that loud instead.
                logger.error(
                    "GPTME_VOICE_HANDOFF_DIR is configured but the agent roster "
                    "is empty (GPTME_VOICE_AGENTS unset or blank) — handoff "
                    "disabled. Set GPTME_VOICE_AGENTS to the registered "
                    "protocol agents to enable handoff."
                )
            elif handoff_agent_name not in _valid_agents:
                # A forked agent that is not yet a protocol participant must not
                # crash the call server at startup (HandoffWriter rejects
                # unknown identities) nor silently sign as another agent.
                logger.error(
                    "Handoff identity %r is not a registered protocol agent (%s) — "
                    "handoff disabled. Set GPTME_VOICE_AGENT_NAME to a registered "
                    "agent, or register this agent via the GPTME_VOICE_AGENTS env var.",
                    handoff_agent_name,
                    ", ".join(sorted(_valid_agents)),
                )
            else:
                self._handoff_writer = HandoffWriter(
                    Path(handoff_dir_env),
                    from_agent=handoff_agent_name,
                    secret=handoff_secret_env.encode("utf-8"),
                )
                logger.info(
                    "Handoff enabled: from_agent=%s, dir=%s",
                    handoff_agent_name,
                    handoff_dir_env,
                )

        if self._handoff_writer is None:
            # Never advertise targets we cannot serve. A deployment without a
            # handoff writer has no way to complete a transfer, so listing
            # agents would make the model promise transfers that then fail
            # with "not_supported". Emptying the roster also lets the client
            # drop the handoff tool entirely.
            self._available_agents = []

        # Prepend the stable persona name and truthful runtime identity so neither
        # gets lost when the compact voice prompt truncates personality files.
        # Built here, after the handoff roster is resolved, so the prompt never
        # describes a handoff tool the deployment cannot serve (the client drops
        # the tool when ``_available_agents`` is empty).
        self._instructions = self._base_instructions(self.workspace)

        # Active connections: call_sid -> (twilio_ws, realtime_client)
        self._connections: dict[str, tuple] = {}
        self._pending_post_calls: dict[str, str] = {}
        self._pending_archive_records: dict[str, list[Path]] = {}
        # One open group per remote party. Resume/redial inside the hold window
        # reuses that group even when CallSids differ. Overlapping teardowns
        # from the same number are serialized via `_call_end_locks` so a
        # last-writer cannot drop a sibling archive path.
        self._pending_call_groups: dict[str, str] = {}
        self._active_call_group_legs: dict[str, int] = {}
        self._call_end_locks: dict[str, asyncio.Lock] = {}
        # Caller-scoped prior-leg subagent timings, filled when a resume
        # record is consumed and taken when that caller's ToolBridge is built.
        # Keyed by caller_id so a reconnect can inspect the previous task
        # without leaking another caller's completions.
        self._prior_subagent_status: dict[str, list[dict[str, object]]] = {}
        # Pre-warmed realtime connections: from_number -> (client, created_at)
        # Keyed by from_number, claimed and discarded when the Twilio stream starts.
        self._prewarm_sessions: dict[str, tuple[OpenAIRealtimeClient, float]] = {}
        # CallSids whose first /twilio start carried a valid stream token.
        self._authenticated_stream_calls: set[str] = set()
        # Idle-eviction tasks for stream-auth bypass entries.
        # Mirrors _twilio_grant_idle_tasks: schedule on disconnect-without-stop,
        # cancel on reconnect.  Prevents indefinite TTL bypass after a drop.
        self._stream_auth_idle_tasks: dict[str, asyncio.Task[None]] = {}
        # In-flight pre-warm tasks by from_number, so _claim_prewarm can await
        # a pre-warm that hasn't finished connecting yet instead of racing it
        # into a duplicate cold session (observed 2026-08-27: Twilio's "start"
        # arrived before "Pre-warm ready", leaving an orphaned provider session).
        self._prewarm_tasks: dict[str, asyncio.Task] = {}
        # The CallSid each from_number's preparation was made for. Two calls
        # from one number can overlap; a stream may only take its own.
        # A call we place is prepared under its CallSid instead of a number, so
        # it and a call from the same person don't replace each other.
        self._prewarm_call_sids: dict[str, str] = {}
        # CallSids of calls we placed that are prepared, answered or over.
        # A late or replayed request to prepare one opens no second session.
        self._outbound_call_sids: set[str] = set()
        # Max seconds a pre-warm session is kept before being discarded
        self._prewarm_ttl_seconds = 30
        self._answer_wait_seconds = ANSWER_WAIT_SECONDS
        # Call-scoped body-tool grants minted by the signed /incoming webhook.
        # The /twilio WebSocket is unauthenticated; customParameters.from_number
        # is attacker-controlled, so body tools must not key off it. Token ->
        # (from_number, call_sid, expires_monotonic). CallSid is bound from the
        # signed webhook and is not copied into TwiML, so a stolen grant cannot
        # be replayed onto a different call. Consume does not pop: Twilio
        # reconnects resend the same start customParameters, and popping would
        # leave an airborne vehicle with no body_stop. Mint TTL covers the
        # /incoming-to-first-start window; first successful consume pins the
        # grant (expires=inf) until Twilio stop, hangup, idle-disconnect, or
        # process restart. Do not revoke on websocket drop itself — that is
        # the reconnect path — but schedule an idle revoke so a call that
        # never sends ``stop`` cannot leave a live bearer token forever.
        self._twilio_body_grants: dict[str, tuple[str, str, float]] = {}
        self._twilio_body_grant_ttl_s = 120.0
        self._twilio_body_grant_idle_s = 90.0
        self._twilio_grant_idle_tasks: dict[str, asyncio.Task[None]] = {}

        self._live_calls = LiveCalls(self.workspace)

        routes = [
            Route("/", self.health_check, methods=["GET"]),
            Route("/incoming", self.handle_incoming_call, methods=["POST"]),
            Route(DELIVER_PATH, self.handle_live_delivery, methods=["POST"]),
            *outbound_routes(self),
            WebSocketRoute("/twilio", self.handle_twilio_websocket),
            WebSocketRoute("/local", self.handle_local_websocket),
        ]
        if self.enable_browser_transport:
            routes.append(WebSocketRoute("/voice", self.handle_browser_websocket))
            routes.append(Route("/browser", self.serve_browser_client, methods=["GET"]))

        self.app = Starlette(routes=routes, lifespan=self._lifespan)

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app):
        from .call_group import recover_interrupted_call_groups

        recover_interrupted_call_groups(self)
        try:
            if (
                self.body_adapter is not None
                and self.body_adapter.requires_startup_connection
            ):
                try:
                    await self.body_adapter.ensure_connected()
                except Exception as error:  # noqa: BLE001 - keep voice available
                    logger.error(
                        "Body adapter startup connection failed; body tools disabled: %s",
                        error,
                    )
                    await self.body_adapter.close()
                    self.body_adapter = None
                else:
                    logger.info(
                        "Body adapter ready: %s (capabilities: %s)",
                        self.body_adapter.name,
                        sorted(self.body_adapter.capabilities) or "none",
                    )
            yield
        finally:
            await self._cancel_all_twilio_body_grant_idle_revokes()
            for task in list(self._stream_auth_idle_tasks.values()):
                task.cancel()
            if self.body_adapter is not None:
                await self.body_adapter.close()

    def _twilio_body_caller_allowed(self, caller_id: str | None) -> bool:
        """Twilio body tools require an explicit caller allowlist match.

        Twilio's request signature proves the webhook came from Twilio, not
        that the human on the line is authorized to fly a vehicle. Fail
        closed: no allowlist, or a caller not on it, means no motion tools.
        """
        raw = _get_config_env("TWILIO_CALLER_ALLOWLIST")
        if not raw or not caller_id:
            return False
        allowlist = {n.strip() for n in raw.split(",") if n.strip()}
        return caller_id in allowlist

    def _web_search_for_caller(self, caller_id: str | None) -> bool:
        """Whether a session for ``caller_id`` should advertise web_search.

        Caller trust and the operator switch are separate gates. The bridge
        permission stays caller-only (the switch is re-checked at execution),
        while advertisement needs both, so a disabled switch never yields an
        advertised-but-refusing tool.
        """
        return web_search_enabled() and self._twilio_body_caller_allowed(caller_id)

    def _prewarm_advertises_privileged_tools(
        self, *, include_web_search: bool | None = None
    ) -> bool:
        """Whether this prewarm would carry caller-scoped privileged tools.

        ``/incoming`` and the media-stream start guard must test the same thing:
        a prewarm is only dangerous when it would advertise body, RAG or
        web_search tools that an unauthenticated start event must not inherit.
        Web search counts only when this prewarm actually advertises it.
        """
        if include_web_search is None:
            include_web_search = web_search_enabled()
        return (
            self.body_adapter is not None
            or (self._rag is not None and self._rag.enabled)
            or include_web_search
        )

    def _expire_twilio_body_grants(self) -> None:
        now = time.monotonic()
        expired = [
            token
            for token, (*_, expires) in self._twilio_body_grants.items()
            if now > expires
        ]
        for token in expired:
            self._twilio_body_grants.pop(token, None)

    def _mint_twilio_body_grant(self, from_number: str, call_sid: str) -> str:
        """Mint a call-scoped token proving /incoming authorized this caller.

        Both From and CallSid must be non-empty. An empty CallSid would skip
        the consume-time bind and let a stolen grant replay onto any start
        event that presents the same From.
        """
        from_number = from_number.strip()
        call_sid = call_sid.strip()
        if not from_number or not call_sid:
            logger.warning("Refusing Twilio body grant with empty From or CallSid")
            return ""
        self._expire_twilio_body_grants()
        token = secrets.token_urlsafe(32)
        self._twilio_body_grants[token] = (
            from_number,
            call_sid,
            time.monotonic() + self._twilio_body_grant_ttl_s,
        )
        return token

    def _consume_twilio_body_grant(self, token: str | None) -> tuple[str, str] | None:
        """Return ``(from_number, call_sid)`` bound to a live grant, or None.

        Call-scoped, not single-use: Twilio reconnects resend the same
        ``start`` customParameters, so popping the token would leave an
        airborne vehicle with no ``body_stop``. Replay onto a different
        call is still fail-closed via CallSid binding. Unknown, expired,
        and revoked tokens fail closed. Mint TTL covers first start;
        a successful consume pins the grant until Twilio ``stop`` or hangup.
        """
        self._expire_twilio_body_grants()
        if not token:
            return None
        entry = self._twilio_body_grants.get(token)
        if entry is None:
            return None
        from_number, call_sid, expires = entry
        if not from_number or not call_sid:
            # Empty CallSid skips the start-event bind; drop the grant.
            self._twilio_body_grants.pop(token, None)
            return None
        if time.monotonic() > expires:
            self._twilio_body_grants.pop(token, None)
            return None
        # Pin after first start so a long call's later reconnect still
        # has body_stop. Unused grants still expire at mint TTL.
        if expires != float("inf"):
            self._twilio_body_grants[token] = (from_number, call_sid, float("inf"))
        return from_number, call_sid

    def _revoke_twilio_body_grants_for_call(self, call_sid: str | None) -> None:
        """Drop grants bound to a CallSid. Twilio ``stop`` is the real call end."""
        if not call_sid:
            return
        self._cancel_twilio_body_grant_idle_revoke(call_sid)
        to_drop = [
            token
            for token, (_from, sid, _exp) in self._twilio_body_grants.items()
            if sid == call_sid
        ]
        for token in to_drop:
            self._twilio_body_grants.pop(token, None)

    def _cancel_twilio_body_grant_idle_revoke(self, call_sid: str | None) -> None:
        """Cancel a pending idle-disconnect revoke for this CallSid."""
        if not call_sid:
            return
        task = self._twilio_grant_idle_tasks.pop(call_sid, None)
        if task is None or task.done():
            return
        # The idle task itself calls revoke; don't cancel the running task.
        try:
            if task is asyncio.current_task():
                return
        except RuntimeError:
            pass
        task.cancel()

    async def _cancel_all_twilio_body_grant_idle_revokes(self) -> None:
        tasks = [
            self._twilio_grant_idle_tasks.pop(sid)
            for sid in list(self._twilio_grant_idle_tasks)
        ]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _cancel_stream_auth_idle_discard(self, call_sid: str | None) -> None:
        """Cancel a pending idle-discard of the stream-auth bypass for this CallSid."""
        if not call_sid:
            return
        task = self._stream_auth_idle_tasks.pop(call_sid, None)
        if task is None or task.done():
            return
        try:
            if task is asyncio.current_task():
                return
        except RuntimeError:
            pass
        task.cancel()

    def _schedule_stream_auth_idle_discard(self, call_sid: str | None) -> None:
        """Evict CallSid from _authenticated_stream_calls after an idle disconnect.

        Twilio reconnects resend the first start's parameters (including the
        original token) within seconds; the 90-second window preserves the TTL
        bypass for those while closing the indefinite-replay window that would
        otherwise exist when the socket drops without a ``stop`` event.
        """
        if not call_sid or call_sid not in self._authenticated_stream_calls:
            return
        self._cancel_stream_auth_idle_discard(call_sid)
        delay = self._twilio_body_grant_idle_s  # same 90-second reconnect window

        async def _idle_discard() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if call_sid in self._connections:
                return  # reconnect arrived — keep the bypass in place
            logger.debug(
                "Evicting stream-auth bypass for %s after idle disconnect", call_sid
            )
            self._authenticated_stream_calls.discard(call_sid)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._stream_auth_idle_tasks[call_sid] = loop.create_task(_idle_discard())

    def _schedule_twilio_body_grant_idle_revoke(self, call_sid: str | None) -> None:
        """Revoke pinned grants if this CallSid does not reconnect.

        Twilio Media Stream reconnects drop the websocket without ``stop``.
        Revoking in ``finally`` would take ``body_stop`` away mid-flight.
        Waiting ``_twilio_body_grant_idle_s`` then revoking iff the CallSid
        is still absent from ``_connections`` bounds the leak when neither
        ``stop`` nor hangup arrives.
        """
        if not call_sid:
            return
        if not any(
            sid == call_sid for _from, sid, _exp in self._twilio_body_grants.values()
        ):
            return
        self._cancel_twilio_body_grant_idle_revoke(call_sid)
        delay = self._twilio_body_grant_idle_s

        async def _idle_revoke() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if call_sid in self._connections:
                return
            logger.info(
                "Revoking Twilio body grants for %s after idle disconnect",
                call_sid,
            )
            self._revoke_twilio_body_grants_for_call(call_sid)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._twilio_grant_idle_tasks[call_sid] = loop.create_task(_idle_revoke())

    def _body_adapter_for_websocket(
        self, websocket, *, transport: str, caller_id: str | None = None
    ):
        """Expose motion tools only on loopback or allowlisted Twilio callers."""
        if self.body_adapter is None:
            return None
        if transport == "twilio":
            if self._twilio_body_caller_allowed(caller_id):
                return self.body_adapter
            logger.warning(
                "Body tools disabled for Twilio caller %s (not on TWILIO_CALLER_ALLOWLIST)",
                caller_id or "unknown",
            )
            return None
        host = _websocket_peer_host(websocket)
        if _is_loopback_host(host):
            return self.body_adapter
        logger.warning(
            "Body tools disabled for unauthenticated %s client %s",
            transport,
            host or "unknown",
        )
        return None

    def _rag_for_websocket(
        self, websocket, *, transport: str, caller_id: str | None = None
    ) -> "VoiceRag | None":
        """Expose workspace_search only on loopback or allowlisted Twilio callers.

        Mirrors _body_adapter_for_websocket: external callers must not be able
        to read journal content via a recap query on the Twilio number.
        """
        if self._rag is None or not self._rag.enabled:
            return None
        if transport == "twilio":
            if self._twilio_body_caller_allowed(caller_id):
                return self._rag
            logger.warning(
                "workspace_search disabled for Twilio caller %s (not on TWILIO_CALLER_ALLOWLIST)",
                caller_id or "unknown",
            )
            return None
        host = _websocket_peer_host(websocket)
        if _is_loopback_host(host):
            return self._rag
        logger.warning(
            "workspace_search disabled for unauthenticated %s client %s",
            transport,
            host or "unknown",
        )
        return None

    def _recent_call_path(self, caller_id: str) -> Path:
        digest = hashlib.sha256(caller_id.encode("utf-8")).hexdigest()[:16]
        return self._recent_state_dir() / f"{digest}.json"

    def _legacy_recent_call_path(self, caller_id: str) -> Path:
        digest = hashlib.sha256(caller_id.encode("utf-8")).hexdigest()[:16]
        return self.state_dir / f"{digest}.json"

    def _recent_state_dir(self) -> Path:
        return self.state_dir / "recent"

    def _handoff_state_dir(self) -> Path:
        return self.state_dir / "handoffs"

    def _call_archive_dir(self) -> Path:
        return self.state_dir / "archive"

    def _call_group_manifest_dir(self) -> Path:
        return self.state_dir / "call-groups"

    def _handoff_bootstrap_path(self, handoff_id: str) -> Path:
        safe_handoff_id = "".join(
            ch for ch in handoff_id if ch.isalnum() or ch in {"-", "_"}
        )
        if not safe_handoff_id:
            safe_handoff_id = "handoff"
        return self._handoff_state_dir() / f"{safe_handoff_id}.json"

    def _call_record_path(self, record: RecentCallRecord) -> Path:
        identifier = (
            record.metadata.get("call_sid")
            or record.metadata.get("stream_sid")
            or hashlib.sha256(
                f"{record.caller_id}:{record.ended_at}:{record.source}".encode()
            ).hexdigest()[:16]
        )
        safe_identifier = "".join(
            ch for ch in identifier if ch.isalnum() or ch in {"-", "_"}
        )
        if not safe_identifier:
            safe_identifier = "call"
        ended_at = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(record.ended_at))
        milliseconds = int((record.ended_at % 1) * 1000)
        return (
            self._call_archive_dir()
            / f"{ended_at}-{milliseconds:03d}-{record.source}-{safe_identifier}.json"
        )

    def _record_payload(
        self, record: RecentCallRecord, *, include_pending_state: bool = False
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "caller_id": record.caller_id,
            "source": record.source,
            "ended_at": record.ended_at,
            "transcript": [turn_payload(turn) for turn in record.transcript],
            "metadata": record.metadata,
        }
        if record.started_at is not None:
            payload["started_at"] = record.started_at
        if record.subagent_timings:
            payload["subagent_timings"] = record.subagent_timings
        if record.tool_calls:
            payload["tool_calls"] = record.tool_calls
        if record.session:
            payload["session"] = record.session
        if include_pending_state and record.archive_record_paths:
            payload["archive_record_paths"] = record.archive_record_paths
        if record.call_group_id:
            payload["call_group_id"] = record.call_group_id
        if include_pending_state and record.pending_post_call_unit:
            payload["pending_post_call_unit"] = record.pending_post_call_unit
        return payload

    def _write_call_record(
        self,
        path: Path,
        record: RecentCallRecord,
        *,
        include_pending_state: bool = False,
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                self._record_payload(
                    record, include_pending_state=include_pending_state
                ),
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        return path

    def _save_recent_call(self, record: RecentCallRecord) -> Path:
        return self._write_call_record(
            self._recent_call_path(record.caller_id),
            record,
            include_pending_state=True,
        )

    def _save_call_record(self, record: RecentCallRecord) -> Path:
        return self._write_call_record(self._call_record_path(record), record)

    def _load_recent_call(self, caller_id: str) -> RecentCallRecord | None:
        for path in (
            self._recent_call_path(caller_id),
            self._legacy_recent_call_path(caller_id),
        ):
            if not path.exists():
                continue

            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                transcript = [
                    TranscriptTurn(
                        role=item["role"],
                        text=item["text"],
                        item_id=item.get("item_id"),
                        at=item.get("at") if isinstance(item.get("at"), str) else None,
                    )
                    for item in payload.get("transcript", [])
                    if item.get("role") and item.get("text")
                ]
                raw_timings = payload.get("subagent_timings") or []
                subagent_timings = [
                    dict(item) for item in raw_timings if isinstance(item, dict)
                ]
                raw_tool_calls = payload.get("tool_calls") or []
                tool_calls = [
                    dict(item) for item in raw_tool_calls if isinstance(item, dict)
                ]
                raw_archive_paths = payload.get("archive_record_paths") or []
                raw_started_at = payload.get("started_at")
                return RecentCallRecord(
                    caller_id=payload["caller_id"],
                    source=payload.get("source", "unknown"),
                    ended_at=float(payload["ended_at"]),
                    transcript=transcript,
                    metadata={
                        str(key): str(value)
                        for key, value in payload.get("metadata", {}).items()
                        if value is not None
                    },
                    subagent_timings=subagent_timings,
                    tool_calls=tool_calls,
                    session=(
                        dict(payload["session"])
                        if isinstance(payload.get("session"), dict)
                        else None
                    ),
                    archive_record_paths=[
                        str(path)
                        for path in raw_archive_paths
                        if isinstance(path, str) and path.strip()
                    ],
                    pending_post_call_unit=(
                        payload.get("pending_post_call_unit")
                        if isinstance(payload.get("pending_post_call_unit"), str)
                        and payload.get("pending_post_call_unit")
                        else None
                    ),
                    call_group_id=(
                        payload.get("call_group_id")
                        if isinstance(payload.get("call_group_id"), str)
                        and payload.get("call_group_id")
                        else None
                    ),
                    started_at=(
                        float(raw_started_at)
                        if isinstance(raw_started_at, int | float)
                        and not isinstance(raw_started_at, bool)
                        else None
                    ),
                )
            except Exception as exc:
                logger.warning(
                    "Failed to load recent call state from %s: %s", path, exc
                )

        return None

    def _dedupe_record_paths(self, record_paths: list[Path]) -> list[Path]:
        return list(dict.fromkeys(record_paths))

    def _call_end_lock_for(self, caller_id: str) -> asyncio.Lock:
        return self._call_end_locks.setdefault(caller_id, asyncio.Lock())

    def _restore_archive_record_paths(self, raw_paths: list[str]) -> list[Path]:
        restored_paths: list[Path] = []
        for raw_path in raw_paths:
            path = Path(raw_path)
            if path.exists():
                restored_paths.append(path)
        return self._dedupe_record_paths(restored_paths)

    def _call_group_hold_seconds(self) -> int:
        """Seconds a logical call stays open for resume before PM may consume it.

        A first leg must not close while a reconnect is still in the resume
        window, even if GPTME_VOICE_POST_CALL_DELAY_SECONDS is shorter.
        """
        return max(
            int(self.post_call_delay_seconds), int(self.resume_window_seconds), 0
        )

    def _call_group_manifest_path(self, call_group_id: str) -> Path:
        safe_id = "".join(
            ch for ch in call_group_id if ch.isalnum() or ch in {"-", "_"}
        )
        if not safe_id:
            safe_id = "call-group"
        return self._call_group_manifest_dir() / f"{safe_id}.json"

    def _build_call_group_id(self, caller_id: str, first_record_path: Path) -> str:
        digest = hashlib.sha256()
        digest.update(caller_id.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(first_record_path).encode("utf-8"))
        return digest.hexdigest()[:16]

    def _read_call_group_manifest(self, call_group_id: str) -> dict[str, object] | None:
        path = self._call_group_manifest_path(call_group_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _call_group_is_closed(
        manifest: dict[str, object], *, now: float | None = None
    ) -> bool:
        if manifest.get("status") == "closed":
            return True
        closes_at = manifest.get("closes_at")
        if isinstance(closes_at, int | float):
            return (time.time() if now is None else now) >= float(closes_at)
        return False

    def _write_call_group_manifest(
        self,
        *,
        caller_id: str,
        call_group_id: str,
        record_paths: list[Path],
        status: str = "open",
        remote_party: str | None = None,
        closes_at: float | None = None,
    ) -> Path:
        existing = self._read_call_group_manifest(call_group_id) or {}
        now = time.time()
        if closes_at is None:
            if status == "open":
                closes_at = now + self._call_group_hold_seconds()
            else:
                raw_closes_at = existing.get("closes_at")
                closes_at = (
                    float(raw_closes_at)
                    if isinstance(raw_closes_at, int | float)
                    else now
                )
        existing_remote = existing.get("remote_party")
        existing_paths = existing.get("archive_record_paths")
        if not isinstance(existing_paths, list):
            existing_paths = []
        merged_paths = self._dedupe_record_paths(
            [
                Path(str(item))
                for item in existing_paths
                if isinstance(item, str) and item.strip()
            ]
            + list(record_paths)
        )
        payload: dict[str, object] = {
            "schema_version": 1,
            "call_group_id": call_group_id,
            "status": status,
            "caller_id": caller_id,
            "remote_party": remote_party
            or (
                existing_remote
                if isinstance(existing_remote, str) and existing_remote
                else caller_id
            ),
            "archive_record_paths": [str(path) for path in merged_paths],
            "closes_at": (
                None if self._active_call_group_legs.get(call_group_id) else closes_at
            ),
            "updated_at": now,
        }
        if status == "closed":
            payload["closed_at"] = now
        manifest_path = self._call_group_manifest_path(call_group_id)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return manifest_path

    def _open_call_group(
        self,
        caller_id: str,
        record_paths: list[Path],
        *,
        remote_party: str | None = None,
    ) -> str | None:
        deduped = self._dedupe_record_paths(record_paths)
        if not deduped:
            return None
        call_group_id = self._pending_call_groups.get(caller_id)
        existing_closed = False
        if call_group_id:
            existing = self._read_call_group_manifest(call_group_id)
            if existing and self._call_group_is_closed(existing):
                existing_closed = True
                call_group_id = None
        if not call_group_id:
            seed = deduped[-1] if existing_closed else deduped[0]
            call_group_id = self._build_call_group_id(caller_id, seed)
        self._pending_call_groups[caller_id] = call_group_id
        self._write_call_group_manifest(
            caller_id=caller_id,
            call_group_id=call_group_id,
            record_paths=deduped,
            status="open",
            remote_party=remote_party or caller_id,
        )
        return call_group_id

    def _close_call_group(
        self,
        caller_id: str,
        record_paths: list[Path] | None = None,
    ) -> str | None:
        call_group_id = self._pending_call_groups.get(caller_id)
        if not call_group_id:
            return None
        paths = list(record_paths or self._pending_archive_records.get(caller_id, []))
        if not paths:
            existing = self._read_call_group_manifest(call_group_id) or {}
            raw_paths = existing.get("archive_record_paths") or []
            if isinstance(raw_paths, list):
                paths = [Path(str(item)) for item in raw_paths]
        self._write_call_group_manifest(
            caller_id=caller_id,
            call_group_id=call_group_id,
            record_paths=paths,
            status="closed",
            remote_party=caller_id,
        )
        self._pending_call_groups.pop(caller_id, None)
        self._pending_archive_records.pop(caller_id, None)
        return call_group_id

    def _post_call_configured(self) -> bool:
        """Whether post-call follow-up runs: an external owner, or a dispatchable command.

        The command test matches the dispatcher's own emptiness check.
        """
        if self.post_call_external:
            return True
        try:
            return bool(shlex.split(self.post_call_command or ""))
        except ValueError:
            return False

    def _build_post_call_unit_name(
        self, caller_id: str, record_paths: list[Path]
    ) -> str | None:
        deduped_record_paths = self._dedupe_record_paths(record_paths)
        if not deduped_record_paths:
            return None

        digest = hashlib.sha256()
        digest.update(caller_id.encode("utf-8"))
        for record_path in deduped_record_paths:
            digest.update(b"\0")
            digest.update(str(record_path).encode("utf-8"))
        return f"gptme-voice-post-call-{digest.hexdigest()[:12]}"

    def _cancel_post_call_schedule(self, unit_name: str | None) -> None:
        if not unit_name:
            return

        units = (f"{unit_name}.timer", f"{unit_name}.service")
        for action in ("stop", "reset-failed"):
            for unit in units:
                result = subprocess.run(
                    ["systemctl", "--user", action, unit],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    continue

                stderr = (result.stderr or "").strip().lower()
                if "not loaded" in stderr or "not found" in stderr:
                    continue

                logger.warning(
                    "Failed to %s pending post-call unit %s: exit=%s stderr=%s",
                    action,
                    unit,
                    result.returncode,
                    (result.stderr or "").strip(),
                )

    def _parse_state_timestamp(self, value: object) -> float | None:
        if not isinstance(value, str) or not value.strip():
            return None
        normalized = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()

    def _consume_handoff_bootstrap(self, handoff_id: str | None) -> str | None:
        if not handoff_id:
            return None

        path = self._handoff_bootstrap_path(handoff_id)
        if not path.exists():
            logger.warning("Handoff bootstrap %s not found at %s", handoff_id, path)
            return None

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load handoff bootstrap %s: %s", path, exc)
            return None

        if payload.get("protocol_version") != 1:
            logger.warning(
                "Ignoring handoff bootstrap %s with unsupported protocol_version=%r",
                handoff_id,
                payload.get("protocol_version"),
            )
            return None
        if payload.get("source") != "voice_handoff":
            logger.warning(
                "Ignoring handoff bootstrap %s with unexpected source=%r",
                handoff_id,
                payload.get("source"),
            )
            return None

        accepted_at = self._parse_state_timestamp(payload.get("accepted_at"))
        if accepted_at is not None:
            age_seconds = time.time() - accepted_at
            if age_seconds > self.resume_window_seconds:
                logger.info(
                    "Ignoring stale handoff bootstrap %s (%ds old)",
                    handoff_id,
                    int(age_seconds),
                )
                return None

        resume_context = str(payload.get("resume_context") or "").strip()
        if not resume_context:
            logger.warning(
                "Ignoring handoff bootstrap %s with empty resume_context", handoff_id
            )
            return None

        try:
            path.unlink()
        except OSError as exc:
            logger.warning(
                "Failed to delete consumed handoff bootstrap %s: %s", path, exc
            )

        logger.info("Consumed handoff bootstrap %s from %s", handoff_id, path)
        return resume_context

    async def _build_session_bootstrap(
        self,
        *,
        caller_id: str | None,
        from_number: str = "",
        handoff_id: str | None = None,
        standup_brief: str | None = None,
        consume_recent: bool = True,
        anonymous_is_operator: bool = True,
        workspace_context: bool = True,
        base_instructions: str | None = None,
    ) -> SessionBootstrap:
        instructions = (
            base_instructions if base_instructions is not None else self._instructions
        )
        if from_number:
            instructions = _build_caller_instructions(
                instructions, from_number, self.workspace
            )

        handoff_resume_context = self._consume_handoff_bootstrap(handoff_id)
        if handoff_resume_context:
            return SessionBootstrap(
                instructions=f"{handoff_resume_context}\n\n{instructions}",
                should_greet_first=False,
                context_sources=["handoff"],
            )
        sources: list[str] = []

        # Inject the pre-computed voice activity digest for inbound calls when no
        # explicit standup_brief was provided.  This ensures Erik's "what did you
        # do today?" question is answered from the digest rather than a live
        # subagent lookup (which timed out on 2026-07-28).  Only loaded when the
        # digest is fresh (< _VOICE_DIGEST_MAX_AGE_SECONDS).
        #
        # Operator-only: external callers (no `- Call role: operator` in their
        # people file, or unknown numbers) must not get internal work status —
        # the digest both leaks internals and steers the model into ops-speak
        # (Philip's first call was greeted with subagent status, 2026-08-27).
        # Calls with no from_number keep the digest only on the local/browser
        # transports; phone calls with a withheld number are not the operator.
        caller_is_operator = anonymous_is_operator
        if from_number:
            identity = _lookup_caller_identity(from_number, self.workspace)
            caller_is_operator = bool(identity and identity.is_operator)
        # The digest and call history describe this server's workspace; a
        # call about another workspace (a webui conversation elsewhere) gets
        # neither.
        activity_digest = (
            _load_voice_digest(self.workspace)
            if caller_is_operator and workspace_context
            else None
        )
        if activity_digest and not standup_brief:
            instructions = _prepend_activity_digest(activity_digest, instructions)
            sources.append("activity_digest")

        # Inject the compact call history index for operator inbound calls.
        # CALLBACK_WINDOW no longer gates this — the index covers all recent
        # calls so the agent can reference them on demand without a time cap.
        if caller_is_operator and workspace_context and not standup_brief:
            history_index = load_callback_history_index(self.workspace)
            if history_index:
                instructions = history_index + "\n\n" + instructions
                sources.append("call_history")

        # standup_brief takes priority over recent-call resume: an explicit outbound
        # standup should always deliver the brief, not silently resume a prior session.
        if standup_brief:
            return SessionBootstrap(
                instructions=(
                    _build_standup_instructions_guidance(
                        post_call_configured=self._post_call_configured()
                    )
                    + "\n\n"
                    + standup_brief
                    + "\n\n"
                    + instructions
                ),
                should_greet_first=True,
                initial_response_instructions=_build_standup_call_instructions(
                    standup_brief
                ),
                context_sources=[*sources, "standup_brief"],
            )

        recent_call = await self._consume_recent_call(caller_id, consume=consume_recent)
        resumed = _build_resume_instructions(
            instructions,
            recent_call,
            self.resume_window_seconds,
        )
        if resumed != instructions:
            sources.append("prior_leg")
        instructions = resumed
        # A caller who never spoke still needs a greeting on redial, but keep
        # the prior assistant speech so a partially delivered brief isn't lost.
        if recent_call and any(
            turn.role == "user" and turn.text.strip() for turn in recent_call.transcript
        ):
            return SessionBootstrap(
                instructions=instructions,
                should_greet_first=False,
                context_sources=sources,
            )

        return SessionBootstrap(
            instructions=instructions,
            should_greet_first=True,
            context_sources=sources,
            initial_response_instructions=_build_fresh_call_greeting_instructions(
                from_number,
                self.workspace,
                self._agent_name,
            ),
        )

    def _prewarm_ttl(self, key: str) -> float:
        """How long the session prepared under *key* is kept."""
        if key in self._outbound_call_sids:
            return OUTBOUND_TTL_SECONDS
        return self._prewarm_ttl_seconds

    def _remember_outbound_call(self, call_sid: str) -> None:
        """Refuse to prepare *call_sid* again while a signed request is valid."""
        self._outbound_call_sids.add(call_sid)
        # A request may be dated up to 60 s ahead of our clock.
        asyncio.get_running_loop().call_later(
            STREAM_TOKEN_TTL_SECONDS + 61, self._outbound_call_sids.discard, call_sid
        )

    def _evict_stale_prewarms(self) -> None:
        """Discard pre-warm entries that exceeded TTL without being claimed."""
        now = time.monotonic()
        stale = [
            num
            for num, (_, created_at) in self._prewarm_sessions.items()
            if now - created_at > self._prewarm_ttl(num)
        ]
        for num in stale:
            logger.info("Evicting stale pre-warm for %s", num)
            self._reap_prewarm_entry(num)

    async def _load_call_context(
        self, granted_from: str, direction: str = "inbound"
    ) -> CallContext:
        """Pending plans and missed-call brief for an authenticated operator."""
        context = CallContext()
        identity = _lookup_caller_identity(granted_from, self.workspace)
        if not (identity and identity.is_operator):
            return context
        if direction == "inbound":
            context.pending_plans = load_pending_planned_calls(
                self.workspace, granted_from
            )
        recent = self._load_recent_call(granted_from)
        context.callback_brief = await load_callback_brief(
            self.workspace,
            granted_from,
            account_sid=_get_config_env("TWILIO_ACCOUNT_SID"),
            auth_token=_get_config_env("TWILIO_AUTH_TOKEN"),
            last_call_ended_at=recent.ended_at if recent else None,
        )
        return context

    async def _build_twilio_session_config(
        self,
        context: CallContext,
        *,
        from_number: str,
        include_body_tools: bool,
        include_rag_tools: bool,
        include_web_search: bool,
        **bootstrap_args,
    ) -> SessionConfig:
        """Session config for a phone call, the same before and after pickup."""
        if context.callback_brief:
            # Callback guidance offers the brief instead of using the outbound
            # opener. These sessions get the call history index too: without
            # this, only non-callback operator calls see it.
            history = load_callback_history_index(self.workspace)
            parts = [CALLBACK_GUIDANCE, context.callback_brief]
            if history:
                parts.append(history)
            parts.append(
                _build_caller_instructions(
                    self._instructions, from_number, self.workspace
                )
            )
            bootstrap = SessionBootstrap(
                instructions="\n\n".join(parts),
                should_greet_first=True,
                initial_response_instructions=_build_callback_greeting_instructions(
                    self.workspace, self._agent_name
                ),
                context_sources=["callback_brief"]
                + (["call_history"] if history else []),
            )
        else:
            bootstrap = await self._build_session_bootstrap(
                from_number=from_number, **bootstrap_args
            )
        instructions = bootstrap.instructions
        plans = context.pending_plans
        if plans:
            guidance = planned_call_guidance(
                plans,
                defer_live_feedback=not bool(context.callback_brief),
                post_call_configured=self._post_call_configured(),
            )
            instructions = f"{guidance}\n\n{instructions}"
        config = self._build_session_config(
            instructions=instructions,
            initial_response_instructions=(
                bootstrap.initial_response_instructions
                if bootstrap.should_greet_first
                else ""
            ),
            include_body_tools=include_body_tools,
            include_rag_tools=include_rag_tools,
            include_web_search=include_web_search,
            context_sources=bootstrap.context_sources
            + (["planned_calls"] if plans else []),
        )
        if plans:
            config.extra_tools.append(fulfillment_tool_schema())
        return config

    async def _prewarm_for_inbound(
        self,
        from_number: str,
        include_web_search: bool = False,
        load_context: bool = False,
        outbound: dict[str, str] | None = None,
    ) -> None:
        """Connect to the realtime API and prepare the greeting while it rings.

        Called as a background task from handle_incoming_call, and for a call we
        place from outbound_pickup with its signed parameters in
        *outbound*; *from_number* is then the number we call. What the session
        says is held by a PreparedGreeting until a stream claims it.
        *load_context* adds the operator's plans and missed-call brief; only a
        webhook that can also mint the stream's grant may ask for it.

        Only peeks at the caller's resume record. The stream that accepts this
        session consumes it, so a pre-warm that is refused, cancelled or never
        claimed leaves the record for the cold path or the next call.
        """
        self._evict_stale_prewarms()
        client: OpenAIRealtimeClient | None = None
        prepared_at = time.time()
        try:
            context = (
                await self._load_call_context(
                    from_number, "inbound" if outbound is None else "outbound"
                )
                if load_context
                else CallContext()
            )
            session_cfg = await self._build_twilio_session_config(
                context,
                from_number=from_number,
                caller_id=from_number,
                consume_recent=False,
                **(
                    {}
                    if outbound is None
                    else {
                        "standup_brief": outbound.get("standup_brief") or None,
                        "anonymous_is_operator": False,
                    }
                ),
                include_body_tools=self._twilio_body_caller_allowed(from_number),
                include_rag_tools=self._twilio_body_caller_allowed(from_number),
                include_web_search=include_web_search,
            )
            client = self._make_client(session_cfg)
            prepared = PreparedGreeting(
                client,
                greets=bool(session_cfg.initial_response_instructions),
                context=context,
            )
            client.prepared_greeting = prepared  # type: ignore[attr-defined]
            client.resume_as_of = prepared_at  # type: ignore[attr-defined]
            await client.connect()
            prepared.start()
            key = outbound["call_sid"] if outbound else from_number
            self._prewarm_sessions[key] = (client, time.monotonic())
            # Guarantee eviction even if no further call ever arrives
            # (_evict_stale_prewarms otherwise only runs on the next inbound).
            asyncio.get_running_loop().call_later(
                self._prewarm_ttl(key) + 1, self._evict_stale_prewarms
            )
            logger.info("Pre-warm ready for %s", from_number)
        except asyncio.CancelledError:
            # Claim timed out or a redial replaced us (or the server is shutting
            # down): close the half-open provider session instead of leaking it.
            logger.info("Pre-warm cancelled for %s", from_number)
            if client is not None:
                asyncio.create_task(self._disconnect_realtime_client(client))
            raise
        except Exception as exc:
            logger.warning("Pre-warm failed for %s: %s", from_number, exc)
            # connect() failed after the client was created: close the half-open
            # provider session instead of leaking one per failed attempt.
            if client is not None:
                asyncio.create_task(self._disconnect_realtime_client(client))

    def _register_prewarm_task(
        self,
        from_number: str,
        *,
        include_web_search: bool = False,
        load_context: bool = False,
        call_sid: str = "",
        outbound: dict[str, str] | None = None,
    ) -> None:
        """Start a pre-warm task for from_number and track it for claiming.

        A caller who hung up while it rang and redialed left an earlier one
        behind, stored or still running. Drop it, so it can't be claimed in
        place of this one or overwrite it by finishing last.
        """
        key = call_sid if outbound else from_number
        earlier = self._prewarm_tasks.get(key)
        if earlier is not None:
            earlier.cancel()
        self._reap_prewarm_entry(key)
        task = asyncio.create_task(
            self._prewarm_for_inbound(from_number, include_web_search, load_context)
            if outbound is None
            else self._prewarm_for_inbound(
                from_number, include_web_search, load_context, outbound
            )
        )
        self._prewarm_tasks[key] = task
        if call_sid:
            self._prewarm_call_sids[key] = call_sid
        else:
            self._prewarm_call_sids.pop(key, None)

        def _cleanup(done: asyncio.Task, num: str = key) -> None:
            if self._prewarm_tasks.get(num) is done:
                self._prewarm_tasks.pop(num, None)
                self._forget_prewarm_call_sid(num)

        task.add_done_callback(_cleanup)
        # The limit on a finished session starts when it is stored. One that is
        # still loading or connecting by then is given up here.
        asyncio.get_running_loop().call_later(self._prewarm_ttl(key), task.cancel)

    async def _wait_until_greeting_ready(self, from_number: str) -> None:
        """Let the phone ring until the greeting is ready, for a bounded time."""

        async def _ready() -> None:
            task = self._prewarm_tasks.get(from_number)
            if task is not None:
                await asyncio.wait({task})
            entry = self._prewarm_sessions.get(from_number)
            prepared = getattr(entry[0], "prepared_greeting", None) if entry else None
            if prepared is not None:
                await prepared.ready.wait()

        started = time.monotonic()
        try:
            await asyncio.wait_for(_ready(), self._answer_wait_seconds)
        except asyncio.TimeoutError:
            logger.warning(
                "Greeting not ready after %.1fs; answering anyway",
                self._answer_wait_seconds,
            )
            return
        logger.info("Answering after %.2fs of preparation", time.monotonic() - started)

    async def _claim_prewarm(
        self,
        from_number: str,
        *,
        wait_seconds: float = 2.0,
        call_sid: str = "",
    ) -> OpenAIRealtimeClient | None:
        """Claim and remove a pre-warmed session for from_number if still fresh.

        A stream whose *call_sid* is not the call the session was prepared for
        gets nothing and leaves it for its own call: that is an earlier call of
        the same number, still connecting when a later one rang in.

        If the pre-warm is still connecting, wait up to *wait_seconds* for it —
        a near-ready pre-warm beats starting a cold session from scratch, and
        racing past it would leave an orphaned provider session (the doubled
        "Session created" observed on 2026-08-27).  On timeout the in-flight
        task is cancelled so the cold path doesn't end up with a twin.
        """
        prepared_for = self._prewarm_call_sids.get(from_number)
        if call_sid and prepared_for and call_sid != prepared_for:
            logger.info(
                "Pre-warm for %s belongs to call %s, not %s — using cold path",
                from_number,
                prepared_for,
                call_sid,
            )
            return None
        entry = self._prewarm_sessions.pop(from_number, None)
        if entry is None:
            task = self._prewarm_tasks.get(from_number)
            if task is not None and not task.done():
                logger.info(
                    "Pre-warm for %s still connecting — waiting up to %.1fs",
                    from_number,
                    wait_seconds,
                )
                try:
                    await asyncio.wait_for(asyncio.shield(task), wait_seconds)
                except asyncio.TimeoutError:
                    if self._prewarm_call_sids.get(from_number) != prepared_for:
                        return None  # a redial's; its own stream claims it
                    # The task may have completed (storing its session) between
                    # the timeout firing and now. Claim it: it is ready.
                    entry = self._prewarm_sessions.pop(from_number, None)
                    if entry is not None:
                        self._forget_prewarm_call_sid(from_number)
                        logger.info(
                            "Pre-warm for %s completed at the timeout boundary — claiming it",
                            from_number,
                        )
                        return entry[0]
                    logger.info(
                        "Pre-warm for %s not ready in time — cancelling, using cold path",
                        from_number,
                    )
                    # Safe at any point: a pre-warm never consumes resume state.
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    # Defensive: reap anything stored despite the paths above,
                    # unless a redial stored its own while the cancel unwound.
                    if self._prewarm_call_sids.get(from_number) == prepared_for:
                        self._reap_prewarm_entry(from_number)
                    return None
                except asyncio.CancelledError:
                    # Our own cancellation (server shutdown cancels this handler
                    # along with the preparation) must reach the handler, or it
                    # opens a cold provider session during teardown. Python 3.11+
                    # counts requested cancellations of the current task; before
                    # that only a preparation that is not cancelled tells them apart.
                    current = asyncio.current_task()
                    cancelling = getattr(current, "cancelling", None)
                    if cancelling is not None:
                        if cancelling():
                            raise
                    elif not task.cancelled():
                        raise
                    # A redial replaced it; what is stored now is that call's.
                    return None
                except Exception:
                    pass  # failure already logged by _prewarm_for_inbound
                if self._prewarm_call_sids.get(from_number) != prepared_for:
                    # A redial replaced the preparation while this stream waited
                    # on it: what is stored now is the later call's.
                    return None
                entry = self._prewarm_sessions.pop(from_number, None)
        if entry is None:
            return None
        client, created_at = entry
        ttl = self._prewarm_ttl(from_number)
        self._forget_prewarm_call_sid(from_number)
        age = time.monotonic() - created_at
        if age > ttl:
            logger.info(
                "Discarding stale pre-warm for %s (%.1fs old)", from_number, age
            )
            asyncio.create_task(self._disconnect_realtime_client(client))
            return None
        logger.info("Claimed pre-warm for %s (%.1fs old)", from_number, age)
        return client

    def _reap_prewarm_entry(self, from_number: str) -> None:
        """Remove and disconnect a stored pre-warm session, if one exists."""
        entry = self._prewarm_sessions.pop(from_number, None)
        if entry is not None:
            client, _ = entry
            asyncio.create_task(self._disconnect_realtime_client(client))
        self._forget_prewarm_call_sid(from_number)

    def _forget_prewarm_call_sid(self, from_number: str) -> None:
        """Drop a number's CallSid once no preparation or session needs it."""
        if from_number not in self._prewarm_tasks | self._prewarm_sessions.keys():
            self._prewarm_call_sids.pop(from_number, None)

    def _base_instructions(self, workspace: str | None) -> str:
        """Identity + runtime + the project prompt files of *workspace*."""
        return (
            f"IDENTITY: You are {_display_name(self._agent_name)}. "
            "Never claim to be another agent.\n\n"
            + _build_runtime_identity_instructions(self.provider, self.model)
            + "\n\n"
            + _load_project_instructions(
                workspace, available_agents=self._available_agents
            )
        )

    async def _build_session_instructions(
        self,
        *,
        caller_id: str | None,
        from_number: str = "",
        handoff_id: str | None = None,
        workspace_context: bool = True,
        base_instructions: str | None = None,
    ) -> str:
        return (
            await self._build_session_bootstrap(
                caller_id=caller_id,
                from_number=from_number,
                handoff_id=handoff_id,
                workspace_context=workspace_context,
                base_instructions=base_instructions,
            )
        ).instructions

    def _start_bridge_call_group(self, caller_id: str) -> str:
        from .call_group import start_bridge_call_group

        return start_bridge_call_group(self, caller_id)

    async def _start_browser_bridge_call_group(self, caller_id: str) -> str:
        group = self._start_bridge_call_group(caller_id)
        pending_unit = self._pending_post_calls.pop(caller_id, None)
        if pending_unit:
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, self._cancel_post_call_schedule, pending_unit
                )
            except BaseException:
                # No bridge exists yet, so teardown will never release this leg.
                self._release_call_group_leg(group)
                self._pending_post_calls.setdefault(caller_id, pending_unit)
                if not self._active_call_group_legs.get(group):
                    manifest = self._read_call_group_manifest(group)
                    if (
                        manifest
                        and manifest.get("status") == "open"
                        and manifest.get("closes_at") is None
                    ):
                        try:
                            self._write_call_group_manifest(
                                caller_id=caller_id,
                                call_group_id=group,
                                record_paths=[],
                            )
                        except OSError:
                            logger.exception("Failed to restore call-group expiry")
                raise
        return group

    def _release_call_group_leg(self, group: str) -> None:
        remaining = self._active_call_group_legs.get(group, 0) - 1
        if remaining > 0:
            self._active_call_group_legs[group] = remaining
        else:
            self._active_call_group_legs.pop(group, None)

    async def _consume_recent_call(
        self,
        caller_id: str | None,
        *,
        consume: bool = True,
        as_of: float | None = None,
    ) -> RecentCallRecord | None:
        """Load the most recent call record for *caller_id*.

        When *consume* is True (default) the on-disk state file is deleted,
        any pending post-call schedule is cancelled, and archive record paths
        are restored.  Pass ``consume=False`` to peek at the record without
        side effects — useful when building bootstrap instructions before a
        connect() that may fail, to avoid losing resume context.

        *as_of* is when a pre-warm peeked; a record saved after that is left
        alone. The window is still judged now, not then: once it has passed,
        the previous call's post-call job may be running, and consuming the
        record would stop it halfway.
        """
        if not caller_id:
            return None

        recent_call = self._load_recent_call(caller_id)
        if not recent_call:
            return None

        if as_of is not None and recent_call.ended_at > as_of:
            # Another call ended after the pre-warm peeked; its prompt does not
            # know that call, so the record stays for the next one.
            return None
        age_seconds = time.time() - recent_call.ended_at
        if age_seconds > self.resume_window_seconds:
            group = self._pending_call_groups.get(caller_id)
            if consume and not (group and self._active_call_group_legs.get(group)):
                # A fresh call must not inherit the previous leg's group.
                # Peeks during instruction building remain side-effect free.
                self._pending_call_groups.pop(caller_id, None)
                self._pending_archive_records.pop(caller_id, None)
                self._pending_post_calls.pop(caller_id, None)
            return None

        if not consume:
            return recent_call

        if recent_call.subagent_timings:
            copied: list[dict[str, object]] = []
            for item in recent_call.subagent_timings:
                if not isinstance(item, dict):
                    continue
                copy = dict(item)
                inner = copy.get("timings")
                if isinstance(inner, dict):
                    copy["timings"] = dict(inner)
                copied.append(copy)
            self._prior_subagent_status[caller_id] = copied

        pending_unit = (
            self._pending_post_calls.pop(caller_id, None)
            or recent_call.pending_post_call_unit
        )
        if pending_unit:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, self._cancel_post_call_schedule, pending_unit
            )
            logger.info(
                "Deferred pending post-call follow-up for resumed caller %s", caller_id
            )

        restored_archive_paths = self._restore_archive_record_paths(
            recent_call.archive_record_paths
        )
        if restored_archive_paths:
            self._pending_archive_records[caller_id] = restored_archive_paths
            restored_group = recent_call.call_group_id
            if not restored_group:
                restored_group = self._build_call_group_id(
                    caller_id, restored_archive_paths[0]
                )
            self._pending_call_groups[caller_id] = restored_group
        else:
            self._pending_archive_records.pop(caller_id, None)
            self._pending_call_groups.pop(caller_id, None)

        # Delete the resume-state file(s) so a crash-resume can't re-inject the old
        # transcript, but keep archived per-call records for post-call analysis.
        for path in {
            self._recent_call_path(caller_id),
            self._legacy_recent_call_path(caller_id),
        }:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to delete recent call state %s: %s", path, exc)

        logger.info(
            "Resuming recent %s call for %s (%ds old)",
            recent_call.source,
            caller_id,
            int(age_seconds),
        )
        return recent_call

    def _seed_bridge_from_prior_leg(
        self, bridge: GptmeToolBridge, caller_id: str | None
    ) -> None:
        if not caller_id:
            return
        prior = self._prior_subagent_status.pop(caller_id, [])
        if prior:
            bridge.seed_prior_leg_status(prior)

    async def _run_post_call_command(
        self,
        caller_id: str,
        record_paths: list[Path],
        *,
        delay_seconds: int = 0,
        unit_name: str | None = None,
    ) -> None:
        if not self.post_call_command:
            return
        if not record_paths:
            logger.warning(
                "Ignoring post-call command for %s with no records", caller_id
            )
            return

        argv = shlex.split(self.post_call_command)
        if not argv:
            logger.warning("Ignoring empty GPTME_VOICE_POST_CALL_COMMAND")
            return

        env = os.environ.copy()
        env["GPTME_VOICE_POST_CALL_JSON"] = str(record_paths[0])
        env["GPTME_VOICE_POST_CALL_JSONS"] = json.dumps(
            [str(path) for path in record_paths]
        )
        env["GPTME_VOICE_CALLER_ID"] = caller_id
        if delay_seconds > 0:
            env["GPTME_VOICE_POST_CALL_DELAY_SECONDS"] = str(delay_seconds)
        if unit_name:
            env["GPTME_VOICE_POST_CALL_UNIT_NAME"] = unit_name
        process = await asyncio.create_subprocess_exec(
            *argv,
            *(str(path) for path in record_paths),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                logger.info("Cancelling post-call command for %s", caller_id)
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            raise
        if process.returncode != 0:
            logger.error(
                "Post-call command failed for %s (exit=%s): %s",
                caller_id,
                process.returncode,
                (stderr or b"").decode("utf-8", errors="replace").strip(),
            )
            return

        if stdout:
            logger.info(
                "Post-call command output for %s: %s",
                caller_id,
                stdout.decode("utf-8", errors="replace").strip(),
            )

    async def _schedule_post_call(
        self, caller_id: str, record_paths: list[Path]
    ) -> None:
        existing_unit = self._pending_post_calls.pop(caller_id, None)
        if existing_unit:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, self._cancel_post_call_schedule, existing_unit
            )

        deduped_record_paths = self._dedupe_record_paths(
            list(self._pending_archive_records.get(caller_id, [])) + list(record_paths)
        )
        if not deduped_record_paths:
            self._pending_archive_records.pop(caller_id, None)
            self._pending_call_groups.pop(caller_id, None)
            logger.warning(
                "Ignoring post-call schedule for %s with no records", caller_id
            )
            return

        self._pending_archive_records[caller_id] = deduped_record_paths
        call_group_id = self._open_call_group(caller_id, deduped_record_paths)
        if call_group_id and self._active_call_group_legs.get(call_group_id):
            return  # Keep the archive batch; the last active leg schedules it.
        if self._call_group_hold_seconds() == 0 and call_group_id:
            self._close_call_group(caller_id, deduped_record_paths)

        if not self.post_call_command:
            self._pending_post_calls.pop(caller_id, None)
            self._pending_archive_records.pop(caller_id, None)
            return

        unit_name = self._build_post_call_unit_name(caller_id, deduped_record_paths)
        if unit_name:
            self._pending_post_calls[caller_id] = unit_name

        if self.post_call_delay_seconds > 0:
            logger.info(
                "Post-call delay of %ds for %s is delegated to the external command "
                "via GPTME_VOICE_POST_CALL_DELAY_SECONDS; the server no longer enforces it directly",
                self.post_call_delay_seconds,
                caller_id,
            )

        # Cap the dispatch command at 30s so a hung systemd-run can't stall _on_call_end
        # indefinitely. The dispatch command (e.g. post-call-dispatch.sh) is expected to exit
        # in <1s after scheduling a systemd timer, not after the full post-call delay.
        try:
            await asyncio.wait_for(
                self._run_post_call_command(
                    caller_id,
                    deduped_record_paths,
                    delay_seconds=self.post_call_delay_seconds,
                    unit_name=unit_name,
                ),
                timeout=30.0,
            )
        except asyncio.TimeoutError:
            logger.error(
                "Post-call dispatch command timed out after 30s for %s — "
                "follow-up may not have been scheduled",
                caller_id,
            )

    def _make_handoff_callback(
        self,
        caller_id_ref: list[str | None],
        transcript_ref: list[TranscriptTurn],
    ):
        """Return an async callback for tool_bridge.on_handoff that captures call context.

        ``caller_id_ref[0]`` and ``transcript_ref`` are mutable containers so the
        callback always sees the current transcript at the moment of the handoff, not
        the snapshot from when the callback was created.
        """

        async def _on_handoff(
            to_agent: str, reason: str, context_summary: str | None
        ) -> dict:
            if self._handoff_writer is None:
                return {
                    "status": "not_supported",
                    "message": (
                        "Handoff is not configured. "
                        "Set GPTME_VOICE_HANDOFF_DIR to enable cross-agent transfers."
                    ),
                }
            caller_id = caller_id_ref[0]
            if not caller_id:
                return {
                    "status": "error",
                    "message": "Cannot initiate handoff: caller identity not yet established.",
                }
            transcript_dicts = [
                {"role": t.role, "text": t.text} for t in transcript_ref
            ]
            extra: dict = {}
            if context_summary:
                extra["context_summary"] = context_summary
            try:
                published = self._handoff_writer.initiate(
                    to_agent=to_agent,
                    caller_id=caller_id,
                    reason=reason,
                    transcript=transcript_dicts,
                    extra=extra or None,
                )
                logger.info(
                    "Handoff published: id=%s to=%s path=%s",
                    published.payload["handoff_id"],
                    to_agent,
                    published.path,
                )
                return {
                    "status": "handoff_initiated",
                    "handoff_id": published.payload["handoff_id"],
                    "to_agent": to_agent,
                    "message": (
                        f"Transfer to {to_agent} initiated. "
                        "The caller will be connected shortly."
                    ),
                }
            except (ValueError, OSError) as exc:
                logger.warning("Handoff failed: %s", exc)
                return {"status": "error", "message": str(exc)}

        return _on_handoff

    def _promote_transcript_to_gptme(
        self,
        caller_id: str,
        transcript: list[TranscriptTurn],
        metadata: dict[str, str],
    ) -> None:
        """POST the call transcript to the gptme server conversation endpoint.

        Called as a fire-and-forget background task after the archive record
        is written.  Idempotent: the gptme server deduplicates by *call_sid*,
        so retries are safe.

        Requires ``GPTME_VOICE_GPTME_SERVER_URL`` and
        ``GPTME_VOICE_GPTME_SERVER_KEY`` env vars.  Silently skips when
        either is empty or missing.
        """
        if not self.gptme_server_url or not self.gptme_server_key:
            return

        if metadata.get("transcript_posted_live"):
            logger.debug("Skipping transcript promotion for %s: posted live", caller_id)
            return
        call_sid = metadata.get("call_sid")
        if not call_sid:
            logger.warning(
                "Skipping transcript promotion for %s: no call_sid in metadata",
                caller_id,
            )
            return

        turns = [
            {"role": turn.role, "text": turn.text}
            for turn in transcript
            if turn.text.strip()
        ]
        if not turns:
            logger.info(
                "Skipping transcript promotion for %s: empty transcript", caller_id
            )
            return

        url = f"{self.gptme_server_url.rstrip('/')}/api/v2/conversations/{urllib.parse.quote(caller_id, safe='')}/transcript"
        payload = json.dumps(
            {
                "turns": turns,
                "call_metadata": {"call_sid": call_sid},
            }
        ).encode("utf-8")

        try:
            loop = asyncio.get_running_loop()
            fut = loop.run_in_executor(
                None,
                _http_post_sync,
                url,
                payload,
                self.gptme_server_key,
            )
            fut.add_done_callback(lambda _: None)
        except RuntimeError:
            # No running loop (tests / sync context) — post synchronously
            _http_post_sync(url, payload, self.gptme_server_key)

    async def _on_call_end(
        self,
        caller_id: str | None,
        source: str,
        transcript: list[TranscriptTurn],
        metadata: dict[str, str],
        tool_bridge: GptmeToolBridge | None = None,
        started_at: float | None = None,
        session_config: SessionConfig | None = None,
    ) -> None:
        if not caller_id:
            return

        async with self._call_end_lock_for(caller_id):
            await self._on_call_end_locked(
                caller_id,
                source,
                transcript,
                metadata,
                tool_bridge=tool_bridge,
                started_at=started_at,
                session_config=session_config,
            )

    async def _on_call_end_locked(
        self,
        caller_id: str,
        source: str,
        transcript: list[TranscriptTurn],
        metadata: dict[str, str],
        tool_bridge: GptmeToolBridge | None = None,
        started_at: float | None = None,
        session_config: SessionConfig | None = None,
    ) -> None:
        subagent_timings: list[dict[str, object]] = []
        tool_calls: list[dict[str, object]] = []
        if tool_bridge is not None:
            try:
                subagent_timings = tool_bridge.get_timings()
            except Exception as exc:  # defensive: never block archival on telemetry
                logger.warning("Failed to collect subagent timings: %s", exc)
            try:
                tool_calls = tool_bridge.get_tool_calls()
            except Exception as exc:  # defensive: never block archival on telemetry
                logger.warning("Failed to collect tool calls: %s", exc)

        cleaned_metadata = {k: v for k, v in metadata.items() if v}
        cleaned_metadata.setdefault("remote_party", caller_id)

        pending_record_paths = list(self._pending_archive_records.get(caller_id, []))
        record = RecentCallRecord(
            caller_id=caller_id,
            source=source,
            ended_at=time.time(),
            transcript=transcript,
            metadata=cleaned_metadata,
            subagent_timings=subagent_timings,
            tool_calls=tool_calls,
            started_at=started_at,
        )
        if session_config is not None:
            try:
                record.session = record_session_brief(
                    self.state_dir, session_config, provider=self.provider
                )
            except Exception as exc:  # defensive: never block archival on telemetry
                logger.warning("Failed to record session brief: %s", exc)
        from .call_group import retain_bridge_call_group

        bridge_group = getattr(tool_bridge, "call_group_id", None)
        if bridge_group:
            self._release_call_group_leg(bridge_group)
        call_group_id, pending_record_paths = retain_bridge_call_group(
            self,
            caller_id,
            getattr(tool_bridge, "call_group_id", None),
            pending_record_paths,
        )

        if call_group_id is None:
            seed = (
                pending_record_paths[0]
                if pending_record_paths
                else self._call_record_path(record)
            )
            call_group_id = self._build_call_group_id(caller_id, seed)
            self._pending_call_groups[caller_id] = call_group_id
        record.call_group_id = call_group_id
        record_path = self._save_call_record(record)
        # Answered *outbound* calls reach this same handler with
        # source="twilio" (source is the transport, not the direction), and
        # they already own an outbound history row written when they were
        # placed. Recording them here as inbound would mislabel them and
        # duplicate that row.
        if (
            self.workspace
            and source in ("twilio", "browser", "local")
            and cleaned_metadata.get("direction") != "outbound"
        ):
            # History is an observability side-write. A read-only workspace,
            # missing permission, full disk, or fsync failure must not abort
            # call-end finalization (recent-call persistence, post-call
            # scheduling, archive finalization, transcript promotion below).
            try:
                from .missed_call_context import record_inbound_call

                record_inbound_call(
                    self.workspace,
                    caller=caller_id,
                    sid=cleaned_metadata.get("call_sid"),
                    session_file=str(record_path),
                )
            except Exception as exc:  # noqa: BLE001 - never block teardown
                logger.warning(
                    "Failed to record inbound call history for %s: %s", caller_id, exc
                )
        pending_record_paths.append(record_path)
        deduped_record_paths = self._dedupe_record_paths(pending_record_paths)
        record.archive_record_paths = [str(path) for path in deduped_record_paths]
        record.pending_post_call_unit = self._build_post_call_unit_name(
            caller_id, deduped_record_paths
        )
        self._save_recent_call(record)
        await self._schedule_post_call(caller_id, deduped_record_paths)

        # Promote transcript to gptme server for persistence in conversation log.
        # Fire-and-forget — never blocks the call-end teardown.
        self._promote_transcript_to_gptme(caller_id, transcript, metadata)

    def _get_local_caller_id(self, websocket) -> str:
        caller_id = websocket.query_params.get("caller_id")
        if caller_id:
            return str(caller_id)
        return "local"

    def _get_local_handoff_id(self, websocket) -> str | None:
        handoff_id = websocket.query_params.get("handoff_id")
        if handoff_id:
            return str(handoff_id)
        return None

    async def health_check(self, request: Request) -> PlainTextResponse:
        """Health check endpoint."""
        return PlainTextResponse("OK")

    async def handle_live_delivery(self, request: Request) -> JSONResponse:
        """Speak a scheduled request on its recipient's live call, if there is one.

        The server is publicly reachable, so the body must be signed with a key
        derived from the Twilio auth token. Without that token nothing is accepted.
        """
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return JSONResponse({"error": "request too large"}, status_code=413)
        auth_token = _get_config_env("TWILIO_AUTH_TOKEN")
        if not auth_token or not verify_body(
            body, request.headers.get(SIGNATURE_HEADER), auth_token
        ):
            return JSONResponse({"error": "invalid signature"}, status_code=403)
        try:
            live_request = LiveRequest.parse(json.loads(body))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"status": await self._live_calls.deliver(live_request)})

    async def serve_browser_client(self, request: Request) -> FileResponse:
        """Serve the browser WebSocket client HTML."""
        static_dir = Path(__file__).parent.parent / "static"
        return FileResponse(static_dir / "index.html", media_type="text/html")

    async def handle_incoming_call(self, request: Request) -> PlainTextResponse:
        """
        Handle incoming Twilio call — return TwiML to connect to Media Stream.

        Configure your Twilio phone number's Voice webhook to POST to this endpoint.
        Twilio will then open a Media Stream WebSocket to /twilio.
        """
        form_params = dict(await request.form())
        from_number = str(form_params.get("From", "") or "").strip()
        incoming_call_sid = str(
            form_params.get("CallSid", "") or form_params.get("call_sid", "") or ""
        ).strip()

        # Validate Twilio webhook signature when auth token is configured.
        # Skip in dev environments where TWILIO_AUTH_TOKEN is absent.
        # Body-tool grants are fail-closed: they are only minted when this
        # request was signature-validated. An unsigned /incoming must never
        # mint a grant from a spoofable From field.
        signature_validated = False
        auth_token = _get_config_env("TWILIO_AUTH_TOKEN")
        if auth_token:
            from twilio.request_validator import RequestValidator

            signature = request.headers.get("X-Twilio-Signature", "")
            host = request.headers.get("host", f"{self.host}:{self.port}")
            validation_url = f"https://{host}/incoming"
            if not RequestValidator(auth_token).validate(
                validation_url, form_params, signature
            ):
                logger.warning("Rejected request with invalid Twilio signature")
                return PlainTextResponse("Forbidden", status_code=403)
            signature_validated = True

        # Allowlist: only accept calls from known numbers.
        # Set TWILIO_CALLER_ALLOWLIST to a comma-separated list of E.164 numbers.
        allowlist_raw = _get_config_env("TWILIO_CALLER_ALLOWLIST")
        if allowlist_raw:
            allowlist = {n.strip() for n in allowlist_raw.split(",") if n.strip()}
            if not auth_token:
                logger.warning(
                    "TWILIO_CALLER_ALLOWLIST is set but TWILIO_AUTH_TOKEN is absent — "
                    "the From field is unauthenticated and can be spoofed; "
                    "set TWILIO_AUTH_TOKEN to enforce the allowlist securely."
                )
            if from_number not in allowlist:
                logger.warning(
                    "Rejected call from unlisted number: %s (%d number(s) in allowlist)",
                    from_number,
                    len(allowlist),
                )
                return PlainTextResponse("Forbidden", status_code=403)

        # Prefer the configured public URL; fall back to Host header.
        public_base_url = _get_config_env(
            "GPTME_VOICE_PUBLIC_BASE_URL"
        ) or _get_config_env("TWILIO_PUBLIC_BASE_URL")
        if public_base_url:
            ws_url = build_stream_url(public_base_url)
        else:
            host = request.headers.get("host", f"{self.host}:{self.port}")
            ws_url = build_stream_url(host)

        # Prepare the session and its greeting while the phone still rings. The
        # call is answered when the TwiML below is returned.
        # Do not prepare a prewarm that advertises privileged tools if the
        # stream cannot receive a grant: it would be refused at the start event.
        # A prewarm with nothing privileged to advertise is safe to claim.
        grant_backed = signature_validated and bool(incoming_call_sid)
        prewarm_web_search = grant_backed and self._web_search_for_caller(from_number)
        can_claim_prewarm = (
            not self._twilio_body_caller_allowed(from_number)
            or not self._prewarm_advertises_privileged_tools(
                include_web_search=prewarm_web_search
            )
            or grant_backed
        )
        if from_number and can_claim_prewarm:
            self._register_prewarm_task(
                from_number,
                include_web_search=prewarm_web_search,
                # The stream only gets this context back with the grant below.
                load_context=(
                    grant_backed and self._twilio_body_caller_allowed(from_number)
                ),
                call_sid=incoming_call_sid,
            )
            await self._wait_until_greeting_ready(from_number)

        # Forward caller number to WebSocket handler via TwiML custom parameters.
        custom_params: dict[str, str] = {}
        if from_number:
            custom_params["from_number"] = from_number
            custom_params["remote_party"] = from_number
            # Body tools on /twilio must not trust client-supplied from_number.
            # Mint a call-scoped grant here only after signature validation, and
            # bind it to CallSid (kept off TwiML so a stolen grant cannot be
            # replayed onto a different start event).
            if (
                signature_validated
                and incoming_call_sid
                and self._twilio_body_caller_allowed(from_number)
            ):
                grant_token = self._mint_twilio_body_grant(
                    from_number, incoming_call_sid
                )
                if grant_token:
                    custom_params["body_grant"] = grant_token
        if auth_token:
            # Authenticate every parameter the /twilio stream will trust.
            custom_params = sign_stream_params(custom_params, auth_token)
        twiml = build_connect_stream_twiml(ws_url, custom_params or None)
        return PlainTextResponse(twiml, media_type="text/xml")

    async def handle_twilio_websocket(self, websocket):
        """
        Handle WebSocket connection from Twilio Media Stream.

        Twilio sends:
        - "connected" event on connect
        - "start" event with call metadata
        - "media" events with μ-law audio chunks
        - "stop" event on call end
        """
        await websocket.accept()

        call_sid: str | None = None
        stream_sid: str | None = None
        caller_id: str | None = None
        realtime_client: OpenAIRealtimeClient | None = None
        tool_bridge: GptmeToolBridge | None = None
        audio_converter = AudioConverter()
        transcript: list[TranscriptTurn] = []
        metadata: dict[str, str] = {}
        handoff_id: str | None = None
        g711_passthrough = self.openai_g711_passthrough
        stop_received = False
        playback: TwilioPlayback | None = None
        started_at: float | None = None
        live_call: LiveCall | None = None

        try:
            async for message in websocket.iter_text():
                data = json.loads(message)
                event = data.get("event")

                if event == "connected":
                    # Twilio connected, waiting for start
                    pass

                elif event == "start":
                    # Call started
                    start = data.get("start", {})
                    stream_sid = _get_twilio_field(start, "streamSid", "stream_sid")
                    call_sid = _get_twilio_field(start, "callSid", "call_sid")
                    if not stream_sid:
                        logger.warning("Twilio start event missing streamSid: %s", data)
                        continue
                    if not call_sid:
                        call_sid = stream_sid
                    if started_at is None:
                        started_at = time.time()

                    # Inject caller context into instructions (phone + name lookup)
                    custom_params = start.get("customParameters") or {}
                    # /twilio is public: only trust parameters from TwiML we
                    # issued. Fail closed whenever Twilio auth is configured.
                    stream_auth_token = _get_config_env("TWILIO_AUTH_TOKEN")
                    if stream_auth_token and not (
                        isinstance(custom_params, dict)
                        and verify_stream_params(
                            custom_params,
                            stream_auth_token,
                            # Reconnects resend the first start's parameters,
                            # so a long call may outlive the token TTL.
                            ttl_seconds=(
                                None
                                if call_sid in self._authenticated_stream_calls
                                else STREAM_TOKEN_TTL_SECONDS
                            ),
                        )
                    ):
                        logger.warning(
                            "Rejected Twilio media stream %s: missing or invalid stream token",
                            call_sid,
                        )
                        call_sid = None
                        await websocket.close(code=1008)
                        return
                    from_number = custom_params.get("from_number", "")
                    remote_party = custom_params.get("remote_party") or from_number
                    handoff_id = custom_params.get("handoff_id") or None
                    standup_brief = custom_params.get("standup_brief") or None
                    caller_id = remote_party or call_sid or stream_sid
                    # Twilio marks outbound legs via the TwiML custom parameters
                    # set by outbound_identity_params; every other Twilio stream
                    # is an inbound call. Unsigned, this is a label only; once
                    # verify_stream_params has accepted the HMAC over these
                    # parameters it also authorizes the outbound caller below.
                    call_direction = custom_params.get("direction") or "inbound"
                    metadata = {
                        "from_number": from_number,
                        "remote_party": remote_party,
                        "call_sid": call_sid,
                        "stream_sid": stream_sid,
                        "provider": self.provider,
                        "direction": call_direction,
                    }
                    if handoff_id:
                        metadata["handoff_id"] = handoff_id

                    playback = TwilioPlayback(websocket, stream_sid)
                    answered = time.monotonic()

                    # Callbacks — closures capture stream_sid and transcript from this scope.
                    # Use a factory to bind stream_sid by value so the async coroutine
                    # is detected and awaited by _call_callback.
                    def _make_on_audio(_stream_sid: str):
                        async def _on_audio(audio: bytes) -> None:
                            payload = (
                                audio
                                if g711_passthrough
                                else audio_converter.openai_to_twilio(audio)
                            )
                            assert playback is not None
                            async with playback.send_lock:
                                playback.audio_sent(
                                    len(payload), quiet=is_quiet(payload)
                                )
                                await self._send_to_twilio(
                                    websocket, _stream_sid, payload
                                )
                            if "answer_to_first_audio_ms" not in metadata:
                                elapsed_ms = round((time.monotonic() - answered) * 1000)
                                metadata["answer_to_first_audio_ms"] = str(elapsed_ms)
                                logger.info(
                                    "First audio %d ms after answer", elapsed_ms
                                )

                        return _on_audio

                    def _make_on_speech_started(_stream_sid: str):
                        async def _on_speech_started() -> None:
                            logger.debug(
                                "Caller speech detected; clearing Twilio playback buffer for %s",
                                _stream_sid,
                            )
                            assert playback is not None
                            playback.cancel_hangup()
                            await self._send_twilio_clear(websocket, _stream_sid)

                        return _on_speech_started

                    pending_plans: list[dict] = []
                    fulfill_attempts: dict[str, int] = {}

                    def _owed_skip_question() -> str | None:
                        return unasked_skip_question(
                            self.workspace or "",
                            pending_plans,
                            transcript,
                            attempted=fulfill_attempts,
                        )

                    def _fulfill(arguments: dict) -> dict:
                        plan_id = arguments.get("plan_id", "")
                        fulfill_attempts[plan_id] = len(transcript)
                        return fulfill_planned_call(
                            self.workspace or "",
                            offered_plans=pending_plans,
                            caller=granted_from or "",
                            call_sid=call_sid,
                            transcript=transcript,
                            plan_id=plan_id,
                            caller_confirmation=arguments.get(
                                "caller_confirmation", ""
                            ),
                            summary=arguments.get("summary", ""),
                        )

                    on_audio = _make_on_audio(stream_sid)
                    on_speech_started = _make_on_speech_started(stream_sid)
                    on_ai_transcript, on_user_transcript, _twilio_hangup = (
                        self._make_transcript_callbacks(
                            transcript=transcript,
                            websocket=websocket,
                            source="twilio",
                            call_sid=call_sid,
                            playback=playback,
                            pending_hangup_question=_owed_skip_question,
                        )
                    )

                    # Body-tool authorization is the signed-webhook grant, not
                    # customParameters.from_number (attacker-controlled on /twilio).
                    grant = self._consume_twilio_body_grant(
                        custom_params.get("body_grant") or None
                    )
                    granted_from: str | None = None
                    if grant is not None:
                        grant_from, grant_sid = grant
                        if grant_from != from_number:
                            logger.warning(
                                "Twilio body grant From mismatch: grant=%s start=%s",
                                grant_from,
                                from_number,
                            )
                        elif not grant_sid or grant_sid != call_sid:
                            logger.warning(
                                "Twilio body grant CallSid mismatch: grant=%s start=%s",
                                grant_sid,
                                call_sid,
                            )
                        else:
                            granted_from = grant_from
                    if (
                        granted_from is None
                        and stream_auth_token
                        and call_direction == "outbound"
                        and remote_party
                    ):
                        # Outbound legs are placed by us: there is no signed
                        # /incoming webhook to mint a body grant, and the
                        # CallSid does not exist until after the TwiML (with
                        # its parameters) has been handed to Twilio. The HMAC
                        # over these parameters (verified above, with the
                        # TTL) is the authority instead; the allowlist check
                        # still applies to the dialed party. Without a Twilio
                        # auth token nothing is verified and nothing is granted.
                        granted_from = remote_party
                    if granted_from:
                        stream = playback
                        live_call = LiveCall(
                            call_sid=call_sid,
                            party=granted_from,
                            transcript=transcript,
                            is_ending=lambda: (
                                stream.hangup_task is not None
                                and not stream.hangup_task.done()
                            ),
                            attempted=fulfill_attempts,
                            cuts=stream.cuts,
                            is_playing=stream.is_delivery_pending,
                        )
                        self._live_calls.open(live_call)
                    body_adapter = self._body_adapter_for_websocket(
                        websocket,
                        transport="twilio",
                        caller_id=granted_from,
                    )
                    rag_for_ws = self._rag_for_websocket(
                        websocket,
                        transport="twilio",
                        caller_id=granted_from,
                    )

                    # Try to claim a pre-warmed session (no handoff/standup for inbound fresh calls)
                    # A call we placed was prepared under its CallSid, with its brief.
                    outbound_call = call_direction == "outbound"
                    prewarm_key = call_sid if outbound_call else from_number
                    prewarm_eligible = (
                        from_number
                        and not handoff_id
                        and (outbound_call or not standup_brief)
                    )
                    # A spoofed start event must not steal a tool-capable
                    # prewarm: the prewarmed session's tool schema was built from
                    # from_number at the signed /incoming webhook, so if this
                    # start event's grant doesn't check out, claiming it would
                    # hand the caller a session that already advertised
                    # body_* / workspace_search / web_search tools with no authorized
                    # adapter, rag instance, or search permission (the bridge is wired
                    # using granted_from, which is None here).
                    if (
                        prewarm_eligible
                        and self._twilio_body_caller_allowed(from_number)
                        and granted_from is None
                        and self._prewarm_advertises_privileged_tools(
                            include_web_search=_stored_prewarm_web_search(
                                self._prewarm_sessions.get(prewarm_key)
                            )
                        )
                    ):
                        prewarm_eligible = False
                    if outbound_call:
                        # Too late to prepare this call now: nothing would
                        # claim the session.
                        self._remember_outbound_call(call_sid)
                    prewarm_client = (
                        await self._claim_prewarm(
                            prewarm_key,
                            # call_sid is the streamSid when Twilio sent none.
                            call_sid=(
                                call_sid if call_sid and call_sid != stream_sid else ""
                            ),
                        )
                        if prewarm_eligible
                        else None
                    )
                    # Whether a prewarm advertises web_search is read from the
                    # claimed session itself, never from a per-number flag a
                    # later /incoming can overwrite. A session that offers a
                    # tool this stream may not use is dropped, not handed over.
                    if (
                        prewarm_client is not None
                        and _advertises_web_search(
                            getattr(prewarm_client, "session_config", None)
                        )
                        and not self._web_search_for_caller(granted_from)
                    ):
                        logger.warning(
                            "Pre-warm for %s advertises web_search but this "
                            "stream may not use it; starting cold",
                            from_number,
                        )
                        asyncio.create_task(
                            self._disconnect_realtime_client(prewarm_client)
                        )
                        prewarm_client = None

                    # A session whose preparation failed would answer the call
                    # with a failed provider session. Start a fresh one.
                    prepared = getattr(prewarm_client, "prepared_greeting", None)
                    if prewarm_client is not None and (
                        prepared is not None and not prepared.usable
                    ):
                        logger.warning(
                            "Pre-warm for %s failed while preparing; starting cold",
                            from_number,
                        )
                        asyncio.create_task(
                            self._disconnect_realtime_client(prewarm_client)
                        )
                        prewarm_client = prepared = None

                    # The operator's plans and missed-call brief belong to the
                    # signed, CallSid-bound grant, not to a phone number.
                    prepared = getattr(prewarm_client, "prepared_greeting", None)
                    if (
                        prewarm_client is not None
                        and prepared is not None
                        and prepared.context.private
                        and granted_from != from_number
                    ):
                        logger.warning(
                            "Pre-warm for %s holds private call context but this "
                            "stream has no grant for it; starting cold",
                            from_number,
                        )
                        asyncio.create_task(
                            self._disconnect_realtime_client(prewarm_client)
                        )
                        prewarm_client = prepared = None

                    if prepared is not None:
                        context = prepared.context
                    elif granted_from and not handoff_id and not standup_brief:
                        context = await self._load_call_context(
                            granted_from, call_direction
                        )
                    else:
                        context = CallContext()
                    pending_plans = context.pending_plans
                    if pending_plans:
                        metadata["offered_plan_ids"] = json.dumps(
                            [p["plan_id"] for p in pending_plans]
                        )
                    callbacks = {
                        "on_audio": on_audio,
                        "on_ai_transcript": on_ai_transcript,
                        "on_response_start": playback.response_started,
                        "on_response_end": playback.response_finished,
                    }

                    if prewarm_client is not None:
                        # Assign first: if consuming fails, teardown must still
                        # close this session, which nothing else tracks now.
                        realtime_client = prewarm_client
                        # The pre-warm only peeked at the resume record its
                        # prompt was built from. It is in use now: consume it.
                        # A callback prompt is not built from that record.
                        # Neither is one with a standup brief.
                        if not context.callback_brief and not standup_brief:
                            await self._consume_recent_call(
                                from_number,
                                as_of=getattr(prewarm_client, "resume_as_of", None),
                            )
                        realtime_client.on_user_transcript = on_user_transcript
                        realtime_client.on_speech_started = on_speech_started
                        if prepared is None:
                            for name, callback in callbacks.items():
                                setattr(realtime_client, name, callback)
                        session_cfg = getattr(prewarm_client, "session_config", None)
                    else:
                        # Cold path: build session from scratch.
                        session_cfg = await self._build_twilio_session_config(
                            context,
                            from_number=from_number,
                            caller_id=caller_id,
                            handoff_id=handoff_id,
                            standup_brief=standup_brief,
                            anonymous_is_operator=False,
                            include_body_tools=body_adapter is not None,
                            include_rag_tools=rag_for_ws is not None,
                            include_web_search=self._web_search_for_caller(
                                granted_from
                            ),
                        )
                        realtime_client = self._make_client(
                            session_cfg,
                            on_user_transcript=on_user_transcript,
                            on_speech_started=on_speech_started,
                            **callbacks,
                        )

                    if live_call is not None:
                        live_call.resumed = "prior_leg" in (
                            getattr(session_cfg, "context_sources", None) or []
                        )

                    # Wire tool bridge BEFORE connect/activate so on_function_call
                    # is set when the initial greeting response fires.
                    def _make_twilio_cue_callback(
                        stream: TwilioPlayback,
                    ) -> Callable[[str], Awaitable[None]]:
                        async def _cb(cue: str) -> None:
                            async with stream.send_lock:
                                if stream.stopped:
                                    return
                                payload = sounds.MULAW_CUES[cue]
                                stream.audio_sent(len(payload), reply=False)
                                await self._send_to_twilio(
                                    stream.websocket, stream.stream_sid, payload
                                )

                        return _cb

                    tool_bridge = GptmeToolBridge(
                        call_group_id=self._start_bridge_call_group(caller_id),
                        workspace=self.workspace,
                        on_result=realtime_client.inject_message,
                        on_cue=_make_twilio_cue_callback(playback),
                        on_hangup=_twilio_hangup,
                        caller_speech_generation=lambda: realtime_client.caller_speech_generation,
                        on_handoff=self._make_handoff_callback([caller_id], transcript),
                        transcript_provider=lambda: transcript,
                        on_fulfill_planned_call=_fulfill if pending_plans else None,
                        pending_hangup_question=(
                            _owed_skip_question if pending_plans else None
                        ),
                        body_adapter=body_adapter,
                        rag=rag_for_ws,
                        web_search_allowed=self._twilio_body_caller_allowed(
                            granted_from
                        ),
                    )
                    self._seed_bridge_from_prior_leg(tool_bridge, caller_id)
                    realtime_client.on_function_call = tool_bridge.handle_function_call
                    # A rejected session.update must end the call instead of leaving
                    # the caller with an unconfigured (or silent) provider session.
                    realtime_client.on_session_failed = _hangup_on_session_failure(
                        _twilio_hangup
                    )

                    if prewarm_client is not None:
                        if prepared is not None:
                            await prepared.release(callbacks)
                        await realtime_client.activate_session()
                    else:
                        await realtime_client.connect()

                    self._connections[call_sid] = (websocket, realtime_client)
                    if live_call is not None:
                        live_call.inject = functools.partial(
                            realtime_client.inject_message,
                            label="Scheduled request",
                            wait_until_idle=True,
                        )
                    # A reconnect arrived inside the idle window — keep grants and auth.
                    self._cancel_twilio_body_grant_idle_revoke(call_sid)
                    self._cancel_stream_auth_idle_discard(call_sid)
                    # Only mark authenticated after the session is actually established.
                    # Adding before connect() would let a failed-setup CallSid bypass
                    # the TTL check for 90 s via _schedule_stream_auth_idle_discard.
                    if stream_auth_token:
                        self._authenticated_stream_calls.add(call_sid)

                elif event == "media":
                    # Audio chunk from Twilio
                    if realtime_client:
                        # Extract μ-law audio
                        media = data.get("media", {})
                        mulaw_b64 = media.get("payload", "")
                        if mulaw_b64:
                            mulaw_data = base64.b64decode(mulaw_b64)
                            if playback is not None:
                                playback.media_received()
                            if g711_passthrough:
                                # OpenAI session is configured for g711_ulaw —
                                # forward Twilio's μ-law payload as-is.
                                await realtime_client.send_audio(mulaw_data)
                            else:
                                # Convert to PCM 24kHz and send to realtime API
                                pcm_data = audio_converter.twilio_to_openai(mulaw_data)
                                await realtime_client.send_audio(pcm_data)

                elif event == "mark":
                    if playback is not None:
                        playback.acknowledge(data.get("mark", {}).get("name", ""))

                elif event == "stop":
                    # Real call end — revoke so a reconnect after hangup cannot
                    # re-attach motion tools with the stolen start parameters.
                    # Do not revoke in ``finally``: websocket drop is a reconnect.
                    # Idle-revoke in ``finally`` covers the drop-without-stop path.
                    stop_received = True
                    self._revoke_twilio_body_grants_for_call(call_sid)
                    if call_sid:
                        self._authenticated_stream_calls.discard(call_sid)
                        self._cancel_stream_auth_idle_discard(call_sid)
                    break

        except WebSocketDisconnect:
            pass  # Normal path when _schedule_hangup closes the WebSocket
        except RuntimeError as exc:
            # Starlette raises RuntimeError from receive() when the socket is
            # already closed (e.g. after _schedule_hangup closes server-side).
            # Treat that as a normal disconnect instead of logging a traceback.
            if "not connected" not in str(exc).lower():
                raise
            logger.debug("Twilio websocket already closed before iter_text: %s", exc)
        except Exception as e:
            logger.exception("Error handling Twilio connection: %s", e)
        finally:
            # First: a request must not be injected into a session being torn down.
            if live_call is not None:
                live_call.inject = None
                # Replies generated from here on never reach the caller.
                live_call.ended_at = utc_now_iso()
            if playback is not None:
                playback.stopped = True
                if not stop_received:
                    # Websocket drop, not a real call end: the hangup task may
                    # be mid-drain, and its cancellation must still complete
                    # the call at the platform level.
                    playback.disconnected = True
                playback.cancel_hangup()
                if playback.hangup_task is not None:
                    # Stop/disconnect also cancels an in-flight REST wait.
                    playback.hangup_task.cancel()
                    await asyncio.gather(playback.hangup_task, return_exceptions=True)
            if realtime_client:
                await self._disconnect_realtime_client(realtime_client)
            if call_sid and call_sid in self._connections:
                del self._connections[call_sid]
            # Websocket drop ≠ call end. If this CallSid does not reconnect
            # inside the idle window, drop the pinned grant so an abrupt
            # hangup that skipped ``stop`` cannot leave a live bearer token.
            self._schedule_twilio_body_grant_idle_revoke(call_sid)
            # Same logic for the stream-auth TTL bypass: if no reconnect within
            # the idle window, evict so a captured token cannot be replayed
            # indefinitely.  On a clean ``stop`` the discard already ran above.
            if not stop_received:
                self._schedule_stream_auth_idle_discard(call_sid)
            # After the disconnect drained the last transcript turns.
            # A drop without ``stop`` that we did not cause may still reconnect.
            may_reconnect = not stop_received and not (
                playback is not None and playback.terminating
            )
            outcomes = self._live_calls.close(
                live_call,
                reconnect_seconds=self._twilio_body_grant_idle_s
                if may_reconnect
                else 0.0,
            )
            metadata.update(outcomes_metadata(outcomes))
            await self._on_call_end(
                caller_id,
                "twilio",
                transcript,
                metadata,
                tool_bridge=tool_bridge,
                started_at=started_at,
                session_config=getattr(realtime_client, "session_config", None),
            )

    async def _send_to_twilio(self, websocket, stream_sid: str, audio_data: bytes):
        """Send audio to Twilio Media Stream."""

        audio_b64 = base64.b64encode(audio_data).decode("utf-8")
        message = {
            "event": "media",
            "streamSid": stream_sid,
            "media": {"payload": audio_b64},
        }
        await websocket.send_text(json.dumps(message))

    async def _send_twilio_clear(self, websocket, stream_sid: str) -> None:
        """Flush any queued assistant audio from Twilio's playback buffer."""

        await websocket.send_text(
            json.dumps({"event": "clear", "streamSid": stream_sid})
        )

    def _build_session_config(
        self,
        instructions: str,
        initial_response_instructions: str = "",
        *,
        include_body_tools: bool = True,
        include_vision_tools: bool = False,
        include_rag_tools: bool = True,
        include_web_search: bool = False,
        context_sources: list[str] | None = None,
    ) -> SessionConfig:
        """Build a SessionConfig with optional runtime overrides."""
        kwargs: dict = dict(
            instructions=instructions,
            initial_response_instructions=initial_response_instructions,
            available_agents=self._available_agents,
            context_sources=list(context_sources or []),
        )
        if self.model:
            kwargs["model"] = self.model
        if self.reasoning_effort is not None:
            kwargs["reasoning_effort"] = self.reasoning_effort
        if self.voice:
            kwargs["voice"] = self.voice
        if self.output_speed is not None:
            kwargs["output_speed"] = self.output_speed
        if self.openai_g711_passthrough:
            kwargs["g711_passthrough"] = True
        extra_tools: list[dict] = []
        if include_body_tools and self.body_adapter is not None:
            extra_tools.extend(body_tool_schemas(self.body_adapter))
        if include_vision_tools:
            extra_tools.append(vision_tool_schema())
        if include_rag_tools and self._rag.enabled:
            extra_tools.append(rag_tool_schema())
            extra_tools.append(read_tool_schema())
            kwargs["instructions"] = rag_instruction_preamble() + kwargs["instructions"]
            kwargs["context_sources"].append("rag")
        if include_web_search and web_search_enabled():
            # Same trust boundary as workspace_search: the query leaves the
            # machine and spends the operator's search quota.
            extra_tools.append(web_search_tool_schema())
            kwargs["instructions"] = (
                web_search_instruction_preamble() + kwargs["instructions"]
            )
        if extra_tools:
            kwargs["extra_tools"] = extra_tools
        return SessionConfig(**kwargs)

    def _make_client(
        self,
        session_config: SessionConfig,
        hold_initial_response: bool = False,
        **kwargs,
    ) -> OpenAIRealtimeClient:
        """Instantiate the realtime client for the configured provider."""
        latency_trace = kwargs.pop("latency_trace", None)
        if latency_trace is None:
            latency_trace = latency_trace_from_env(_get_config_env)
        if self.provider == _PROVIDER_GROK:
            return XAIRealtimeClient(
                api_key=self._api_key,
                session_config=session_config,
                hold_initial_response=hold_initial_response,
                latency_trace=latency_trace,
                **kwargs,
            )
        if self.provider == _PROVIDER_GPT_LIVE:
            return GPTLiveClient(
                api_key=self._api_key,
                session_config=session_config,
                delegate_model=_get_config_env("GPTME_VOICE_LIVE_DELEGATE_MODEL"),
                hold_initial_response=hold_initial_response,
                latency_trace=latency_trace,
                **kwargs,
            )
        return OpenAIRealtimeClient(
            api_key=self._api_key,
            session_config=session_config,
            hold_initial_response=hold_initial_response,
            latency_trace=latency_trace,
            **kwargs,
        )

    def _make_transcript_callbacks(
        self,
        *,
        transcript: list[TranscriptTurn],
        websocket,
        source: str,
        call_sid: str | None,
        playback: TwilioPlayback | None = None,
        pending_hangup_question: Callable[[], str | None] | None = None,
    ):
        hangup_task: asyncio.Task[None] | None = None
        # The hangup tool asks an owed question; do not tear down under it.
        defer_fallback = DeferOnce(pending_hangup_question)
        deferred_fallback: asyncio.Task[None] | None = None

        async def _hang_up_unless_asked(reason: str) -> None:
            turns = sum(turn.role == "user" for turn in transcript)
            await asyncio.sleep(_OWED_QUESTION_GRACE_SECONDS)
            # No longer owed means the tool asked it; a new turn means the caller
            # is talking. Otherwise nobody acted, so end the call as announced.
            if turns != sum(turn.role == "user" for turn in transcript):
                return
            try:
                asked = not (pending_hangup_question and pending_hangup_question())
            except Exception:
                # Unknown is not "asked": leaving the line open is the worse error.
                logger.exception("Owed-question recheck failed; ending the call")
                asked = False
            if not asked:
                _request_hangup("transcript-fallback", reason)

        def _request_hangup(trigger: str, reason: str | None) -> None:
            nonlocal hangup_task
            # The provider still emits the transcript and tool-call events of
            # a response the caller spoke over; neither may re-arm hangup.
            if playback is not None and (
                playback.interrupted or playback.terminating or playback.stopped
            ):
                return
            if hangup_task is not None and not hangup_task.done():
                logger.info(
                    "Ignoring duplicate hangup request: source=%s trigger=%s call_sid=%s",
                    source,
                    trigger,
                    call_sid,
                )
                return
            hangup_task = asyncio.create_task(
                self._schedule_hangup(
                    websocket,
                    source=f"{source}:{trigger}",
                    reason=reason,
                    call_sid=call_sid,
                    playback=playback,
                )
            )
            if playback is not None:
                playback.hangup_task = hangup_task

        async def _on_hangup(reason: str | None) -> None:
            _request_hangup("tool", reason)

        async def _on_ai_transcript(text: str) -> None:
            _append_transcript_turn(
                transcript, "assistant", text, allow_continuation=False
            )
            if _should_trigger_hangup_transcript_fallback(transcript, text):
                logger.warning(
                    "Assistant committed to hanging up without tool; scheduling transcript fallback: %s",
                    text,
                )
                nonlocal deferred_fallback
                reason = f"assistant said: {text[:120]}"
                if defer_fallback():
                    deferred_fallback = asyncio.create_task(
                        _hang_up_unless_asked(reason)
                    )
                else:
                    _request_hangup("transcript-fallback", reason)

        def _on_user_transcript(text: str, item_id: str | None = None) -> None:
            _append_transcript_turn(transcript, "user", text, item_id=item_id)

        return _on_ai_transcript, _on_user_transcript, _on_hangup

    @staticmethod
    def _make_sound_cue_callback(websocket) -> Callable[[str], Awaitable[None]]:
        async def _send_cue(cue: str) -> None:
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "sound_cue",
                        "cue": cue,
                        "sample_rate": sounds.SAMPLE_RATE,
                        "audio": base64.b64encode(sounds.PCM_CUES[cue]).decode("ascii"),
                    }
                )
            )

        return _send_cue

    async def handle_local_websocket(self, websocket):
        """
        Handle WebSocket connection for local testing.

        Allows testing without Twilio by connecting directly from a browser
        or test client.
        """
        if not _is_local_client(websocket):
            logger.warning(
                "Rejecting unauthenticated /local client %s: only clients and "
                "web pages on this machine may call",
                _websocket_peer_host(websocket) or "unknown",
            )
            await websocket.close(code=1008)
            return

        await websocket.accept()
        started_at = time.time()

        probe = _is_probe_call(websocket)
        # A probe gets a caller id of its own, so it never resumes (and thereby
        # consumes) a real caller's recent-call record or pending follow-up.
        caller_id = (
            _probe_caller_id() if probe else self._get_local_caller_id(websocket)
        )
        # A probe must not consume a real caller's pending handoff bootstrap.
        handoff_id = None if probe else self._get_local_handoff_id(websocket)
        client_context = client_context_from(websocket)
        realtime_client: OpenAIRealtimeClient | None = None
        tool_bridge: GptmeToolBridge | None = None
        vision_bridge: VisionSessionBridge | None = None
        transcript: list[TranscriptTurn] = []

        try:
            instructions = await self._build_session_instructions(
                caller_id=caller_id,
                handoff_id=handoff_id,
            )
            instructions += "\n\n" + build_local_call_instructions(client_context)
            body_adapter = self._body_adapter_for_websocket(
                websocket, transport="local"
            )
            rag_for_ws = self._rag_for_websocket(websocket, transport="local")
            if _websocket_has_vision(websocket):
                vision_bridge = VisionSessionBridge(websocket.send_text)
            session_cfg = self._build_session_config(
                instructions=instructions,
                include_body_tools=body_adapter is not None,
                include_vision_tools=vision_bridge is not None,
                include_rag_tools=rag_for_ws is not None,
                include_web_search=_is_loopback_host(_websocket_peer_host(websocket)),
            )
            on_ai_transcript, on_user_transcript, _local_hangup = (
                self._make_transcript_callbacks(
                    transcript=transcript,
                    websocket=websocket,
                    source="local",
                    call_sid=None,
                )
            )
            wrap_result = None
            if probe:
                on_ai_transcript, on_user_transcript, wrap_result = _probe_reporting(
                    websocket, on_ai_transcript, on_user_transcript
                )
            realtime_client = self._make_client(
                session_cfg,
                on_audio=lambda audio: self._send_local_audio(websocket, audio),
                on_audio_end=lambda: self._send_local_audio_end(websocket),
                on_ai_transcript=on_ai_transcript,
                on_user_transcript=on_user_transcript,
            )

            tool_bridge = GptmeToolBridge(
                call_group_id=(
                    f"probe-{time.time_ns()}"
                    if probe
                    else self._start_bridge_call_group(caller_id)
                ),
                workspace=self.workspace,
                on_result=(
                    wrap_result(realtime_client.inject_message)
                    if wrap_result
                    else realtime_client.inject_message
                ),
                on_cue=self._make_sound_cue_callback(websocket),
                on_hangup=_local_hangup,
                caller_speech_generation=lambda: realtime_client.caller_speech_generation,
                on_handoff=self._make_handoff_callback([caller_id], transcript),
                transcript_provider=lambda: transcript,
                body_adapter=body_adapter,
                vision_bridge=vision_bridge,
                rag=rag_for_ws,
                web_search_allowed=_is_loopback_host(_websocket_peer_host(websocket)),
            )
            self._seed_bridge_from_prior_leg(tool_bridge, caller_id)
            realtime_client.on_function_call = tool_bridge.handle_function_call
            # A rejected session.update must end the call instead of leaving
            # the caller with an unconfigured (or silent) provider session.
            realtime_client.on_session_failed = _hangup_on_session_failure(
                _local_hangup
            )

            await realtime_client.connect()

            async for message in websocket.iter_text():
                data = json.loads(message)

                if vision_bridge is not None and await vision_bridge.handle_message(
                    data
                ):
                    continue
                if data.get("type") == "audio":
                    # Audio chunk from client (PCM 24kHz)
                    audio_b64 = data.get("audio", "")
                    if audio_b64:
                        audio_data = base64.b64decode(audio_b64)
                        await realtime_client.send_audio(audio_data)

                elif data.get("type") == "commit":
                    await realtime_client.commit_audio()

                elif data.get("type") == "text":
                    # Headless text turn: drive a full conversation turn
                    # (including tool calls) without sending audio.
                    text = data.get("text", "")
                    if isinstance(text, str) and text.strip():
                        try:
                            await realtime_client.send_text_message(text)
                        except RuntimeError as exc:
                            logger.warning("Text turn failed: %s", exc)
                            continue
                        _append_transcript_turn(
                            transcript,
                            "user",
                            text,
                            allow_continuation=False,
                        )
                        if probe:
                            await self._send_probe_event(
                                websocket,
                                {"type": "transcript", "role": "user", "text": text},
                            )

        except WebSocketDisconnect:
            pass  # Normal path when _schedule_hangup closes the WebSocket
        except RuntimeError as exc:
            # Starlette raises RuntimeError from receive() when the socket is
            # already closed (e.g. after _schedule_hangup closes server-side).
            # Treat that as a normal disconnect instead of logging a traceback.
            if "not connected" not in str(exc).lower():
                raise
            logger.debug("Local websocket already closed before iter_text: %s", exc)
        except Exception as e:
            logger.exception("Error handling local connection: %s", e)
        finally:
            if vision_bridge is not None:
                vision_bridge.close()
            if realtime_client:
                await self._disconnect_realtime_client(realtime_client)
            if probe:
                # No `return` here: inside `finally` it would discard an error
                # or cancellation already in flight.
                logger.info(
                    "Probe call ended (%d turns); no call record", len(transcript)
                )
            else:
                await self._on_call_end(
                    caller_id,
                    "local",
                    transcript,
                    {
                        "caller_id": caller_id,
                        "provider": self.provider,
                        **({"handoff_id": handoff_id} if handoff_id else {}),
                        **(
                            {"client_context": client_context} if client_context else {}
                        ),
                    },
                    tool_bridge=tool_bridge,
                    started_at=started_at,
                    session_config=getattr(realtime_client, "session_config", None),
                )

    async def _schedule_hangup(
        self,
        websocket,
        *,
        source: str,
        reason: str | None,
        call_sid: str | None,
        playback: TwilioPlayback | None = None,
    ) -> None:
        """Terminate after response generation and transport playback complete.

        Runs from a background task registered by the tool bridge or transcript
        fallback. Twilio marks acknowledge playback; local/browser clients use
        the legacy short delay because they have no acknowledgement. When
        the socket closes, the ``handle_*_websocket`` loop exits its
        ``async for`` and falls through to the ``finally`` block, which runs
        the normal ``_on_call_end`` teardown (post-call hook, transcript
        persistence, resume record).

        For Twilio calls, also fires the REST API ``calls.update(status='completed')``
        as the authoritative kill — closing the WebSocket alone does NOT terminate
        the Twilio call at the platform level, which is why calls could continue
        long after the hangup tool was invoked.
        """
        logger.info(
            "Hangup scheduled: source=%s call_sid=%s reason=%s",
            source,
            call_sid,
            reason or "<none>",
        )
        if playback is not None:
            try:
                await playback.wait_until_played()
            except asyncio.CancelledError:
                # Caller speech cancels the hangup before the drain completes.
                # A dropped transport cannot confirm playback, but it must not
                # skip the authoritative kill: closing the WebSocket does not
                # end the call at the platform level.
                if not playback.disconnected:
                    raise
                logger.info(
                    "Farewell playback unconfirmed on disconnect; "
                    "completing call anyway: stream=%s",
                    playback.stream_sid,
                )
            except Exception as exc:
                # A transport error while draining (for example a closed
                # WebSocket raised from ``send_text``/mark wait) must not skip
                # the authoritative REST kill either. Swallowing it here is
                # safe: the terminal teardown below closes the socket anyway.
                logger.warning(
                    "Farewell playback drain failed; completing call anyway: "
                    "stream=%s error=%s",
                    playback.stream_sid,
                    exc,
                )
            playback.terminating = True
        else:
            await asyncio.sleep(_HANGUP_FAREWELL_DELAY_SECONDS)

        # The terminal kill runs in its own task: the websocket handler cancels
        # this task from its ``finally`` block on disconnect, and that second
        # cancellation must not abort the REST completion.
        termination = asyncio.ensure_future(
            self._terminate_call(websocket, source=source, call_sid=call_sid)
        )
        while not termination.done():
            try:
                await asyncio.shield(termination)
            except asyncio.CancelledError:
                continue
        if termination.exception() is not None:
            logger.warning(
                "Hangup termination failed for call %s: %s",
                call_sid,
                termination.exception(),
            )

    async def _terminate_call(
        self, websocket, *, source: str, call_sid: str | None
    ) -> None:
        """Revoke grants, complete the Twilio call, and close the media stream."""
        # Hangup is a real call end even if Twilio never sends ``stop``.
        if "twilio" in source:
            self._revoke_twilio_body_grants_for_call(call_sid)
            # Revoke the stream-auth TTL bypass immediately on hangup so a captured
            # token cannot be replayed for the 90 s idle window after the call ends.
            if call_sid:
                self._authenticated_stream_calls.discard(call_sid)
                self._cancel_stream_auth_idle_discard(call_sid)

        # Only now perform the authoritative kill. Generated/sent audio is not
        # evidence that Twilio has played it to the caller.
        twilio_account_sid = _get_config_env("TWILIO_ACCOUNT_SID")
        twilio_auth_token = _get_config_env("TWILIO_AUTH_TOKEN")
        if call_sid and twilio_account_sid and twilio_auth_token and "twilio" in source:
            try:
                from twilio.rest import Client as TwilioClient

                client = TwilioClient(twilio_account_sid, twilio_auth_token)
                loop = asyncio.get_event_loop()
                await asyncio.wait_for(
                    loop.run_in_executor(
                        None, lambda: client.calls(call_sid).update(status="completed")
                    ),
                    timeout=_TWILIO_REST_TIMEOUT_SECONDS,
                )
                logger.info("Twilio call %s terminated via REST API", call_sid)
            except Exception as exc:
                logger.warning(
                    "Failed to terminate Twilio call %s via REST API: %r",
                    call_sid,
                    exc,
                )

        # Close the WebSocket to stop the media stream.
        try:
            await websocket.close()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Error closing WebSocket during hangup: %s", exc)

    async def _disconnect_realtime_client(
        self, realtime_client: OpenAIRealtimeClient
    ) -> None:
        """Drain late transcripts without letting provider errors skip archival."""
        prepared = getattr(realtime_client, "prepared_greeting", None)
        if prepared is not None:
            await prepared.stop()
        try:
            await realtime_client.disconnect(
                drain_timeout_seconds=_CALL_END_DRAIN_TIMEOUT_SECONDS,
                idle_timeout_seconds=_CALL_END_IDLE_TIMEOUT_SECONDS,
                commit_audio=True,
                stop_audio_output=True,
            )
        except Exception:
            logger.exception("Provider disconnect failed; continuing call finalization")

    async def _send_local_audio(self, websocket, audio_data: bytes):
        """Send audio to local client."""
        audio_b64 = base64.b64encode(audio_data).decode("utf-8")
        message = {"type": "audio", "audio": audio_b64}
        await websocket.send_text(json.dumps(message))

    async def _send_local_audio_end(self, websocket):
        """Signal to local client that audio response is complete."""
        message = {"type": "audio_end"}
        await websocket.send_text(json.dumps(message))

    async def _send_browser_audio(self, websocket, audio_data: bytes):
        """Send raw PCM audio frames to the browser transport."""
        await websocket.send_bytes(audio_data)

    async def _send_browser_audio_end(self, websocket):
        """Signal that the provider finished streaming this reply's audio.

        The browser keeps playing what it has buffered; this is not a stop.
        """
        message = {"type": "audio_end"}
        await websocket.send_text(json.dumps(message))

    async def handle_browser_websocket(self, websocket):
        """Browser call on ``/voice`` (see :mod:`.browser_call`)."""
        await browser_call.handle_browser_websocket(self, websocket)

    async def _send_probe_event(self, websocket, event: dict) -> None:
        await browser_call.send_probe_event(websocket, event)

    async def _send_browser_clear(self, websocket) -> None:
        await browser_call.send_browser_clear(websocket)

    def run(self):
        """Run the server."""
        # The websocket URL carries ?ticket= and ?resume= credentials; the
        # ingress already keeps them out of its logs, so uvicorn must too.
        logging.getLogger("uvicorn.error").addFilter(_drop_logged_query)
        uvicorn.run(
            self.app,
            host=self.host,
            port=self.port,
            ws_max_size=_WS_MAX_FRAME_BYTES,
            access_log=False,
        )


@click.command()
@click.option("--host", default="0.0.0.0", help="Host to bind to")
@click.option("--port", default=8080, type=int, help="Port to bind to")
@click.option(
    "--workspace",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="Working directory for gptme commands",
)
@click.option(
    "--provider",
    default=_PROVIDER_OPENAI,
    type=click.Choice(_VALID_PROVIDERS),
    show_default=True,
    help="Realtime API provider.",
)
@click.option(
    "--model",
    default=None,
    help=(
        "Override the realtime model. Useful for OpenAI; for xAI Grok, omit this "
        "unless you need a specific model alias from the xAI console."
    ),
)
@click.option(
    "--reasoning-effort",
    default="low",
    type=click.Choice(_VALID_REASONING_EFFORTS),
    show_default=True,
    help=(
        "OpenAI Realtime reasoning effort. Ignored for xAI. OpenAI recommends "
        "starting gpt-realtime-2 at low for production voice agents."
    ),
)
@click.option(
    "--voice",
    default=None,
    help=(
        "Override the provider voice. For OpenAI Realtime, current voices include "
        "echo, alloy, ash, ballad, coral, sage, shimmer, verse, marin, and cedar."
    ),
)
@click.option(
    "--output-speed",
    default=None,
    type=click.FloatRange(0.25, 1.5),
    help=(
        "Override spoken output speed. Currently passed through only for OpenAI "
        "Realtime, which supports 0.25 to 1.5."
    ),
)
@click.option(
    "--enable-browser-transport",
    is_flag=True,
    help="Expose /voice WebSocket for browser PCM transport.",
)
@click.option("--debug", is_flag=True, help="Enable debug logging")
def main(
    host: str,
    port: int,
    workspace: str | None,
    provider: str,
    model: str | None,
    reasoning_effort: str,
    voice: str | None,
    output_speed: float | None,
    enable_browser_transport: bool,
    debug: bool,
):
    """Voice Interface Server for gptme."""
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Suppress noisy websockets debug logging (also leaks API key in headers)
    logging.getLogger("websockets").setLevel(logging.WARNING)

    server = VoiceServer(
        host=host,
        port=port,
        workspace=workspace,
        provider=provider,
        model=model,
        reasoning_effort=reasoning_effort,
        voice=voice,
        output_speed=output_speed,
        enable_browser_transport=enable_browser_transport,
    )
    if not server._api_key:
        # Without it the server starts fine and every call dies at connect,
        # with only a traceback in this log and a dropped socket in the browser.
        key = "XAI_API_KEY" if provider == _PROVIDER_GROK else "OPENAI_API_KEY"
        raise click.ClickException(
            f"{key} is not set. Export it, or put it under [env] in "
            "~/.config/gptme/config.toml. Every call needs it."
        )

    logger.info(
        "Starting voice server on %s:%s (provider=%s, model=%s, reasoning_effort=%s)",
        host,
        port,
        provider,
        model or "<default>",
        reasoning_effort if provider == _PROVIDER_OPENAI else "<ignored>",
    )
    logger.info(f"Local test endpoint: ws://{host}:{port}/local")
    if enable_browser_transport:
        logger.info(f"Browser WebSocket endpoint: ws://{host}:{port}/voice")
        logger.info(f"Browser client UI: http://{host}:{port}/browser")

    server.run()


if __name__ == "__main__":
    main()
