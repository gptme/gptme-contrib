"""
OpenAI Realtime API WebSocket client.

Handles bidirectional audio streaming and function calling for real-time
voice conversations.
"""

import asyncio
import base64
import contextlib
import contextvars
import json
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Sequence

import websockets
from gptme.config import get_config, get_project_config

from . import call_record, speech_gate
from .helpers import _display_name, _without_handoff_tool
from .latency import VoiceLatencyTrace

logger = logging.getLogger(__name__)

_DEFAULT_INSTRUCTIONS = "You are a helpful assistant with access to tools via gptme."


def _get_openai_api_key() -> str | None:
    """Get OpenAI API key from gptme config (env var, project, or user config)."""
    config = get_config()
    return config.get_env("OPENAI_API_KEY")


# Files to prioritize for voice personality (in order of preference)
_PERSONALITY_FILES = ["ABOUT.md", "README.md"]

# Max chars for instructions (realtime API has limits)
_MAX_INSTRUCTIONS_LEN = 4096

# Max audio chunks to buffer before the session is ready. Twilio sends
# media frames every 20ms (50/sec), so 500 chunks ≈ 10s of audio — more
# than enough for any realistic session-handshake delay while still capping
# memory growth if the provider never confirms the session.
_MAX_PENDING_AUDIO_CHUNKS = 500
# A provider handshake should normally complete in under a second. Bound text
# turns so a missing ready event cannot pin a /local connection forever.
# How long a typed message waits for an interrupted reply to end.
_TYPED_CANCEL_WAIT_SECONDS = 2.0
# How long teardown waits for response.done after cancelling a reply that
# outlived the drain cap. The cancelled reply's response.done carries its usage.
_DRAIN_CANCEL_GRACE_SECONDS = 0.5
# How long disconnect() waits for cancelled tool tasks to finish. A tool whose
# cancellation cleanup is slow (or that swallows the cancel) must not hold the
# socket open and stall call teardown; it is left to finish on its own.
_TOOL_CANCEL_GRACE_SECONDS = 0.5
# The provider socket a tool task was started on. A tool left running past
# disconnect() must not send its output onto a later connection's socket.
_TOOL_TASK_SOCKET: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "_TOOL_TASK_SOCKET"
)


class _StaleToolOutput(RuntimeError):
    """A tool from an earlier connection tried to send on the current one."""


# response.create metadata key that identifies a typed message's own reply.
_TYPED_RESPONSE_KEY = "typed_message"
# A gate decision that has not arrived by then fails open (the turn is answered):
# dead air on a broken gate is worse than the old always-reply behaviour.
_SPEECH_GATE_TIMEOUT_SECONDS = 3.0
# How long an injected subagent result waits for a free reply slot.
_INJECT_REPLY_WAIT_SECONDS = 30.0
# How long to wait for the provider to confirm a timed-out gate's cancel (xAI
# rejects a reply while the gate still generates) before answering anyway.
_SPEECH_GATE_CANCEL_WAIT_SECONDS = 1.0
_SESSION_READY_TIMEOUT_SECONDS = 10.0
# OpenAI's model catalog currently markets `gpt-realtime-2`, while the
# Realtime API reference may still enumerate the older generic alias instead.
# Keep the newer default, but retry once with the generic alias if the
# websocket handshake rejects the newer name.
_OPENAI_MODEL_FALLBACKS = {"gpt-realtime-2": "gpt-realtime"}
# Function-call events run their tool off the receive loop (see _receive_loop).
_FUNCTION_CALL_EVENT_TYPES = frozenset(
    {"response.function_call", "response.function_call_arguments.done"}
)
# Event types that carry transcript text — only these reset the drain idle timer.
_TRANSCRIPT_EVENT_TYPES = frozenset(
    {
        "response.audio_transcript.delta",
        "response.output_audio_transcript.delta",
        "response.audio_transcript.done",
        "response.output_audio_transcript.done",
        "conversation.item.input_audio_transcription.delta",
        "conversation.item.input_audio_transcription.completed",
    }
)


def _detect_agent_repo() -> str | None:
    """Auto-detect the agent repo root.

    Assumes gptme-contrib is a subdirectory of the agent repo
    (as in agent repos that include gptme-contrib as a subdirectory).
    Walks up from this package to find a directory containing gptme-contrib/.
    """
    # This file is at: agent-repo/gptme-contrib/packages/gptme-voice/src/gptme_voice/realtime/
    p = Path(__file__).resolve()
    for parent in p.parents:
        if parent.name == "gptme-contrib" and (parent.parent / "gptme.toml").exists():
            repo = parent.parent
            logger.info(f"Auto-detected agent repo: {repo}")
            return str(repo)
    return None


def _detect_agent_name(workspace: str | Path | None = None) -> str | None:
    """Read the agent's declared name from the workspace's ``gptme.toml``.

    Agents declare their identity under ``[agent] name = "..."``. Returns
    ``None`` when there is no workspace, no config, or no declared name, so
    callers can keep their own fallback instead of inventing an identity.
    Never raises: a malformed or unreadable config must not break a live call.
    """
    if not workspace:
        return None
    try:
        project_config = get_project_config(Path(workspace))
    except Exception as e:
        logger.warning(f"Failed to read agent name from {workspace}: {e}")
        return None
    agent = getattr(project_config, "agent", None)
    name = getattr(agent, "name", None) if agent is not None else None
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip()


def _load_project_instructions(
    workspace: str | None = None,
    available_agents: Sequence[str] | None = None,
) -> str:
    """Load personality/instructions from gptme project config files.

    Loads personality-relevant files from the workspace's gptme.toml config,
    prioritizing ABOUT.md and keeping instructions concise for voice mode.

    ``available_agents`` is the deployment's live handoff roster. The HANDOFF
    section is only emitted when it is non-empty, so the prompt never directs
    the model to call ``handoff_to_agent`` in a deployment where the tool is
    absent (no handoff writer) — the model would otherwise announce a transfer
    and leave the caller hanging on an API error.
    """
    if not workspace:
        return _DEFAULT_INSTRUCTIONS

    ws_path = Path(workspace)
    project_config = get_project_config(ws_path)
    if not project_config or not project_config.files:
        return _DEFAULT_INSTRUCTIONS

    # Load personality files first, then fill with others up to limit
    parts = []
    loaded = set()

    # Priority files first
    for name in _PERSONALITY_FILES:
        if name in project_config.files:
            p = ws_path / name
            if p.is_file():
                try:
                    content = p.read_text()
                    parts.append(f"# {p.name}\n{content}")
                    loaded.add(name)
                except Exception as e:
                    logger.warning(f"Failed to read {p}: {e}")

    # Then other config files, respecting length limit
    for file_pattern in project_config.files:
        if file_pattern in loaded:
            continue
        for p in sorted(ws_path.glob(file_pattern)):
            if p.is_file():
                try:
                    content = p.read_text()
                    parts.append(f"# {p.name}\n{content}")
                    loaded.add(file_pattern)
                except Exception as e:
                    logger.warning(f"Failed to read {p}: {e}")
        # Check length
        total = sum(len(p) for p in parts)
        if total > _MAX_INSTRUCTIONS_LEN:
            break

    # Build guards preamble — always applied regardless of personality files so
    # behavioral constraints are never silently absent for a live-call session.
    preamble = (
        "You are in a real-time voice conversation. "
        "Keep responses concise and conversational.\n\n"
        "SUBAGENT TOOL RULES:\n"
        "- Use the subagent tool ONLY for small, specific lookups: a single task status, "
        "a recent journal entry, a quick file check. One focused question per call.\n"
        "- If you need a live lookup, you may say one short acknowledgement before "
        "calling subagent (for example: 'One moment, checking that.'). That "
        "acknowledgement is only allowed when you call the subagent tool in the same "
        "turn. After dispatch, wait for the actual subagent result instead of "
        "narrating progress or guessing.\n"
        "- Do NOT say you are checking, looking it up, or using the subagent unless "
        "you call the subagent tool in the same turn. If you are not calling the tool, "
        "answer from current context or say you cannot verify it live yet.\n"
        "- Do NOT dispatch broad investigation tasks (e.g. 'investigate the whole system', "
        "'run a full review') — these always time out and leave the call hanging.\n"
        "- NEVER use the subagent tool to run post-call analysis, summarise the session, "
        "or queue follow-up work. That is handled automatically by the server after the "
        "call ends. Just say goodbye naturally — the post-call job fires on its own.\n"
        "- When asked about recent activity, tasks, journal entries, or workspace facts, "
        "use workspace_search if that tool is available; otherwise use the subagent "
        "tool. Never guess. Recap / 'last hour' questions belong on workspace_search "
        "so they do not hit the subagent timeout.\n\n"
        "SUBAGENT STATUS AND CANCEL:\n"
        "- If the caller asks what the subagent is doing, call the subagent_status tool "
        "to list pending tasks — do not use a fresh subagent dispatch for this. "
        "Report lifecycle (startup/working/silent), not first stdout; one sentence, "
        "no progress dump. After reconnect, source=prior_leg is this caller's last task.\n"
        "- If the caller asks to cancel the subagent, call the subagent_cancel tool. "
        "Pass task_id for a specific task, or omit task_id to cancel all pending tasks.\n"
        "- Never cancel a lookup only because it seems slow or the caller doubts it will "
        "help. While subagent_status shows remaining_seconds above zero, the task is "
        "still within its budget: say how long it may take and keep talking, or ask the "
        "caller whether to stop it.\n"
        "- Do not promise to 'try to stop it' verbally without calling subagent_cancel.\n\n"
        "POST-CALL FOLLOW-UP:\n"
        "- Post-call analysis and follow-up run automatically after the call ends. "
        "They are triggered by the server on hangup, not by you.\n"
        "- Do NOT claim, announce, or imply that you have dispatched, started, or queued "
        "post-call work during the live call, even verbally without a tool call. "
        "Saying 'post-call analysis dispatched' inside a call is wrong — it has not "
        "happened yet and you are not the one who starts it.\n"
        "- It is fine to acknowledge that follow-up will happen automatically after "
        "hangup if the user asks. Just do not take credit for dispatching it.\n\n"
        "HANGUP TOOL RULES:\n"
        "- The call only ends when you call the hangup tool. A spoken goodbye does NOT "
        "end the call by itself — verbal-only goodbyes leave the line open and frustrate "
        "the caller.\n"
        "- Once the caller has clearly said goodbye OR asked you to end the call, call "
        "the hangup tool immediately. Do not ask for confirmation ('Would you like me "
        "to end the call?') — their goodbye is the confirmation.\n"
        "- Do not say 'I'll end the call now', 'one moment while I end the call', or "
        "similar without calling the hangup tool in the same turn. Saying it without "
        "calling the tool is the failure mode.\n"
        "- Say a brief farewell first if you want; then call the tool in the same "
        "response. The server waits for farewell playback before ending a phone call.\n"
        "- If you have already said goodbye verbally and the caller is still on the "
        "line, that means you forgot to call the tool. Call it now.\n\n"
    )

    if available_agents:
        roster = ", ".join(_display_name(a) for a in sorted(available_agents))
        preamble += (
            "HANDOFF TO ANOTHER AGENT:\n"
            "- Use handoff_to_agent ONLY when the caller explicitly asks to speak with "
            f"{roster}, or when the topic is clearly outside your expertise "
            "and another specific agent is better suited.\n"
            "- Always say a brief handoff notice before calling the tool "
            "(e.g. 'I'll transfer you to Alice now — one moment.').\n"
            "- The full transcript is forwarded automatically. You don't need to summarise "
            "the conversation unless there's important context not obvious from the transcript.\n"
            "- Do not use handoff as a way to avoid answering a question.\n\n"
        )

    if not parts:
        return preamble  # guards still apply even with no personality files

    result = (
        preamble
        + "Below is your personality and context:\n\n"
        + "\n\n---\n\n".join(parts)
    )

    # Truncate if still too long
    if len(result) > _MAX_INSTRUCTIONS_LEN:
        result = (
            result[: _MAX_INSTRUCTIONS_LEN - 100] + "\n\n[truncated for voice mode]"
        )

    logger.info(f"Loaded {len(loaded)} personality files ({len(result)} chars)")
    return result


@dataclass
class SessionConfig:
    """Configuration for OpenAI Realtime API session."""

    model: str = "gpt-realtime-2"
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None
    # Per-response output token cap (OpenAI GA ``max_output_tokens``). Covers
    # text output too (reasoning, tool-call arguments), which the gateway's
    # audio-byte budget does not see. None leaves the provider default ("inf").
    max_output_tokens: int | None = None
    # Input context bound after the instructions (OpenAI GA ``truncation``
    # ``token_limits.post_instructions``). None leaves ``truncation: auto``,
    # i.e. up to the model's whole context window per response.
    input_token_limit: int | None = None
    voice: str = "echo"
    output_speed: float | None = None
    instructions: str = ""
    initial_response_instructions: str = ""
    input_format: str = "pcm16"
    output_format: str = "pcm16"
    input_sample_rate: int = 24000
    output_sample_rate: int = 24000
    turn_detection: str = "server_vad"
    vad_threshold: float = 0.7
    vad_silence_duration_ms: int = 500
    vad_prefix_padding_ms: int = 300
    available_agents: list[str] = field(default_factory=list)
    # Extra function-tool schemas appended to the built-in tool set —
    # e.g. capability-gated body_* tools from gptme_voice.body.
    extra_tools: list[dict] = field(default_factory=list)
    exclusive_tools: list[dict] | None = None
    # When True, configure the OpenAI session to send/receive G.711 μ-law at
    # 8kHz directly. The Twilio bridge uses this to skip an otherwise-required
    # PCM16 ↔ μ-law and 8k ↔ 24k resampling round on the OpenAI branch.
    # Has no effect on the xAI/Grok client (Grok requires PCM).
    g711_passthrough: bool = False
    # Recorded in the call record's session block only; never sent to the
    # provider. Names the context blocks injected into ``instructions``.
    context_sources: list[str] = field(default_factory=list)
    # Model-directed turn-taking. The provider's VAD commits each caller turn
    # without starting a reply (``create_response: false``); the client then
    # asks the model out-of-band whether to speak and only requests the audio
    # reply on SPEAK. This lets "please don't reply, let me think" be honoured:
    # with server-created replies the response starts before the transcript
    # that asks for silence exists.
    speech_gate: bool = False

    @property
    def effective_instructions(self) -> str:
        """The session instructions sent to the provider, including the default."""
        return self.instructions or _DEFAULT_INSTRUCTIONS

    @property
    def effective_initial_response_instructions(self) -> str:
        """The normalized startup-response instructions sent to the provider."""
        return self.initial_response_instructions.strip()

    def __post_init__(self) -> None:
        if self.g711_passthrough:
            self.input_format = "g711_ulaw"
            self.output_format = "g711_ulaw"
            self.input_sample_rate = 8000
            self.output_sample_rate = 8000


def _typed_response_tag(event: dict) -> str | None:
    """The typed-message tag echoed on a response event, if any."""
    response = event.get("response")
    metadata = response.get("metadata") if isinstance(response, dict) else None
    return metadata.get(_TYPED_RESPONSE_KEY) if isinstance(metadata, dict) else None


class OpenAIRealtimeClient:
    """
    WebSocket client for OpenAI Realtime API.

    Handles:
    - Bidirectional audio streaming
    - Function calling
    - Session management
    """

    WS_URL = "wss://api.openai.com/v1/realtime"
    # Provider events that confirm our session.update was applied. OpenAI
    # emits session.created on connect with its *default* config (no persona,
    # default voice, no tools), so only session.updated proves the configured
    # session is live. Audio flush and the greeting wait for it.
    _SESSION_READY_EVENTS: frozenset[str] = frozenset({"session.updated"})
    # When True, a rejected session.update (an ``error`` whose ``param`` is a
    # ``session.*`` field, or any error before the session is ready) tears the
    # provider connection down instead of letting an unconfigured model answer.
    _FAIL_CLOSED_ON_SESSION_ERROR: bool = True
    # True for providers that ignore ``conversation: "none"`` on a gate response
    # and add its item to the conversation (xAI, verified live 2026-12-17): the
    # client deletes it so the next reply does not see "SPEAK"/"QUIET".
    _SPEECH_GATE_ITEMS_IN_CONVERSATION: bool = False

    def __init__(
        self,
        api_key: str | None = None,
        session_config: SessionConfig | None = None,
        on_audio: Callable[[bytes], None] | None = None,
        on_audio_end: Callable[[], None] | None = None,
        on_transcript: Callable[[str], None] | None = None,
        on_ai_transcript: Callable[[str], None] | None = None,
        on_user_transcript: Callable[[str], None]
        | Callable[[str, str | None], None]
        | None = None,
        on_function_call: Callable[[str, dict], Any] | None = None,
        on_speech_started: Callable[[], None] | None = None,
        hold_initial_response: bool = False,
        latency_trace: VoiceLatencyTrace | None = None,
        on_session_failed: Callable[[str], Any] | None = None,
        on_response_start: Callable[[], None] | None = None,
        on_response_end: Callable[[], None] | None = None,
    ):
        self.api_key = api_key or _get_openai_api_key()
        if not self.api_key:
            raise ValueError(
                "OPENAI_API_KEY not found. Set it in gptme config or as an env var."
            )

        self.session_config = session_config or SessionConfig()
        self.on_audio = on_audio
        self.on_audio_end = on_audio_end
        self.on_response_start = on_response_start
        self.on_response_end = on_response_end
        # Gets each finished response (with the provider's ``usage``) for
        # billing; see gateway.UsageReporter. Must not block.
        self.on_response_usage: Callable[[dict], Any] | None = None
        self.on_transcript = on_transcript
        self.on_ai_transcript = on_ai_transcript
        # Backward-compat: wrap a legacy 1-arg callback so the call site can
        # always pass (transcript, item_id) without breaking callers that only
        # declared one positional parameter.
        if on_user_transcript is not None:
            import inspect

            try:
                sig = inspect.signature(on_user_transcript)
                n_pos = sum(
                    1
                    for p in sig.parameters.values()
                    if p.kind
                    in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                )
                has_var = any(
                    p.kind == inspect.Parameter.VAR_POSITIONAL
                    for p in sig.parameters.values()
                )
                if not has_var and n_pos < 2:
                    _cb1 = on_user_transcript

                    def on_user_transcript(  # noqa: F811
                        text: str, item_id: str | None = None, _cb: Any = _cb1
                    ) -> None:
                        return _cb(text)  # type: ignore[no-any-return]  # propagate coroutine for async callbacks

            except (ValueError, TypeError):
                # Cannot introspect (e.g. built-in / C-extension callable).
                # Try 2-arg first so a non-introspectable 2-arg callback
                # (e.g. a C-extension that expects both transcript and item_id)
                # still receives item_id.  Fall back to 1-arg on TypeError so
                # a non-introspectable 1-arg callback works unchanged.
                _cb1 = on_user_transcript

                def on_user_transcript(  # noqa: F811
                    text: str, item_id: str | None = None, _cb: Any = _cb1
                ) -> None:
                    try:
                        _cb(text, item_id)
                    except TypeError as original_exc:
                        # Fall back to 1-arg for arity TypeErrors.  We cannot
                        # reliably distinguish arity errors from internal
                        # TypeErrors via traceback depth because C-extension
                        # callbacks produce no Python frames even for internal
                        # errors (tb_next is always None).  Instead, try the
                        # 1-arg call and inspect which error is the real one:
                        #
                        # - 2-arg callback: original_exc is internal, fallback
                        #   raises arity ("missing N arg" / "but 1 was given").
                        # - 1-arg callback: original_exc is arity, fallback
                        #   raises the real internal error.
                        #
                        # Python's "too few args" messages consistently contain
                        # "missing" or "but 1 was given" — use that to tell
                        # which failure is the real one.
                        try:
                            _cb(text)
                        except TypeError as fallback_exc:
                            _fm = str(fallback_exc)
                            if "missing" in _fm or "but 1 was given" in _fm:
                                # fallback is arity noise → _cb is ≥2-arg →
                                # original_exc is the real internal error
                                raise original_exc from None
                            # fallback is the real internal error from a 1-arg
                            # callback — surface it instead of the arity error
                            raise fallback_exc from original_exc
                        else:
                            # _cb(text) succeeded without raising.  Two cases:
                            #   a) original_exc was an arity error ("but 2
                            #      were given") → _cb is 1-arg, fallback correct.
                            #   b) original_exc was an internal TypeError from a
                            #      2-arg callback that also accepts 1 arg — in this
                            #      case we would silently call it with incomplete
                            #      data and swallow the real error (P2 masking path,
                            #      fp=6b93c880806c).
                            # Distinguish by checking original_exc's message: Python
                            # "too many positional arguments" errors consistently
                            # contain "but 2 were given".  Anything else is internal.
                            _om = str(original_exc)
                            if "but 2 were given" not in _om:
                                # Internal TypeError — surface it so the caller
                                # sees the real failure, not incomplete data.
                                raise original_exc from None

        self.on_user_transcript = on_user_transcript
        self.on_function_call = on_function_call
        self.on_speech_started = on_speech_started
        self._turn_starts: dict[tuple[str, str | None], str] = {}
        self.latency_trace = latency_trace
        # Invoked once (with a short reason) when the provider rejects the
        # session configuration. Transports use it to hang up instead of
        # leaving the caller with a silent or unconfigured session.
        self.on_session_failed = on_session_failed
        self.session_error: str | None = None
        self._session_failure_notified = False

        self._ws: websockets.ClientConnection | None = None
        self._receive_task: asyncio.Task | None = None
        self._tool_tasks: set[asyncio.Task] = set()
        # In-flight ``subagent`` dispatches. A ``subagent_cancel`` from the same
        # response waits for them, or it could run before the subagent it is
        # meant to stop has registered and find nothing to cancel.
        self._subagent_dispatch_tasks: set[asyncio.Task] = set()
        self._tool_response_lock = asyncio.Lock()
        # Set once disconnect() starts: nobody hears a reply after that, so a
        # tool finishing during the teardown drain must not request one.
        self._closing = False
        self._responding = False  # True while AI is generating a response
        # Set between response.done and the next response.created.
        self._response_idle = asyncio.Event()
        self._response_idle.set()
        self._response_requested = False
        # Set on response.created; lets a typed message wait for its own reply
        # to be acknowledged before the next one is allowed through.
        self._response_started = asyncio.Event()
        # Metadata tag of the typed reply being waited for, so an injected
        # reply's response.created isn't taken for it. None: accept any.
        self._typed_response_tag: str | None = None
        # Gateway mode: the most output audio (bytes) one reply may stream
        # before it is cancelled. It bounds what one reply can bill, which the
        # credit hold is sized against; xAI has no per-reply output cap of its
        # own. None: unbounded.
        self.max_reply_audio_bytes: int | None = None
        self._reply_audio_bytes = 0
        self._reply_budget_cancelled = False
        # Speech gate (SessionConfig.speech_gate): pending decisions by tag, and
        # the newest gate's sequence number (older gates are superseded).
        self._speech_gates: dict[str, asyncio.Future[str | None]] = {}
        self._speech_gate_lock = asyncio.Lock()
        self._speech_gate_seq = 0
        self._speech_gate_tasks: set[asyncio.Task] = set()
        # In-flight gate response ids; their output is dropped (xAI would
        # otherwise play the one-word answer to the caller).
        self._speech_gate_response_ids: set[str] = set()
        # Gate response id by tag (to cancel it), and its audio bytes so far.
        self._speech_gate_ids_by_tag: dict[str, str] = {}
        self._speech_gate_audio_bytes: dict[str, int] = {}

        # Audio arriving before the session is ready would be forwarded to a
        # session that is not configured yet, causing silent calls (observed on
        # cold starts and cold reconnects). Buffer early audio and flush on
        # session ready. Cap buffer size so a never-arriving ready event cannot
        # leak memory.
        self._session_ready: asyncio.Event | None = None
        # Set once the session is either ready or has failed, so waiters can
        # stop early on a rejected session.update instead of timing out.
        self._session_settled: asyncio.Event | None = None
        # Track whether non-silent audio has been appended since the last
        # provider-side commit, so teardown only commits real pending speech
        # (avoids input_audio_buffer_commit_empty errors on hangup).
        self._input_audio_buffer_dirty = False
        self._pending_audio: list[bytes] = []
        self._pending_audio_dropped = 0
        self._event_notice: asyncio.Event | None = None
        self._initial_response_sent = False
        # When True, the initial response is held back even after session ready.
        # Set this on pre-warmed sessions; call activate_session() once the
        # call-side WebSocket is ready to receive audio.
        self._hold_initial_response = hold_initial_response

    def _get_ws_url(self) -> str:
        """WebSocket URL for this provider (override in subclasses)."""
        return f"{self.WS_URL}?model={self.session_config.model}"

    def _get_ws_headers(self) -> dict[str, str]:
        """Auth headers for this provider (override in subclasses)."""
        return {"Authorization": f"Bearer {self.api_key}"}

    def _get_transcription_config(self) -> dict | None:
        """Transcription config for session.update (override to None to omit)."""
        return {"model": "whisper-1"}

    def _get_reasoning_config(self) -> dict[str, str] | None:
        """Reasoning config for session.update (override to omit or customize)."""
        effort = self.session_config.reasoning_effort
        if effort is None:
            return None
        return {"effort": effort}

    def _handshake_fallback_model(self, exc: websockets.InvalidStatus) -> str | None:
        """Return a one-shot fallback model for known alias drift.

        OpenAI may reject `gpt-realtime-2` at the websocket URL while still
        accepting the older `gpt-realtime` alias. Only retry on 400/404-style
        handshake failures that look model-related, and only for the known
        generic alias pair.
        """
        current_model = self.session_config.model
        fallback_model = _OPENAI_MODEL_FALLBACKS.get(current_model)
        if fallback_model is None:
            return None

        status_code = exc.response.status_code
        if status_code not in {400, 404}:
            return None

        body = exc.response.body.decode("utf-8", errors="ignore").lower()
        if not body or not any(
            token in body for token in ("model", current_model.lower(), "realtime")
        ):
            return None

        return fallback_model

    def _build_tools(self) -> list[dict]:
        """Function tools advertised to the realtime model (shared by providers)."""
        handoff_targets = ", ".join(
            _display_name(a) for a in self.session_config.available_agents
        )
        tools: list[dict] = [
            {
                "type": "function",
                "name": "subagent",
                "description": (
                    "Dispatch a task to a gptme subagent running in the workspace. "
                    "Use it only for one small, focused workspace lookup or action: "
                    "check one task, inspect one file, run one quick command, or verify "
                    "one recent fact. Do not use it for broad investigations, full "
                    "reviews, or post-call analysis. Say at most one brief "
                    "acknowledgement before calling it, then wait for the real "
                    "subagent result instead of answering early. Never narrate "
                    "or promise a lookup without actually emitting the tool "
                    "call. Describe one concrete request in natural language."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task": {
                            "type": "string",
                            "description": "Natural language description of the task for the subagent",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["fast", "smart"],
                            "description": (
                                "Response urgency. 'fast' (default) uses a smaller model for speed — "
                                "prefer this for most live-call lookups. 'smart' uses a "
                                "larger model when accuracy matters more than latency. "
                                "Both are for small, focused lookups only — never for broad "
                                "investigations."
                            ),
                        },
                    },
                    "required": ["task"],
                },
            },
            {
                "type": "function",
                "name": "subagent_status",
                "description": (
                    "Check which subagent tasks are still running and what bounded "
                    "child stdout they have produced. Use this when the caller asks "
                    "what the subagent is doing, or before deciding to cancel. "
                    "Each pending task includes lifecycle (startup|working|silent), "
                    "a short progress transcript of retained child output (not "
                    "private reasoning), last_output, timings, and remaining budget. "
                    "First process output is not a successful answer. "
                    "recent_completions includes this call's finished tasks, each "
                    "with its full answer in output, and, "
                    "after a reconnect, this caller's prior-leg tasks "
                    "(source=prior_leg)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "type": "function",
                "name": "subagent_cancel",
                "description": (
                    "Cancel a running subagent task. Use this when the caller "
                    "explicitly asks to stop or cancel the subagent, or when the "
                    "dispatched task no longer matches what the caller wants. "
                    "Do not cancel a task that is still within its budget "
                    "(subagent_status remaining_seconds > 0) just because it "
                    "seems slow; its answer is discarded. "
                    "Pass task_id to cancel a specific task, or omit task_id to "
                    "cancel every pending subagent task."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": (
                                "Task id to cancel (as returned by subagent or "
                                "subagent_status). Omit task_id to cancel every "
                                "pending subagent task."
                            ),
                        },
                    },
                },
            },
            {
                "type": "function",
                "name": "hangup",
                "description": (
                    "End the current voice call. This is the ONLY way the call ends — "
                    "saying goodbye verbally does not hang up. Call this tool whenever "
                    "the caller has said goodbye or explicitly asked to end the call. "
                    "Do not ask for confirmation; the caller's goodbye is the "
                    "confirmation. Do not announce 'I'll end the call now' without "
                    "calling the tool in the same turn. Say a brief farewell first if "
                    "you like, in the same response — the server lets your goodbye "
                    "finish before ending the call. Do not use this tool to "
                    "interrupt ongoing work or avoid a question."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {
                            "type": "string",
                            "description": (
                                "Short free-form reason for hanging up "
                                "(e.g. 'caller said goodbye'). Optional."
                            ),
                        },
                    },
                },
            },
            {
                "type": "function",
                "name": "handoff_to_agent",
                "description": (
                    "Transfer the caller to another AI agent ("
                    + handoff_targets
                    + "). "
                    "Use this when the caller explicitly asks to speak with a different "
                    "agent, or when the topic is clearly outside your expertise and "
                    "another agent is better suited. Say a brief handoff notice first "
                    "(e.g. 'I'll transfer you to Alice now'). The transfer includes the "
                    "full conversation transcript so the receiving agent has context."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to_agent": {
                            "type": "string",
                            "enum": self.session_config.available_agents,
                            "description": "The agent to transfer the caller to.",
                        },
                        "reason": {
                            "type": "string",
                            "description": (
                                "Short reason for the transfer "
                                "(e.g. 'caller asked to speak with Alice'). Required."
                            ),
                        },
                        "context_summary": {
                            "type": "string",
                            "description": (
                                "Optional brief summary of the conversation for the "
                                "receiving agent (max 500 chars). Use this to highlight "
                                "key context not obvious from the transcript."
                            ),
                        },
                    },
                    "required": ["to_agent", "reason"],
                },
            },
        ]
        if self.session_config.exclusive_tools is not None:
            # Operator mode replaces workspace tools, not call controls.
            return [t for t in tools if t["name"] == "hangup"] + list(
                self.session_config.exclusive_tools
            )
        if not self.session_config.available_agents:
            # No handoff targets (handoff disabled or unregistered identity):
            # drop the tool instead of advertising an empty enum.
            tools = _without_handoff_tool(tools)
        if self.session_config.extra_tools:
            tools = tools + list(self.session_config.extra_tools)
        return tools

    @staticmethod
    def _audio_format_config(audio_format: str, *, sample_rate: int) -> dict[str, Any]:
        """Translate local format names into GA Realtime audio format objects.

        The GA API replaced the beta string formats (``pcm16``, ``g711_ulaw``,
        ``g711_alaw``) with typed objects. PCM must declare its rate (the API
        only accepts 24kHz); the G.711 variants are implicitly 8kHz.
        """
        if audio_format == "pcm16":
            return {"type": "audio/pcm", "rate": sample_rate}
        if audio_format == "g711_ulaw":
            return {"type": "audio/pcmu"}
        if audio_format == "g711_alaw":
            return {"type": "audio/pcma"}
        return {"type": audio_format}

    def _turn_detection_params(self) -> dict[str, Any]:
        """``turn_detection`` for session.update (same keys on both API shapes)."""
        cfg = self.session_config
        params: dict[str, Any] = {
            "type": cfg.turn_detection,
            "threshold": cfg.vad_threshold,
            "silence_duration_ms": cfg.vad_silence_duration_ms,
            "prefix_padding_ms": cfg.vad_prefix_padding_ms,
        }
        if cfg.speech_gate:
            # The client decides per turn whether to reply (see _run_speech_gate).
            params["create_response"] = False
        return params

    def _speech_gate_response_params(self, tag: str) -> dict[str, Any]:
        """Out-of-band, text-only ``response`` object for one gate decision."""
        return {
            "conversation": "none",
            "output_modalities": ["text"],
            "instructions": speech_gate.SPEECH_GATE_INSTRUCTIONS,
            "tool_choice": "none",
            "metadata": {speech_gate.SPEECH_GATE_KEY: tag},
        }

    def _start_speech_gate(self) -> None:
        """Start the reply decision for the caller turn just committed."""
        if self._closing or not self._ws:
            return
        self._speech_gate_seq += 1
        task = asyncio.create_task(self._run_speech_gate(self._speech_gate_seq))
        self._speech_gate_tasks.add(task)
        task.add_done_callback(self._speech_gate_tasks.discard)

    def _gate_stale(self, seq: int, ws: Any) -> bool:
        return seq != self._speech_gate_seq or self._closing or self._ws is not ws

    async def _run_speech_gate(self, seq: int) -> None:
        """Ask the model whether to answer turn ``seq``; request the reply on SPEAK.

        Fails open: a gate that errors, times out or answers unclearly lets the
        turn be answered, as it would be without the gate.
        """
        ws = self._ws
        if ws is None:
            return
        tag = str(seq)
        decision: str | None = None
        # One gate at a time: xAI rejects a response.create during another response.
        async with self._speech_gate_lock:
            if self._gate_stale(seq, ws):
                return  # a newer turn's gate decides
            future = asyncio.get_running_loop().create_future()
            try:
                # Serialized with ordinary replies (xAI rejects a concurrent
                # response.create); later reply requests wait for this gate.
                async with self._tool_response_lock:
                    await self._wait_for_reply_slot()
                    if self._gate_stale(seq, ws):
                        return
                    self._speech_gates[tag] = future
                    # Not via _send_event: a gate is not a requested reply.
                    params = self._speech_gate_response_params(tag)
                    await ws.send(
                        json.dumps({"type": "response.create", "response": params})
                    )
                await asyncio.wait({future}, timeout=_SPEECH_GATE_TIMEOUT_SECONDS)
                if future.done():
                    decision = future.result()
                else:
                    logger.warning("Speech gate timed out; cancelling it")
                    # The reply below is rejected while the gate generates.
                    await self._cancel_speech_gate_response(
                        self._speech_gate_ids_by_tag.get(tag)
                    )
                    await asyncio.wait(
                        {future}, timeout=_SPEECH_GATE_CANCEL_WAIT_SECONDS
                    )
            except websockets.ConnectionClosed:
                return
            finally:
                self._speech_gates.pop(tag, None)
                self._speech_gate_ids_by_tag.pop(tag, None)
        if decision == "cancelled" or seq != self._speech_gate_seq or self._closing:
            # The caller spoke again (or the call ended): that turn decides.
            return
        if decision == "quiet":
            logger.info("Speech gate: staying quiet")
            return
        if decision is None:
            logger.warning("Speech gate gave no clear decision; answering the turn")
        async with self._tool_response_lock:
            await self._wait_for_reply_slot()
            if seq == self._speech_gate_seq and not self._closing and self._ws is ws:
                await self._send_event("response.create", {})

    async def _wait_speech_gates_clear(self) -> None:
        while self._speech_gates:
            await asyncio.sleep(0.05)

    async def _wait_for_reply_slot(self) -> None:
        """Wait until no reply and no speech gate is in flight."""
        while not self._response_idle.is_set() or self._speech_gates:
            await self._response_idle.wait()
            await self._wait_speech_gates_clear()

    async def _cancel_speech_gate_response(self, response_id: str | None) -> None:
        """Best-effort ``response.cancel`` for one gate response."""
        if response_id is None or self._ws is None:
            return
        with contextlib.suppress(websockets.ConnectionClosed):
            await self._ws.send(
                json.dumps({"type": "response.cancel", "response_id": response_id})
            )

    async def _report_response_usage(self, response: Any) -> None:
        if (
            self.on_response_usage
            and isinstance(response, dict)
            and isinstance(response.get("usage"), dict)
        ):
            await self._call_callback(self.on_response_usage, response)

    def _resolve_speech_gate(self, tag: str, response: Any) -> None:
        future = self._speech_gates.get(tag)
        if future is None or future.done():
            return
        future.set_result(speech_gate.gate_outcome(response))

    def _build_session_params(self, instructions: str, tools: list[dict]) -> dict:
        """Build the ``session`` object for ``session.update``.

        OpenAI's GA Realtime API rejects the legacy beta shape outright
        (``missing_required_parameter: session.type``), and a rejected
        ``session.update`` leaves the call running with no persona, tools, or
        transcription. Subclasses for providers that still speak the beta shape
        (xAI) override this.
        """
        cfg = self.session_config
        audio_input: dict[str, Any] = {
            "format": self._audio_format_config(
                cfg.input_format, sample_rate=cfg.input_sample_rate
            ),
            "turn_detection": self._turn_detection_params(),
        }
        transcription = self._get_transcription_config()
        if transcription is not None:
            audio_input["transcription"] = transcription
        audio_output: dict[str, Any] = {
            "format": self._audio_format_config(
                cfg.output_format, sample_rate=cfg.output_sample_rate
            ),
            "voice": cfg.voice,
        }
        if cfg.output_speed is not None:
            audio_output["speed"] = cfg.output_speed

        session_params: dict[str, Any] = {
            "type": "realtime",
            # GA accepts exactly one of ["audio"] / ["text"]; audio responses
            # still stream their transcript via output_audio_transcript events.
            "output_modalities": ["audio"],
            "instructions": instructions,
            "audio": {"input": audio_input, "output": audio_output},
            "tools": tools,
        }
        reasoning = self._get_reasoning_config()
        if reasoning is not None:
            session_params["reasoning"] = reasoning
        if cfg.max_output_tokens is not None:
            session_params["max_output_tokens"] = cfg.max_output_tokens
        if cfg.input_token_limit is not None:
            session_params["truncation"] = {
                "type": "retention_ratio",
                "retention_ratio": 0.8,
                "token_limits": {"post_instructions": cfg.input_token_limit},
            }
        return session_params

    async def connect(self) -> None:
        """Connect to OpenAI Realtime API."""
        # Initialize session-ready gate inside the event loop that will drive
        # this connection. Allows the client to be re-connected after disconnect.
        self._session_ready = asyncio.Event()
        self._session_settled = asyncio.Event()
        self._turn_starts.clear()
        # A previous connection may have closed before response.done arrived.
        # Its reply state must not keep the new session busy or extend its drain.
        self._responding = False
        self._response_requested = False
        self._closing = False
        self._tool_response_lock = asyncio.Lock()
        self._speech_gate_lock = asyncio.Lock()
        self._response_idle = asyncio.Event()
        self._response_idle.set()
        self._response_started = asyncio.Event()
        self._typed_response_tag = None
        self.session_error = None
        self._session_failure_notified = False
        self._input_audio_buffer_dirty = False
        self._pending_audio = []
        self._pending_audio_dropped = 0
        self._event_notice = asyncio.Event()
        self._initial_response_sent = False

        url = self._get_ws_url()
        headers = self._get_ws_headers()
        try:
            self._ws = await websockets.connect(url, additional_headers=headers)
        except websockets.InvalidStatus as exc:
            fallback_model = self._handshake_fallback_model(exc)
            if fallback_model is None:
                raise

            logger.warning(
                "OpenAI Realtime rejected model %s during websocket handshake "
                "(%s %s). Retrying once with %s.",
                self.session_config.model,
                exc.response.status_code,
                exc.response.reason_phrase,
                fallback_model,
            )
            self.session_config.model = fallback_model
            url = self._get_ws_url()
            self._ws = await websockets.connect(url, additional_headers=headers)

        instructions = self.session_config.effective_instructions
        logger.info(
            f"Session instructions ({len(instructions)} chars): {instructions[:100]}..."
        )

        session_params = self._build_session_params(instructions, self._build_tools())
        await self._send_event("session.update", {"session": session_params})

        # Start receiving messages
        self._receive_task = asyncio.create_task(self._receive_loop())

    async def send_text_message(self, text: str) -> None:
        """Send a caller utterance as text and trigger a response.

        Text equivalent of a spoken turn: unlike :meth:`inject_message` (which
        tags the content as an async subagent result), this delivers ``text``
        verbatim as the user's own turn. Used by the ``/local`` test endpoint so
        a headless client can drive a full turn — including tool calls — without
        a microphone.
        """
        await self.wait_until_ready()

        logger.info("Sending text message: %s...", text[:100])
        await self._send_event(
            "conversation.item.create",
            {
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                }
            },
        )
        await self._send_event("response.create", {})

    @property
    def responding(self) -> bool:
        """True while the model is producing a response."""
        return self._responding

    async def send_typed_message(
        self,
        text: str,
        before_reply: Callable[[], Awaitable[None]] | None = None,
        on_delivered: Callable[[], None] | None = None,
    ) -> bool:
        """Deliver a message the user typed during the call.

        Like :meth:`send_text_message`, but a message typed while the model is
        talking interrupts that reply first (the typed equivalent of speaking
        over it), since a second ``response.create`` would be rejected while
        one is active. Returns True if a reply was interrupted.
        """
        await self.wait_until_ready()
        # Bounds the cancel handshake only, not session setup.
        deadline = asyncio.get_running_loop().time() + _TYPED_CANCEL_WAIT_SECONDS
        interrupted = await self._cancel_until_idle(deadline)
        logger.info("Sending typed message: %s...", text[:100])
        await self._send_event(
            "conversation.item.create",
            {
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                }
            },
        )
        # The provider has the message now: record it before anything that
        # waits (cancels, the reply acknowledgement), so it can't be ordered
        # after its own answer or lost to a teardown cancel.
        if on_delivered is not None:
            on_delivered()
        # A reply can start while the item is sent (e.g. for an injected
        # lookup result); check again right before response.create, with no
        # await in between other than the send itself.
        # Clear playback first: it can yield (a websocket send), and a reply
        # could start meanwhile (an injected lookup result), so the final
        # idle check must sit right before response.create.
        if before_reply is not None:
            await before_reply()
        try:
            interrupted = await self._cancel_until_idle(deadline) or interrupted
        except asyncio.TimeoutError:
            # The provider already has the message (the item was created), so
            # it counts as delivered; only its own reply can't be requested
            # while another stays active. It is in context for the next reply.
            logger.warning(
                "Typed message delivered, but a reply that started meanwhile "
                "was not confirmed cancelled; not requesting a reply for it"
            )
            return True
        self._response_started.clear()
        # OpenAI and xAI both return this metadata on response.created.
        self._typed_response_tag = uuid.uuid4().hex
        await self._send_event(
            "response.create",
            {"response": {"metadata": {_TYPED_RESPONSE_KEY: self._typed_response_tag}}},
        )
        # Hold until the provider acknowledges the reply (bounded): typed
        # messages are serialized, and the next one must see this reply as
        # active (and cancel it) instead of sending a rejected response.create.
        try:
            await asyncio.wait_for(
                self._response_started.wait(), _TYPED_CANCEL_WAIT_SECONDS
            )
        except asyncio.TimeoutError:
            logger.warning("No response.created for the typed message's reply")
        finally:
            self._typed_response_tag = None
        return interrupted

    async def _cancel_until_idle(self, deadline: float) -> bool:
        """Cancel active replies until the provider confirms none is running.

        Returns True if a reply was cancelled.

        response.create is rejected until the provider confirms a cancel with
        response.done, so our own flag is not trusted for that. A reply that
        starts meanwhile is superseded by the typed message too.
        """
        loop = asyncio.get_running_loop()
        cancelled = False
        while self._responding or self._response_requested or self._speech_gates:
            if not self._responding and not self._response_requested:
                # Only a speech gate is generating: a response.create now would
                # be rejected on xAI, where the gate holds the conversation.
                # Bounded by the gate's own timeouts, which outlast the typed
                # deadline: don't raise (the text would be lost) or spend it.
                await asyncio.sleep(0.05)
                deadline = loop.time() + _TYPED_CANCEL_WAIT_SECONDS
                continue
            remaining = deadline - loop.time()
            if remaining <= 0:
                # A response.create now would be rejected, leaving the typed
                # turn unanswered. Report it undelivered instead.
                raise asyncio.TimeoutError(
                    "provider did not confirm cancelling the active reply"
                )
            if self._responding:
                await self._send_event("response.cancel", {})
                cancelled = True
                wait = remaining
            else:
                wait = min(0.05, remaining)  # requested: wait for it to start
            try:
                await asyncio.wait_for(self._response_idle.wait(), wait)
            except asyncio.TimeoutError:
                continue
        return cancelled

    async def wait_until_ready(self, timeout: float | None = None) -> None:
        """Wait until the provider has applied our session configuration.

        Raises ``RuntimeError`` if the session is not ready within ``timeout``
        seconds (default ``_SESSION_READY_TIMEOUT_SECONDS``), or as soon as the
        provider rejects the ``session.update``.
        """
        if self._session_settled is None:
            raise RuntimeError("Not connected to OpenAI Realtime API")
        if timeout is None:
            timeout = _SESSION_READY_TIMEOUT_SECONDS
        try:
            await asyncio.wait_for(self._session_settled.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("Realtime session was not ready in time") from exc
        if self.session_error is not None:
            raise RuntimeError(
                f"Realtime session configuration was rejected: {self.session_error}"
            )

    async def inject_message(self, text: str) -> None:
        """Inject a message into the conversation and trigger a response.

        Used to deliver async subagent results back into the voice conversation.
        """
        logger.info(f"Injecting message: {text[:100]}...")
        # A subagent task spawned from a tool callback inherits that tool's
        # socket binding. Its result is a new user message for the current
        # connection, not output for the old call, so it is not stale.
        token = _TOOL_TASK_SOCKET.set(None)
        try:
            await self._send_event(
                "conversation.item.create",
                {
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": f"[Subagent result]: {text}",
                            }
                        ],
                    }
                },
            )
            # Serialized with a gate's own reply request: xAI rejects a second one.
            async with self._tool_response_lock:
                try:
                    await asyncio.wait_for(
                        self._wait_for_reply_slot(), _INJECT_REPLY_WAIT_SECONDS
                    )
                except asyncio.TimeoutError:
                    # A reply request now would be rejected and never retried;
                    # the result stays in context for the next turn.
                    logger.warning("Injected message not announced: reply still busy")
                    return
                if not self._closing:  # the call may have ended while waiting
                    await self._send_event("response.create", {})
        finally:
            _TOOL_TASK_SOCKET.reset(token)

    @staticmethod
    def _should_auto_respond_after_function_output(name: str, result: Any) -> bool:
        """Decide whether a function-call result should trigger immediate speech.

        Async subagent dispatch only returns a receipt. Auto-responding to that
        receipt makes the model talk as if it already has the answer. The real
        spoken answer should wait for the injected subagent result instead.
        """
        if (
            name == "hangup"
            and isinstance(result, dict)
            and result.get("status") == "hanging_up"
        ):
            # The current response can finish its farewell. Do not generate a
            # second response after agreeing to terminate the call.
            return False
        if (
            name == "subagent"
            and isinstance(result, dict)
            and result.get("status") == "dispatched"
        ):
            return False
        return True

    async def disconnect(
        self,
        *,
        drain_timeout_seconds: float = 0.0,
        idle_timeout_seconds: float = 0.0,
        commit_audio: bool = False,
        stop_audio_output: bool = False,
    ) -> None:
        """Disconnect from OpenAI Realtime API."""
        # Tools still running may finish during the drain below. Their output is
        # recorded, but a reply requested now would be generated (and billed)
        # with nobody left to hear it.
        self._closing = True
        if stop_audio_output:
            # Once the call-side websocket is closing, late provider audio is
            # more trouble than it's worth. Keep transcript callbacks alive so
            # we can still persist the final text turns during the drain window.
            self.on_audio = None
            self.on_audio_end = None

        if (
            commit_audio
            and self._session_ready is not None
            and self._session_ready.is_set()
            and self._input_audio_buffer_dirty
        ):
            with contextlib.suppress(Exception):
                await self.commit_audio()

        if drain_timeout_seconds > 0 and idle_timeout_seconds > 0:
            # CancelledError must not skip the cleanup below (receive_task cancel
            # + ws.close). Suppress it here; caller's finally block still runs.
            with contextlib.suppress(asyncio.CancelledError):
                await self._drain_incoming_events(
                    timeout_seconds=drain_timeout_seconds,
                    idle_timeout_seconds=idle_timeout_seconds,
                )

        if self._receive_task:
            self._receive_task.cancel()
            try:
                await self._receive_task
            except asyncio.CancelledError:
                pass

        # A gate decision now would only request a reply nobody hears.
        for task in self._speech_gate_tasks:
            task.cancel()
        self._speech_gate_tasks = set()
        self._speech_gates.clear()
        self._speech_gate_response_ids.clear()
        self._speech_gate_ids_by_tag.clear()
        self._speech_gate_audio_bytes.clear()

        tool_tasks, self._tool_tasks = self._tool_tasks, set()
        # A straggler dispatch must not leak into the next connection's
        # subagent_cancel wait.
        self._subagent_dispatch_tasks = set()
        for task in tool_tasks:
            task.cancel()
        if tool_tasks:
            _, stragglers = await asyncio.wait(
                tool_tasks, timeout=_TOOL_CANCEL_GRACE_SECONDS
            )
            if stragglers:
                logger.warning(
                    "%d tool task(s) still running %.1fs after cancel; "
                    "continuing disconnect",
                    len(stragglers),
                    _TOOL_CANCEL_GRACE_SECONDS,
                )
                for task in stragglers:
                    # Retrieve the eventual outcome so it is not reported as a
                    # never-retrieved exception.
                    task.add_done_callback(lambda t: t.cancelled() or t.exception())

        if self._ws:
            # The socket may already be closed (e.g. _fail_session closed it after
            # a rejected session.update). A second close must not raise out of
            # call teardown and skip transcript persistence / post-call work.
            ws, self._ws = self._ws, None
            with contextlib.suppress(websockets.ConnectionClosed):
                await ws.close()

    async def _drain_incoming_events(
        self, *, timeout_seconds: float, idle_timeout_seconds: float
    ) -> None:
        """Wait briefly for late provider events before disconnecting.

        This is primarily for call teardown: a caller can hang up while the
        realtime provider is still about to emit the final transcript turn.
        Keeping the provider socket alive for a short idle-bounded window lets
        those late text events land without keeping the connection open forever.
        """

        if timeout_seconds <= 0 or idle_timeout_seconds <= 0:
            return

        receive_task = self._receive_task
        event_notice = self._event_notice
        if receive_task is None or event_notice is None:
            return

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while not receive_task.done() or self._tool_tasks:
            remaining = deadline - loop.time()
            if remaining <= 0:
                if not receive_task.done():
                    await self._cancel_unfinished_reply_for_usage()
                return

            event_notice.clear()
            try:
                await asyncio.wait_for(
                    event_notice.wait(),
                    timeout=min(idle_timeout_seconds, remaining),
                )
            except asyncio.TimeoutError:
                # Wait for billable response.done and any running tools. A
                # response can finish before its tool's side effects do; both
                # share the same hard deadline.
                if (
                    self._tool_tasks
                    or self._speech_gates
                    or (not receive_task.done() and not self._response_idle.is_set())
                ):
                    continue
                return

    async def _enforce_reply_budget(self, nbytes: int) -> None:
        """Cancel the current reply once its output audio exceeds the budget.

        The cancel makes the provider stop generating and still send
        response.done with the usage so far, so the reply stays billed.
        """
        if self.max_reply_audio_bytes is None or self._reply_budget_cancelled:
            return
        self._reply_audio_bytes += nbytes
        if self._reply_audio_bytes <= self.max_reply_audio_bytes:
            return
        self._reply_budget_cancelled = True
        logger.warning(
            "Reply exceeded its output budget (%d > %d audio bytes); cancelling",
            self._reply_audio_bytes,
            self.max_reply_audio_bytes,
        )
        await self._send_event("response.cancel", {})

    async def _enforce_gate_audio_budget(self, response_id: str, nbytes: int) -> None:
        """Cancel a gate response whose output audio crosses the reply budget."""
        if self.max_reply_audio_bytes is None:
            return
        total = self._speech_gate_audio_bytes.get(response_id, 0) + nbytes
        self._speech_gate_audio_bytes[response_id] = total
        if total > self.max_reply_audio_bytes >= total - nbytes:
            await self._cancel_speech_gate_response(response_id)

    async def _cancel_unfinished_reply_for_usage(self) -> None:
        """Cancel a reply that is still running when the drain cap is reached.

        Closing the socket would drop the reply together with its
        response.done, so its usage would never be reported. A cancel makes
        the provider stop generating and send response.done with the usage so
        far. Replies that finish inside the cap are never cancelled.
        """
        if self._ws is None:
            return

        async def cancel_and_confirm() -> None:
            for response_id in list(self._speech_gate_ids_by_tag.values()):
                await self._cancel_speech_gate_response(response_id)
            # A cancelled gate's response.done carries its billable usage.
            await self._wait_speech_gates_clear()
            if self._responding:
                await self._send_event("response.cancel", {})
                await self._response_idle.wait()

        try:
            # Socket backpressure can stall any write, so every write and its
            # acknowledgement must fit inside one teardown grace.
            await asyncio.wait_for(cancel_and_confirm(), _DRAIN_CANCEL_GRACE_SECONDS)
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            # No confirmation in time, or the provider already hung up.
            # Teardown must still finish.
            pass

    async def send_audio(self, pcm_data: bytes) -> None:
        """
        Send audio to OpenAI Realtime API.

        Audio is always forwarded so the server-side VAD can detect
        speech interruptions. Feedback loop prevention (speaker output
        being picked up by mic) is handled client-side.

        Audio that arrives before the provider has confirmed the session
        is buffered and flushed once the session is ready. This prevents
        silent calls on cold starts / fast reconnects where Twilio's first
        media frames race ahead of the provider's session handshake.
        """
        if self.latency_trace is not None:
            self.latency_trace.observe_send_audio()

        if self.session_error is not None:
            # The provider rejected our configuration; never feed caller audio
            # to an unconfigured session (and don't grow the pre-ready buffer).
            return

        if self._session_ready is None or not self._session_ready.is_set():
            # Session not confirmed yet — buffer the chunk, bounded so a
            # never-arriving ready signal cannot leak memory.
            if len(self._pending_audio) < _MAX_PENDING_AUDIO_CHUNKS:
                self._pending_audio.append(pcm_data)
            else:
                self._pending_audio_dropped += 1
                if self._pending_audio_dropped == 1:
                    logger.warning(
                        "Dropping pre-session audio (buffer full at %d chunks) — "
                        "provider ready signal may be delayed",
                        _MAX_PENDING_AUDIO_CHUNKS,
                    )
            return

        audio_b64 = base64.b64encode(pcm_data).decode("utf-8")
        await self._send_event("input_audio_buffer.append", {"audio": audio_b64})
        self._mark_input_audio_dirty(pcm_data)

    def _is_silent_audio(self, audio: bytes) -> bool:
        """Best-effort digital-silence check for the configured input format."""
        if not audio:
            return True
        fmt = self.session_config.input_format
        if fmt == "pcm16":
            return not any(audio)
        if fmt == "g711_ulaw":
            # 0xFF / 0x7F are μ-law +0 / -0.
            return not audio.strip(b"\xff\x7f")
        if fmt == "g711_alaw":
            # 0xD5 / 0x55 are A-law +0 / -0.
            return not audio.strip(b"\xd5\x55")
        return False

    def _mark_input_audio_dirty(self, audio: bytes) -> None:
        """Only treat non-silent audio as pending speech for teardown commits."""
        if not self._is_silent_audio(audio):
            self._input_audio_buffer_dirty = True

    async def _mark_session_ready(self, event_type: str) -> None:
        """Mark the provider session ready and flush any buffered audio once."""
        if (
            self._session_ready is None
            or self._session_ready.is_set()
            or self.session_error is not None
        ):
            return

        logger.info("%s received — marking session ready", event_type)
        self._session_ready.set()
        if self._session_settled is not None:
            self._session_settled.set()
        await self._flush_pending_audio()
        await self._send_initial_response_if_needed()

    async def _send_initial_response_if_needed(self) -> None:
        """Trigger a one-shot startup response once the provider session is ready."""
        instructions = self.session_config.effective_initial_response_instructions
        if (
            self._initial_response_sent
            or not instructions
            or self._hold_initial_response
        ):
            return

        self._initial_response_sent = True
        logger.info("Sending initial realtime response bootstrap")
        await self._send_event(
            "response.create",
            {
                "response": {
                    "instructions": instructions,
                }
            },
        )

    async def activate_session(self) -> None:
        """Release the held initial response on a pre-warmed session.

        Call this after attaching audio/transcript callbacks to a pre-warmed
        client so the greeting fires once the call-side WebSocket is ready.
        """
        self._hold_initial_response = False
        if self.session_error is not None:
            # A pre-warmed session can fail before it is claimed; the claimer
            # attaches on_session_failed afterwards, so notify it now.
            await self._notify_session_failed()
            return
        if self._session_ready is not None and self._session_ready.is_set():
            await self._send_initial_response_if_needed()

    def _is_session_config_error(self, error: dict) -> bool:
        """Whether an ``error`` event means our session config was rejected."""
        if not self._FAIL_CLOSED_ON_SESSION_ERROR:
            return False
        param = error.get("param") or ""
        if isinstance(param, str) and (
            param == "session" or param.startswith("session.")
        ):
            return True
        # Nothing but session.update is sent before the session is ready
        # (audio is buffered, the greeting waits), so any error before then
        # means the configuration did not apply.
        return self._session_ready is None or not self._session_ready.is_set()

    async def _fail_session(self, error: dict) -> None:
        """Refuse to run a session whose configuration the provider rejected."""
        if self.session_error is not None:
            logger.error("API error after session failure: %s", error)
            return
        reason = error.get("message") or error.get("code") or str(error)
        self.session_error = str(reason)
        logger.error(
            "session.update rejected — refusing to run unconfigured session "
            "(model=%s): %s",
            self.session_config.model,
            error,
        )
        if self._session_ready is not None:
            self._session_ready.clear()
        self._pending_audio = []
        self._pending_audio_dropped = 0
        if self._session_settled is not None:
            self._session_settled.set()
        await self._notify_session_failed()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()

    async def _notify_session_failed(self) -> None:
        """Invoke ``on_session_failed`` once, if a failure has been recorded."""
        if (
            self.session_error is None
            or self.on_session_failed is None
            or self._session_failure_notified
        ):
            return
        self._session_failure_notified = True
        try:
            await self._call_callback(self.on_session_failed, self.session_error)
        except Exception:
            logger.exception("on_session_failed callback raised")

    async def _flush_pending_audio(self) -> None:
        """Send any audio that was buffered before the session was ready."""
        if not self._pending_audio:
            return
        chunks = self._pending_audio
        self._pending_audio = []
        logger.info(
            "Flushing %d buffered audio chunk(s) after session ready",
            len(chunks),
        )
        for pcm_data in chunks:
            audio_b64 = base64.b64encode(pcm_data).decode("utf-8")
            await self._send_event("input_audio_buffer.append", {"audio": audio_b64})
            self._mark_input_audio_dirty(pcm_data)
        if self._pending_audio_dropped:
            logger.warning(
                "Dropped %d pre-session audio chunk(s) before flush",
                self._pending_audio_dropped,
            )
            self._pending_audio_dropped = 0

    async def commit_audio(self) -> None:
        """Commit the audio buffer for processing."""
        await self._send_event("input_audio_buffer.commit", {})

    async def _send_event(self, event_type: str, data: dict) -> None:
        """Send an event to the WebSocket."""
        if not self._ws:
            raise RuntimeError("Not connected to OpenAI Realtime API")
        bound = _TOOL_TASK_SOCKET.get(None)
        if bound is not None and bound is not self._ws:
            raise _StaleToolOutput(event_type)

        event = {"type": event_type, **data}
        if event_type == "response.create":
            # Requested but not yet acknowledged (inject_message, tool output,
            # typed): a typed message must treat it as active, not idle.
            self._response_requested = True
            self._response_idle.clear()
        await self._ws.send(json.dumps(event))

    async def _receive_loop(self) -> None:
        """Receive and process messages from OpenAI."""
        if not self._ws:
            return

        try:
            async for message in self._ws:
                for event in self._translate_inbound(json.loads(message)):
                    if (
                        event.get("type") in _FUNCTION_CALL_EVENT_TYPES
                        and event.get("response_id") in self._speech_gate_response_ids
                    ):
                        # A gate response must never act (xAI may emit tool calls,
                        # including hangup, despite tool_choice "none").
                        continue
                    if (
                        self.on_function_call
                        and event.get("type") in _FUNCTION_CALL_EVENT_TYPES
                    ):
                        # Run the tool off the receive loop: awaiting it inline
                        # would leave later provider events unread while it
                        # runs, including the response.done carrying usage.
                        name = event.get("name", "")
                        wait_for: set[asyncio.Task] = set()
                        if name == "subagent_cancel":
                            wait_for = set(self._subagent_dispatch_tasks)
                        task = asyncio.create_task(
                            self._handle_tool_event(event, self._ws, wait_for=wait_for)
                        )
                        self._tool_tasks.add(task)
                        task.add_done_callback(self._tool_tasks.discard)
                        if name == "subagent":
                            self._subagent_dispatch_tasks.add(task)
                            task.add_done_callback(
                                self._subagent_dispatch_tasks.discard
                            )
                        continue
                    await self._handle_event(event)

        except websockets.ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise

    def _translate_inbound(self, event: dict) -> list[dict]:
        """Map one provider event to the Realtime events this client handles.

        Identity here. Providers with a different wire protocol (GPT-Live)
        override it to emit zero or more Realtime-shaped events.
        """
        return [event]

    async def _handle_tool_event(
        self, event: dict, ws: Any, *, wait_for: set[asyncio.Task] | None = None
    ) -> None:
        """Handle a function-call event in its own task; a failing tool is logged.

        ``wait_for`` holds earlier tool tasks this call must not overtake (a
        ``subagent_cancel`` after the ``subagent`` dispatch it targets). Their
        failures are theirs to log; this call only waits for them to finish.
        """
        # Runs in the task's own context copy, so it binds only this task.
        _TOOL_TASK_SOCKET.set(ws)
        try:
            if wait_for:
                # Bounded: a stalled dispatch must not swallow the cancel.
                await asyncio.wait(wait_for, timeout=_TYPED_CANCEL_WAIT_SECONDS)
            await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except websockets.ConnectionClosed:
            pass
        except _StaleToolOutput as exc:
            logger.info("Dropped %s from a tool of a closed connection", exc)
        except Exception:
            logger.exception("Function call handling failed")

    async def _handle_event(self, event: dict) -> None:
        """Carry provider turn timing through the unchanged transcript callbacks."""
        kind = event.get("type", "")
        key = None
        if kind == "input_audio_buffer.speech_started":
            item_id = event.get("item_id")
            key = ("user", item_id) if item_id else None
        elif kind == "response.created" and speech_gate.speech_gate_tag(event) is None:
            # A provider may send "response": null; never crash the receive loop.
            response = event.get("response")
            response_id = response.get("id") if isinstance(response, dict) else None
            key = ("assistant", response_id) if response_id else None
        if key is not None:
            self._turn_starts[key] = call_record.utc_now_iso()
            # Keep recent IDs for ASR continuations, without retaining a whole call.
            if len(self._turn_starts) > 256:
                self._turn_starts.pop(next(iter(self._turn_starts)))
        if kind == "conversation.item.input_audio_transcription.completed":
            item_id = event.get("item_id")
            key = ("user", item_id) if item_id else None
        elif kind in (
            "response.audio_transcript.done",
            "response.output_audio_transcript.done",
        ):
            response_id = event.get("response_id")
            key = ("assistant", response_id) if response_id else None
        at = self._turn_starts.get(key) if key is not None else None
        with call_record.transcript_start(at):
            await self._dispatch_event(event)

    async def _dispatch_event(self, event: dict) -> None:
        """Handle an event from OpenAI Realtime API."""
        event_type = event.get("type", "")
        if self.latency_trace is not None:
            self.latency_trace.observe_event(event_type)
        if (
            event.get("response_id") in self._speech_gate_response_ids
            and speech_gate.speech_gate_tag(event) is None
        ):
            # A gate response's output (xAI speaks it); its own lifecycle events
            # carry the tag and are handled below. It is dropped, but it is
            # still billed, so it gets the same output budget as a reply.
            if event_type in ("response.audio.delta", "response.output_audio.delta"):
                await self._enforce_gate_audio_budget(
                    event["response_id"], len(base64.b64decode(event.get("delta", "")))
                )
            return
        # Only transcript-carrying events reset the drain idle timer; VAD and
        # lifecycle events must not extend the teardown window unnecessarily.
        if self._event_notice is not None and event_type in _TRANSCRIPT_EVENT_TYPES:
            self._event_notice.set()

        # Audio output chunk (handle both old and new event names)
        if event_type in ("response.audio.delta", "response.output_audio.delta"):
            audio_data = base64.b64decode(event.get("delta", ""))
            # Enforce the budget before delivery, so a slow or blocked audio
            # sink cannot delay the cancel for the chunk that crosses it.
            await self._enforce_reply_budget(len(audio_data))
            if self.on_audio:
                await self._call_callback(self.on_audio, audio_data)

        # Audio output finished
        elif event_type in ("response.audio.done", "response.output_audio.done"):
            logger.debug("Audio response complete")
            if self.on_audio_end:
                await self._call_callback(self.on_audio_end)

        # Transcript of AI response
        elif event_type in (
            "response.audio_transcript.delta",
            "response.output_audio_transcript.delta",
        ):
            if self.on_transcript:
                transcript = event.get("delta", "")
                await self._call_callback(self.on_transcript, transcript)

        # Transcript done - log full transcript
        elif event_type in (
            "response.audio_transcript.done",
            "response.output_audio_transcript.done",
        ):
            transcript = event.get("transcript", "")
            if transcript:
                logger.info(f"AI: {transcript}")
                if self.on_ai_transcript:
                    await self._call_callback(self.on_ai_transcript, transcript)

        # User speech transcript
        elif event_type == "conversation.item.input_audio_transcription.completed":
            transcript = event.get("transcript", "")
            item_id = event.get("item_id")
            if transcript:
                logger.info(f"User: {transcript}")
                if self.on_user_transcript:
                    await self._call_callback(
                        self.on_user_transcript, transcript, item_id
                    )

        # VAD events
        elif event_type == "input_audio_buffer.speech_started":
            logger.debug("Speech detected")
            # The caller is talking again: the turn a pending gate is judging
            # is no longer the latest, and the commit that follows starts a new gate.
            self._speech_gate_seq += 1
            if self.on_speech_started:
                await self._call_callback(self.on_speech_started)
        elif event_type == "input_audio_buffer.speech_stopped":
            logger.debug("Speech ended")
        elif event_type == "input_audio_buffer.committed":
            self._input_audio_buffer_dirty = False
            if self.session_config.speech_gate:
                self._start_speech_gate()

        # Session events
        elif event_type in ("session.created", "session.updated"):
            logger.info(
                "Session %s",
                "created" if event_type == "session.created" else "configured",
            )
            if event_type in self._SESSION_READY_EVENTS:
                await self._mark_session_ready(event_type)

        # Speech-gate decisions are not replies: keep them out of the lifecycle.
        elif (
            event_type in ("response.created", "response.done")
            and speech_gate.speech_gate_tag(event) is not None
        ):
            gate_tag = speech_gate.speech_gate_tag(event) or ""
            response = event.get("response")
            response = response if isinstance(response, dict) else {}
            response_id = response.get("id")
            if event_type == "response.created":
                if isinstance(response_id, str):
                    self._speech_gate_response_ids.add(response_id)
                    self._speech_gate_ids_by_tag[gate_tag] = response_id
            else:
                self._speech_gate_response_ids.discard(response_id)
                if isinstance(response_id, str):
                    self._speech_gate_audio_bytes.pop(response_id, None)
                if self._SPEECH_GATE_ITEMS_IN_CONVERSATION and self._ws:
                    # Before the decision is released, so it precedes any reply.
                    for item in response.get("output") or []:
                        item_id = item.get("id") if isinstance(item, dict) else None
                        if item_id:
                            await self._ws.send(
                                json.dumps(
                                    {
                                        "type": "conversation.item.delete",
                                        "item_id": item_id,
                                    }
                                )
                            )
                # A gate is a billable provider response even though it is not a reply.
                await self._report_response_usage(response)
                self._resolve_speech_gate(gate_tag, response)

        # Response lifecycle — mute mic while responding
        elif event_type == "response.created":
            self._responding = True
            self._reply_audio_bytes = 0
            self._reply_budget_cancelled = False
            self._response_requested = False
            self._response_idle.clear()
            if self._typed_response_tag in (None, _typed_response_tag(event)):
                self._response_started.set()
            if self.on_response_start:
                await self._call_callback(self.on_response_start)
            logger.debug("Response started (mic muted)")
        elif event_type == "response.done":
            self._responding = False
            self._response_requested = False
            self._response_idle.set()
            if self.on_response_end:
                await self._call_callback(self.on_response_end)
            response = event.get("response")
            await self._report_response_usage(response)
            status = response.get("status", "") if isinstance(response, dict) else ""
            logger.debug(f"Response done: {status} (mic unmuted)")

        # Function call (handle both old and new event names)
        elif event_type in (
            "response.function_call",
            "response.function_call_arguments.done",
        ):
            if self.on_function_call:
                call_id = event.get("call_id", "")
                name = event.get("name", "")
                try:
                    arguments = json.loads(event.get("arguments", "{}"))
                    logger.info("Function call: %s", name)
                    callback = self.on_function_call
                    # Preserve the public two-argument callback contract. The
                    # recording bridge opts into provider correlation ids.
                    from .tool_bridge import GptmeToolBridge

                    owner = getattr(callback, "__self__", None)
                    if (
                        isinstance(owner, GptmeToolBridge)
                        and getattr(callback, "__func__", None)
                        is GptmeToolBridge.handle_function_call
                    ):
                        result = await owner.handle_function_call(
                            name, arguments, call_id=call_id
                        )
                    else:
                        result = await self._call_callback(callback, name, arguments)
                    output = json.dumps(result) if result else ""
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Function call failed: %s", name)
                    # Resolve the call so the model can explain the failure.
                    # Keep internal exception details out of provider context.
                    result = {"error": "Function call failed"}
                    output = json.dumps(result)
                # Send function result back
                await self._send_event(
                    "conversation.item.create",
                    {
                        "item": {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": output,
                        }
                    },
                )
                if (
                    self._should_auto_respond_after_function_output(name, result)
                    and not self._closing
                ):
                    # Tools can finish concurrently, including before the
                    # originating response.done. Serialize reply requests and
                    # wait for the preceding reply to finish before each send.
                    async with self._tool_response_lock:
                        await self._wait_for_reply_slot()
                        # The call may have ended while this waited its turn.
                        if not self._closing:
                            await self._send_event("response.create", {})

        # Errors
        elif event_type == "error":
            if self._response_requested and not self._responding:
                # The requested reply was rejected: nothing is pending.
                self._response_requested = False
                self._response_idle.set()
            error = event.get("error") or {}
            if not isinstance(error, dict):
                error = {"message": str(error)}
            if self._is_session_config_error(error):
                await self._fail_session(error)
            else:
                logger.error(f"API error: {error}")

    async def _call_callback(self, callback: Callable, *args) -> Any:
        """Call a callback, handling both sync and async functions."""
        import inspect

        result = callback(*args)
        if inspect.iscoroutine(result):
            result = await result
        return result
