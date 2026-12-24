"""Bind a browser voice call to a gptme-server conversation.

When gptme-server runs gptme-voice as its voice sidecar, it opens ``/voice``
with ``?conversation_id=<id>``. This module lets the call:

- read the conversation (recent messages and workspace) so the realtime
  model knows what the user was doing, and
- append transcript turns to that conversation while the call runs, so they
  show up live in the webui next to typed messages, and
- run lookups as steps of that conversation (:class:`ConversationLookup`), so
  they appear in the chat and use its workspace, model and tools.

Both use the server's HTTP API with ``GPTME_VOICE_GPTME_SERVER_URL`` and
``GPTME_VOICE_GPTME_SERVER_KEY``, which the server sets when it starts the
sidecar.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx

from .tool_bridge import (
    _FAST_MODE_BUDGET_SECONDS,
    _SMART_MODE_BUDGET_SECONDS,
    ToolResult,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

# Recent history handed to the realtime model at session start.
CONTEXT_MAX_MESSAGES = 20
CONTEXT_MAX_CHARS_PER_MESSAGE = 600
CONTEXT_MAX_CHARS = 6000

# A turn is posted once it has gone this long without changing. Some providers
# (xAI) re-send a completed transcript with more text shortly after the first.
SETTLE_SECONDS = 1.2
RETRY_SECONDS = 2.0
_RETRY_STATUSES = frozenset({408, 409, 429})
FINAL_FLUSH_ATTEMPTS = 5


@dataclass
class ConversationContext:
    instructions: str | None
    workspace: str | None
    # False when the conversation's config couldn't be read, so its workspace
    # is unknown (not "the server's default"): callers must fail closed.
    workspace_known: bool = True
    # False when the conversation itself couldn't be loaded (404, auth, ...):
    # nothing may be posted to it.
    loaded: bool = True


def _conversation_url(server_url: str, conversation_id: str, suffix: str = "") -> str:
    quoted = urllib.parse.quote(conversation_id, safe="")
    return f"{server_url.rstrip('/')}/api/v2/conversations/{quoted}{suffix}"


def format_conversation_context(messages: Sequence[dict[str, Any]]) -> str | None:
    """Render recent user/assistant messages as instructions for the voice model."""
    lines: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        if msg.get("hide"):
            continue
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        if len(content) > CONTEXT_MAX_CHARS_PER_MESSAGE:
            content = content[:CONTEXT_MAX_CHARS_PER_MESSAGE].rstrip() + " [...]"
        lines.append(f"{role.title()}: {content}")
    lines = lines[-CONTEXT_MAX_MESSAGES:]
    if not lines:
        return None

    # Keep the newest lines within the character budget.
    kept: list[str] = []
    total = 0
    for line in reversed(lines):
        if total + len(line) > CONTEXT_MAX_CHARS:
            break
        kept.append(line)
        total += len(line) + 1
    kept.reverse()
    return (
        "CONVERSATION CONTEXT: This voice call continues an existing gptme chat. "
        "Your spoken turns are added to that chat. The most recent messages "
        "(the text chat is the source of truth):\n" + "\n".join(kept)
    )


async def fetch_conversation_context(
    server_url: str,
    api_key: str,
    conversation_id: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> ConversationContext:
    """Read recent history and the workspace of *conversation_id*.

    Never raises: a call without context is better than no call.
    """
    headers = {"Authorization": f"Bearer {api_key}"}

    async def _get(c: httpx.AsyncClient, suffix: str) -> dict[str, Any]:
        resp = await c.get(
            _conversation_url(server_url, conversation_id, suffix), headers=headers
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def _load(
        c: httpx.AsyncClient,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        conversation = await _get(c, "")
        try:
            config: dict[str, Any] | None = await _get(c, "/config")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Could not load the config of %s: %s", conversation_id, exc)
            config = None
        return conversation, config

    try:
        if client is None:
            async with httpx.AsyncClient(timeout=5) as own_client:
                conversation, config = await _load(own_client)
        else:
            conversation, config = await _load(client)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Could not load conversation %s: %s", conversation_id, exc)
        return ConversationContext(
            instructions=None, workspace=None, workspace_known=False, loaded=False
        )

    log = conversation.get("log")
    chat_config = config.get("chat") if config is not None else None
    workspace = chat_config.get("workspace") if isinstance(chat_config, dict) else None
    ws_path = (
        os.path.expanduser(workspace)
        if isinstance(workspace, str) and workspace
        else None
    )
    absolute = ws_path is not None and os.path.isabs(ws_path)
    return ConversationContext(
        instructions=format_conversation_context(log if isinstance(log, list) else []),
        workspace=ws_path if absolute else None,
        # A relative path would resolve against this sidecar's cwd, not the
        # server's: treat it as unknown rather than guess.
        workspace_known=config is not None and (absolute or ws_path is None),
    )


class LiveTranscriptSink:
    """Post transcript turns to the conversation shortly after each one settles.

    The transcript list is owned by the call handler; it only ever appends a
    turn or replaces the last one (provider partials), so a turn's index is a
    stable id within the call.
    """

    def __init__(
        self,
        *,
        server_url: str,
        api_key: str,
        conversation_id: str,
        call_sid: str,
        transcript: list[Any],
        call_metadata: dict[str, Any] | None = None,
        client: httpx.AsyncClient | None = None,
        settle_seconds: float = SETTLE_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
        tool_calls: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._url = _conversation_url(server_url, conversation_id, "/transcript")
        # The realtime model's own tool calls (GptmeToolBridge.get_tool_calls),
        # posted as system turns the server renders (gptme-contrib#3221). A
        # server without tool-call turns skips them.
        self.tool_calls = tool_calls
        # Tool-call index -> the fields last posted (a status change re-posts).
        self._posted_tools: dict[int, str] = {}
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._call_sid = call_sid
        self._transcript = transcript
        self._call_metadata = {
            **(call_metadata or {}),
            "call_sid": call_sid,
        }
        self._client = client
        self._owns_client = client is None
        self._settle_seconds = settle_seconds
        self._retry_seconds = retry_seconds
        # Index -> text last posted. A provider can revise a turn after it was
        # posted (e.g. a longer final transcript); revised turns are posted again
        # and the server updates them in place (same turn_id).
        self._posted: dict[int, str] = {}
        # Index -> (text, when it last changed), to tell settled turns apart.
        self._seen: dict[int, tuple[str, float]] = {}
        # Turns that cannot be revised (typed messages).
        self._final: set[int] = set()
        self._timer: asyncio.Task[None] | None = None
        self._flushing = False  # a timer or close() is inside flush()
        self._again: float | None = None  # a notify arrived during that flush
        self._lock = asyncio.Lock()
        self._closed = False
        self._closing = False

    def notify(self, *, immediate: bool = False) -> None:
        """Call after the transcript changed; (re)starts the settle timer.

        *immediate* marks the newest turn as final (a typed message, unlike a
        provider speech transcript, is never revised) and flushes without
        waiting. Earlier turns still in their settle window are not posted
        early: the flush stops there and retries once they settle, so the
        chat keeps the call's order.
        """
        if self._closed:
            # Disconnect has a bounded cancellation grace; a surviving tool
            # can still report its terminal status after the speech sink closes.
            if self._pending_tool_calls():
                self._schedule(0)
            return
        self._observe()
        if immediate and self._transcript:
            self._final.add(len(self._transcript) - 1)
        self._schedule(0 if immediate else self._settle_seconds)

    def _observe(self) -> None:
        now = time.monotonic()
        for i, turn in enumerate(self._transcript):
            text = str(turn.text)
            seen = self._seen.get(i)
            if seen is None or seen[0] != text:
                self._seen[i] = (text, now)

    def _settled(self, i: int, text: str, now: float) -> bool:
        if i in self._final:
            return True
        seen = self._seen.get(i)
        if seen is None or seen[0] != text:
            return False
        # Small slack (the timer fires settle_seconds after the last change),
        # never more than half the window, so a tiny window still holds.
        slack = min(0.05, self._settle_seconds / 2)
        return now - seen[1] >= self._settle_seconds - slack

    def _schedule(self, delay: float) -> None:
        if self._flushing or self._closing:
            # Never cancel a POST in flight; flush again right after it.
            self._again = delay if self._again is None else min(self._again, delay)
            return
        if self._timer is not None and not self._timer.done():
            self._timer.cancel()
        self._timer = asyncio.create_task(self._flush_after(delay))

    async def _flush_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._flushing = True
        try:
            if self._closed:
                await self._final_flush()
                result = "ok"
            else:
                result = await self.flush(force=False)
        finally:
            self._flushing = False
        again, self._again = self._again, None
        if self._closed:
            if again is not None:
                self._schedule(again)
            return
        if result == "retry":
            # Keep the backoff; turns that arrived meanwhile go with the retry.
            self._schedule(self._retry_seconds)
        elif result == "held":
            self._schedule(self._settle_seconds)
        elif again is not None:
            self._schedule(again)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10)
        return self._client

    async def flush(self, *, force: bool = True) -> str:
        """Post unposted turns. Returns "ok", "held", "retry" or "error".

        Without *force*, posting stops before the first turn still in its
        settle window ("held": call again once it settled).
        """
        async with self._lock:
            self._observe()
            now = time.monotonic()
            pending = []
            held = False
            for i, turn in enumerate(self._transcript):
                if not str(turn.text).strip() or self._posted.get(i) == turn.text:
                    continue
                if not force and not self._settled(i, str(turn.text), now):
                    held = True
                    break
                pending.append((i, turn))
            # Keep the whole batch when tools are waiting: posting only its
            # speech prefix could put that speech ahead of an earlier tool.
            tools = self._pending_tool_calls()
            if held and tools:
                return "held"
            if not pending and not tools:
                return "held" if held else "ok"
            payload: dict[str, Any] = {
                "turns": [
                    {
                        "role": turn.role,
                        "text": turn.text,
                        "turn_id": f"{self._call_sid}:{i}",
                        "at": getattr(turn, "at", None),
                    }
                    for i, turn in pending
                ]
                + [
                    {
                        "role": "system",
                        "turn_id": f"{self._call_sid}:tool:{n}",
                        "tool_call": fields,
                    }
                    for n, fields, _key in tools
                ],
                "call_metadata": self._call_metadata,
            }

            def started_at(turn: dict[str, Any]) -> datetime:
                value = turn.get("tool_call", {}).get("at") or turn.get("at") or ""
                try:
                    parsed = datetime.fromisoformat(value)
                    return (
                        parsed.replace(tzinfo=timezone.utc)
                        if parsed.tzinfo is None
                        else parsed
                    )
                except (TypeError, ValueError):
                    return datetime.max.replace(tzinfo=timezone.utc)

            # Legacy turns lack timestamps: retain their speech-first order.
            if all(getattr(turn, "at", None) for _, turn in pending):
                payload["turns"].sort(key=started_at)
            for turn_payload in payload["turns"]:
                turn_payload.pop("at", None)
            try:
                resp = await self._get_client().post(
                    self._url, json=payload, headers=self._headers
                )
            except httpx.HTTPError as exc:
                logger.warning("Live transcript post failed: %s", exc)
                return "retry"
            if resp.status_code in _RETRY_STATUSES or resp.status_code >= 500:
                # 409: the text agent is generating and the server asks us to
                # retry. 408/429/5xx: transient. Unposted turns stay pending.
                if resp.status_code != 409:
                    logger.warning(
                        "Live transcript post failed (%d), will retry",
                        resp.status_code,
                    )
                return "retry"
            # Recorded as handled either way: a permanent rejection (auth, a
            # malformed request) would fail again, so those turns are dropped
            # rather than re-sent with every later turn.
            self._posted.update((i, turn.text) for i, turn in pending)
            self._posted_tools.update((n, key) for n, _fields, key in tools)
            if resp.status_code >= 400:
                logger.warning(
                    "Live transcript post rejected (%d), dropped %d turn(s): %s",
                    resp.status_code,
                    len(pending) + len(tools),
                    resp.text[:200],
                )
                return "error"
            return "held" if held else "ok"

    def _pending_tool_calls(self) -> list[tuple[int, dict[str, Any], str]]:
        """Tool calls new or changed since last posted: (index, fields, key)."""
        if self.tool_calls is None:
            return []
        try:
            calls = self.tool_calls()
        except Exception as exc:  # never let telemetry break the transcript
            logger.warning("Could not read voice tool calls: %s", exc)
            return []
        pending = []
        for n, call in enumerate(calls):
            fields = {
                key: call[key]
                for key in ("name", "status", "duration_s", "arguments", "at")
                if call.get(key) is not None
            }
            key = json.dumps(fields, sort_keys=True, default=str)
            if fields.get("name") and self._posted_tools.get(n) != key:
                pending.append((n, fields, key))
        return pending

    async def close(self) -> None:
        """Close speech delivery; late tool statuses get bounded final flushes."""
        self._closing = True
        self._closed = True
        if self._timer is not None and not self._timer.done():
            if not self._flushing:
                self._timer.cancel()
            # A POST in flight runs to completion, so its turns are marked
            # posted (or kept for the final flush) instead of lost.
            await asyncio.gather(self._timer, return_exceptions=True)
        # A late tool notification during this final POST must wait for client
        # cleanup too, just like notifications during a timer-driven POST.
        self._flushing = True
        try:
            await self._final_flush()
        finally:
            self._flushing = False
            self._closing = False
        again, self._again = self._again, None
        if again is not None:
            self._schedule(again)

    async def _final_flush(self) -> None:
        """Bounded final/late-status delivery; no idle client after hangup."""
        try:
            for attempt in range(FINAL_FLUSH_ATTEMPTS):
                if await self.flush() != "retry":
                    break
                if attempt < FINAL_FLUSH_ATTEMPTS - 1:
                    await asyncio.sleep(self._retry_seconds)
            else:
                logger.warning(
                    "Gave up posting the last transcript turns for call %s",
                    self._call_sid,
                )
        finally:
            if self._owns_client and self._client is not None:
                await self._client.aclose()
                self._client = None


# Lookups run as steps of the conversation itself (instead of a separate gptme
# subprocess), so they show up in the chat and use its workspace, model and
# tools. The step may run this many tools without a confirmation click.
LOOKUP_MAX_TOOL_CALLS = 25
# The same budgets (and env vars) as the subprocess lookup.
LOOKUP_TIMEOUT_SECONDS = {
    "fast": float(_FAST_MODE_BUDGET_SECONDS),
    "smart": float(_SMART_MODE_BUDGET_SECONDS),
}
LOOKUP_RESULT_MAX_CHARS = 4000
LOOKUP_CONNECT_SECONDS = 10.0
LOOKUP_BUSY_RETRY_SECONDS = 1.0
# How long to keep re-posting the caller's spoken turns before the lookup
# goes ahead anyway (their order in the chat is not worth the lookup).
LOOKUP_FLUSH_WAIT_SECONDS = 5.0
# An error and step end before any generation are ours (the step failed while
# preparing) unless a generation follows within this long; then they were the
# end of another reply.
LOOKUP_EARLY_ERROR_GRACE_SECONDS = 3.0
_STEP_DONE_EVENTS = frozenset({"step_complete", "interrupted"})
# How a reply that is not ours can end (an error ends it too).
_REPLY_DONE_EVENTS = _STEP_DONE_EVENTS | {"error"}
_LOOKUP_PREFIX = "[Voice call lookup] "
_LOOKUP_SUFFIX = (
    "\n\n(Asked by the voice assistant during the call: you are its lookup, "
    "so use your own tools directly. Answer briefly in plain text; the voice "
    "assistant reads your answer aloud.)"
)


# Reasoning blocks some models emit inline; never read aloud. A closed block
# is stripped wherever it is. An unclosed one counts as reasoning running to
# the end only when its tag opens the message alone on its line, as gptme
# emits it (a cut-off reasoning turn). An answer that merely mentions the tag,
# even as its first word, keeps everything after it. Closed blocks go first so
# that a cut-off block after one still sits at the start of the message.
_THINK_CLOSED_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL)
_THINK_UNCLOSED_RE = re.compile(
    r"\A\s*<think(?:ing)?>[ \t]*(?:\r?\n|\Z)(?!.*</think(?:ing)?>).*",
    re.DOTALL,
)


class _LookupFailed(Exception):
    pass


class _EventPump:
    """Reads an event stream in a background task.

    Waiting on it with a timeout is then safe: a timed-out wait on the stream
    itself would cancel its pending read and so close it.
    """

    def __init__(self, events: AsyncIterator[dict[str, Any]]) -> None:
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._task = asyncio.create_task(self._pump(events))

    async def _pump(self, events: AsyncIterator[dict[str, Any]]) -> None:
        try:
            async for event in events:
                self._queue.put_nowait(event)
        finally:
            self._queue.put_nowait(None)

    def __aiter__(self) -> _EventPump:
        return self

    async def __anext__(self) -> dict[str, Any]:
        event = await self._queue.get()
        if event is None:
            self._queue.put_nowait(None)  # stays closed
            raise StopAsyncIteration
        return event

    async def aclose(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


class _StepState:
    """Whether our step may be running, so an error path must interrupt it.

    True only from sending a step request until the server answered it with
    a refusal: a request that got no answer may have started the step, while
    a 409 or an error status means it did not, and interrupting then would
    stop another client's reply instead.
    """

    maybe_started = False


class _ChatBusy(_LookupFailed):
    """Another reply kept the chat busy until the deadline; no step started."""

    def __init__(self) -> None:
        super().__init__("the chat stayed busy with another reply, so no lookup ran")


class ConversationLookup:
    """Run a voice lookup as a step of the call's conversation.

    Appends the request as a user message, takes a step with a tool budget,
    waits on the conversation's event stream for the step to finish, and
    returns the last assistant reply. Cancellation and timeouts interrupt the
    step. Callable with the signature of ``GptmeToolBridge._execute``.
    """

    def __init__(
        self,
        *,
        server_url: str,
        api_key: str,
        conversation_id: str,
        before_lookup: Callable[[], Awaitable[object]] | None = None,
        client: httpx.AsyncClient | None = None,
        timeouts: Mapping[str, float] | None = None,
        retain_session: bool = False,
    ) -> None:
        self._server_url = server_url
        self._conversation_id = conversation_id
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._before_lookup = before_lookup
        self._client = client
        self._timeouts = dict(timeouts or LOOKUP_TIMEOUT_SECONDS)
        # Opt-in: reconnect with the last session_id instead of a fresh one.
        # Default stays a new in-memory session per lookup (shared history).
        self._retain_session = retain_session
        self.session_id: str | None = None
        self.session_replaced = False

    def _url(self, suffix: str = "") -> str:
        return _conversation_url(self._server_url, self._conversation_id, suffix)

    async def __call__(
        self,
        task: str,
        mode: str = "fast",
        on_started: Callable[[float], None] | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        on_completed: Callable[[int, float], None] | None = None,
    ) -> ToolResult:
        timeout = self._timeouts.get(mode, max(self._timeouts.values()))
        deadline = time.monotonic() + timeout
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, read=None)
        )
        session_id: str | None = None
        step = _StepState()
        event_params: dict[str, str] = {}
        if self._retain_session and self.session_id:
            event_params["session_id"] = self.session_id
        try:
            async with client.stream(
                "GET",
                self._url("/events"),
                headers=self._headers,
                params=event_params or None,
            ) as resp:
                resp.raise_for_status()
                events = _EventPump(_sse_events(resp.aiter_lines()))
                try:
                    connected = await _next_event_of(
                        events, {"connected"}, time.monotonic() + LOOKUP_CONNECT_SECONDS
                    )
                    session_id = str(connected.get("session_id") or "")
                    if not session_id:
                        raise _LookupFailed("the server sent no session id")
                    if self._retain_session:
                        previous = self.session_id
                        self.session_replaced = bool(
                            previous and previous != session_id
                        )
                        self.session_id = session_id
                    if connected.get("generating"):
                        # Let a running text reply finish before adding to the chat.
                        await _next_event_of(events, _REPLY_DONE_EVENTS, deadline)
                    if self._before_lookup is not None:
                        # Post the caller's pending spoken turns first, so the
                        # chat reads question, lookup, answer. "retry" (busy,
                        # or a transient error) is tried again for a while;
                        # then the lookup goes ahead, and a real outage shows
                        # up as its own request failing.
                        flush_until = min(
                            deadline, time.monotonic() + LOOKUP_FLUSH_WAIT_SECONDS
                        )
                        while (
                            await self._before_lookup() == "retry"
                            and time.monotonic() + LOOKUP_BUSY_RETRY_SECONDS
                            < flush_until
                        ):
                            await asyncio.sleep(LOOKUP_BUSY_RETRY_SECONDS)
                    request = _LOOKUP_PREFIX + task + _LOOKUP_SUFFIX
                    appended = await self._post(
                        "", {"role": "user", "content": request}
                    )
                    appended.raise_for_status()
                    # Events carry no session or step id. The stream is
                    # ordered, so nothing before our own request is ours.
                    await _until_own_request(events, request, deadline)
                    await self._start_step(session_id, events, deadline, step)
                    if on_started:
                        on_started(time.monotonic())
                    answer = await self._await_answer(events, deadline, on_progress)
                    step.maybe_started = False
                finally:
                    await events.aclose()
        except asyncio.CancelledError:
            if step.maybe_started and session_id:
                await asyncio.shield(self._interrupt(session_id))
            raise
        except asyncio.TimeoutError:
            if step.maybe_started and session_id:
                await self._interrupt(session_id)
            if on_completed:
                on_completed(124, time.monotonic())  # as a timed-out subprocess
            return ToolResult(
                success=False,
                output="",
                error=f"the lookup in the chat did not finish within {timeout:.0f} s",
            )
        except (httpx.HTTPError, _LookupFailed, ValueError) as exc:
            if step.maybe_started and session_id:
                await self._interrupt(session_id)
            logger.warning("Conversation lookup failed: %s", exc)
            return ToolResult(success=False, output="", error=str(exc) or "failed")
        finally:
            if self._client is None:
                await client.aclose()
        if not answer:
            return ToolResult(
                success=False, output="", error="the chat agent gave no answer"
            )
        if on_completed:
            on_completed(0, time.monotonic())
        if len(answer) > LOOKUP_RESULT_MAX_CHARS:
            answer = answer[:LOOKUP_RESULT_MAX_CHARS].rstrip() + " [...]"
        return ToolResult(success=True, output=answer)

    async def _post(self, suffix: str, payload: dict[str, Any]) -> httpx.Response:
        client = self._client or httpx.AsyncClient(timeout=10)
        try:
            return await client.post(
                self._url(suffix), json=payload, headers=self._headers
            )
        finally:
            if self._client is None:
                await client.aclose()

    async def _start_step(
        self, session_id: str, events: _EventPump, deadline: float, step: _StepState
    ) -> None:
        payload = {"session_id": session_id, "auto_confirm": LOOKUP_MAX_TOOL_CALLS}
        while True:
            step.maybe_started = True
            try:
                resp = await self._post("/step", payload)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                step.maybe_started = False  # the request never reached it
                raise
            if resp.status_code != 200:
                step.maybe_started = False  # refused: nothing of ours runs
            if resp.status_code != 409:
                resp.raise_for_status()
                return
            # Another reply (or a command) is running. Read up to its end, so
            # its events are not taken for ours, then try again; a command
            # sends no step events, so retry after a while regardless.
            if time.monotonic() + LOOKUP_BUSY_RETRY_SECONDS > deadline:
                raise _ChatBusy
            try:
                await _next_event_of(
                    events,
                    _REPLY_DONE_EVENTS,
                    time.monotonic() + LOOKUP_BUSY_RETRY_SECONDS,
                )
            except asyncio.TimeoutError:
                pass

    async def _await_answer(
        self,
        events: AsyncIterator[dict[str, Any]],
        deadline: float,
        on_progress: Callable[[str, float], None] | None,
    ) -> str:
        answer = ""
        # Only messages the step generates count; anything added before it
        # started (our request, a voice turn) is not the answer.
        generating = False
        # step_complete ends each generation. When a generation called tools,
        # the server runs them and starts a continuation, so the lookup is
        # done only after a generation that called none.
        ran_tools = False
        # An error, then a step end, before our generation: our step failing
        # while preparing, or the end of another reply (no step ids to tell).
        early_error: str | None = None
        early_end: float | None = None
        kinds = {
            "generation_started",
            "message_added",
            "error",
            "tool_pending",
            *_STEP_DONE_EVENTS,
        }
        while True:
            wait_until = deadline
            if early_end is not None:
                wait_until = min(deadline, early_end + LOOKUP_EARLY_ERROR_GRACE_SECONDS)
            try:
                event = await _next_event_of(events, kinds, wait_until)
            except asyncio.TimeoutError:
                if early_error is not None and time.monotonic() < deadline:
                    # No generation followed: it was our step that failed.
                    raise _LookupFailed(early_error) from None
                raise
            kind = event.get("type")
            if kind == "generation_started":
                # Only the final generation's text answers: an earlier one's
                # "Let me check" is not the result.
                generating = True
                ran_tools = False
                answer = ""
                early_error = early_end = None
            elif kind == "message_added":
                message = event.get("message")
                if not generating or not isinstance(message, dict):
                    continue
                content = str(message.get("content") or "")
                content = _THINK_UNCLOSED_RE.sub("", _THINK_CLOSED_RE.sub("", content))
                content = content.strip()
                if message.get("role") == "assistant" and content:
                    answer = content
                if content and on_progress:
                    on_progress(content.splitlines()[0][:200], time.monotonic())
            elif not generating:
                # Not our generation (yet): another reply that started before
                # our step, or our step failing before it generates.
                if kind == "error":
                    early_error = str(event.get("error") or "the step failed")
                elif kind in _STEP_DONE_EVENTS and early_error is not None:
                    early_end = time.monotonic()
                continue
            elif kind == "error":
                raise _LookupFailed(str(event.get("error") or "the step failed"))
            elif kind == "tool_pending":
                # Every tool is announced; one left for a click means the
                # budget is used up, or the tool always needs confirmation.
                if event.get("auto_confirm") is False:
                    raise _LookupFailed(
                        "the lookup reached a tool call that needs a confirmation "
                        f"click in the chat (or used all {LOOKUP_MAX_TOOL_CALLS} "
                        "tool calls it may run unconfirmed)"
                    )
                ran_tools = True
            elif kind == "step_complete" and ran_tools:
                continue
            elif kind == "interrupted":
                # Superseded (e.g. the user typed), not finished: partial
                # text is not the answer.
                raise _LookupFailed("the lookup step was interrupted")
            else:
                return answer

    async def _interrupt(self, session_id: str) -> None:
        try:
            await self._post("/interrupt", {"session_id": session_id})
        except httpx.HTTPError as exc:
            logger.warning("Could not interrupt the lookup step: %s", exc)


async def _sse_events(lines: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
    """JSON events from an SSE stream; an event's data may span several lines."""
    data: list[str] = []
    async for line in lines:
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
            continue
        if line.strip() or not data:  # event:/id:/comment lines, or no data
            continue
        try:
            event = json.loads("\n".join(data))
        except json.JSONDecodeError:
            continue
        finally:
            data.clear()
        if isinstance(event, dict):
            yield event


async def _until_own_request(
    events: AsyncIterator[dict[str, Any]], request: str, deadline: float
) -> None:
    """Read up to the ``message_added`` of the request we appended."""
    while True:
        event = await _next_event_of(events, {"message_added"}, deadline)
        message = event.get("message")
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and str(message.get("content") or "").strip() == request.strip()
        ):
            return


async def _next_within(
    events: AsyncIterator[dict[str, Any]], timeout: float
) -> dict[str, Any]:
    """The next event, or TimeoutError after *timeout* seconds.

    Not ``asyncio.wait_for``: on Python 3.10/3.11 it returns the result
    instead of raising when a cancel lands in the same loop pass as the
    event, so a cancelled lookup ran on to its full budget.
    """
    read = asyncio.ensure_future(events.__anext__())
    try:
        done, _ = await asyncio.wait({read}, timeout=timeout)
    except asyncio.CancelledError:
        read.cancel()
        raise
    if not done:
        if read.cancel():
            raise asyncio.TimeoutError
        # It finished just as the timeout fired: keep the event.
    return read.result()


async def _next_event_of(
    events: AsyncIterator[dict[str, Any]], kinds: Set[str], deadline: float
) -> dict[str, Any]:
    """The next event whose type is in *kinds*; TimeoutError past *deadline*."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError
        try:
            event = await _next_within(events, remaining)
        except StopAsyncIteration:
            raise _LookupFailed("the event stream closed") from None
        if event.get("type") in kinds:
            return event
