"""Gateway mode: one gptme-voice process serving browser calls for many instances.

gptme-cloud runs gptme-voice as a shared ``voice-gateway`` next to its
instances (design: gptme-cloud ``docs/REALTIME_VOICE_GATEWAY.md``). The browser
opens ``/voice?ticket=<code>``. The gateway trades the single-use ticket at the
configured redeem endpoint for the call's instance URL, a conversation-bound
instance token and the conversation id. Nothing about the call comes from the
browser's query string.

Enabled by ``GPTME_VOICE_GATEWAY_REDEEM_URL`` plus ``GPTME_VOICE_GATEWAY_TOKEN``
(the service token the redeem endpoint expects).

Billing: with ``GPTME_VOICE_GATEWAY_USAGE_URL`` set, every finished reply's
provider usage is POSTed there (see :class:`UsageReporter`), and the redeem
response must name the call (``callId``) the usage is billed to. The gateway
holds no billing credentials; the receiver prices and settles the usage.

Release: with ``GPTME_VOICE_GATEWAY_END_URL`` set (by default the ``/end``
sibling of a ``/usage`` URL), every call end or failed setup whose redeem may
have admitted the call posts ``{callId}`` there (see :func:`report_call_end`).
The call id is derived from the ticket before redeem
(:func:`call_id_for_ticket`), so the hold is released even when redeem's
response never arrives.

Reply budget: a gateway call cancels any reply whose output audio runs past
``GPTME_VOICE_GATEWAY_MAX_REPLY_MS`` (default 60 s), so one reply's cost has a
bound the credit hold can be sized against. xAI's realtime API has no per-reply
output cap, so the gateway enforces the bound itself rather than asking the
provider for one.

One process serves many tenants, so a gateway call uses none of this process's
own state: no workspace prompt, digest, call history, resume or handoff, no
local lookups, body or search tools, and no call record. Lookups run as steps of
the bound conversation, on the instance.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import urllib.parse
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# The instance counts each admitted request as activity (keep-awake). The
# design pairs this with a 180 s recency window in the instance reconciler.
HEARTBEAT_SECONDS = 30.0
REDEEM_TIMEOUT_SECONDS = 5.0
# The instance says the call may no longer touch the conversation.
_REVOKED_STATUSES = frozenset({401, 403, 404})

USAGE_TIMEOUT_SECONDS = 5.0
USAGE_ATTEMPTS = 3
# Replies in a row whose usage could not be reported before the call ends:
# a billing outage must not turn into free calls.
MAX_UNREPORTED_REPLIES = 3
# How long call teardown waits for the last replies' usage to be reported.
USAGE_FLUSH_SECONDS = 10.0
# Billing said no (balance or daily cap exhausted).
REASON_CREDITS = "credits_exhausted"
REASON_BILLING_UNAVAILABLE = "billing_unavailable"

END_TIMEOUT_SECONDS = 5.0
# The hold an unreleased call leaves expires with the voice instance token
# (2 h); retrying the release past that buys nothing.
END_RETRY_SECONDS = 2 * 60 * 60.0
END_MAX_RETRY_DELAY = 60.0
# Release reports still retrying; held so the tasks are not garbage collected
# when the call that scheduled them is gone.
# Releases in flight, by call id. Capped: a redeem outage turns every
# unauthenticated ?ticket= connection into a retrying release, and the cap keeps
# that load bounded. Past it the release is dropped (its hold expires on its own).
MAX_PENDING_ENDS = 256
_pending_ends: dict[str, asyncio.Task[bool]] = {}


class TicketRejected(Exception):
    """The ticket could not be redeemed; the call must not start.

    *call_id* is set when the redeem request may have admitted the call (a
    timeout, a 408/429/5xx, or a 2xx whose body is unusable): the caller must
    then release it with :func:`report_call_end`. Other 4xx refuse admission.
    """

    def __init__(self, message: str, *, call_id: str | None = None) -> None:
        super().__init__(message)
        self.call_id = call_id


def call_id_for_ticket(ticket: str) -> str:
    """The id the call is billed and released under, known before redeem.

    Lowercase hex SHA-256 of the ticket's UTF-8 hex string (not its decoded
    bytes), as the redeem endpoint stores it.
    """
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class GatewayCall:
    """What a redeemed ticket grants: one conversation on one instance."""

    server_url: str
    token: str
    conversation_id: str
    # Opaque id the usage reports are billed to; required with a usage URL.
    call_id: str | None = None

    def __repr__(self) -> str:  # never log the token
        return (
            f"GatewayCall(server_url={self.server_url!r}, "
            f"conversation_id={self.conversation_id!r}, call_id={self.call_id!r})"
        )


def _required_str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TicketRejected(f"redeem response has no {key}")
    return value.strip()


async def redeem_ticket(
    redeem_url: str,
    service_token: str,
    ticket: str,
    *,
    require_call_id: bool = False,
    client: httpx.AsyncClient | None = None,
) -> GatewayCall:
    """Trade a single-use *ticket* for the call's instance credentials.

    Expects ``{"instanceUrl", "instanceToken", "conversationId"}``, plus
    ``callId`` when *require_call_id* (usage reporting is on: a call nobody
    can be billed for must not start). A returned ``callId`` must equal
    :func:`call_id_for_ticket`; the call carries that id either way. Raises
    :class:`TicketRejected` on any failure: there is no fallback.
    """
    if not ticket:
        raise TicketRejected("no ticket")
    call_id = call_id_for_ticket(ticket)

    async def _post(c: httpx.AsyncClient) -> httpx.Response:
        return await c.post(
            redeem_url,
            json={"ticket": ticket},
            headers={"Authorization": f"Bearer {service_token}"},
        )

    try:
        if client is None:
            async with httpx.AsyncClient(timeout=REDEEM_TIMEOUT_SECONDS) as own:
                resp = await _post(own)
        else:
            resp = await _post(client)
        if 400 <= resp.status_code < 500 and resp.status_code not in (408, 429):
            # Refused (used, expired, unknown): nothing was admitted.
            raise TicketRejected(f"redeem refused: HTTP {resp.status_code}")
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TicketRejected(
            f"redeem failed: {type(exc).__name__}", call_id=call_id
        ) from exc
    try:
        return _parse_redeemed(data, call_id, require_call_id=require_call_id)
    except (TicketRejected, ValueError) as exc:
        # Redeem succeeded, so the call may hold credits: release it.
        raise TicketRejected(str(exc), call_id=call_id) from exc


def _parse_redeemed(
    data: object, call_id: str, *, require_call_id: bool
) -> GatewayCall:
    if not isinstance(data, dict):
        raise TicketRejected("redeem response is not an object")
    server_url = _required_str(data, "instanceUrl")
    scheme = urllib.parse.urlsplit(server_url).scheme
    if scheme not in ("http", "https"):
        raise TicketRejected("instanceUrl is not http(s)")
    # Optional without usage reporting, but a callId that is present must be
    # the derived id: a garbled one means the gateway holds a different id
    # than the release will name.
    if require_call_id or data.get("callId") is not None:
        if _required_str(data, "callId") != call_id:
            raise TicketRejected("redeem response callId does not match the ticket")
    return GatewayCall(
        server_url=server_url,
        token=_required_str(data, "instanceToken"),
        conversation_id=_required_str(data, "conversationId"),
        call_id=call_id,
    )


def end_url_for(end_url: str, usage_url: str) -> str:
    """The release endpoint: explicit, else the ``/end`` sibling of ``/usage``."""
    if end_url:
        return end_url
    parts = urllib.parse.urlsplit(usage_url)
    if parts.path.rstrip("/").endswith("/usage"):
        path = parts.path.rstrip("/")[: -len("usage")] + "end"
        return urllib.parse.urlunsplit(parts._replace(path=path))
    return ""


async def report_call_end(
    url: str,
    service_token: str,
    call_id: str,
    *,
    client: httpx.AsyncClient | None = None,
    retry_delay: float = 1.0,
    retry_for: float = END_RETRY_SECONDS,
) -> bool:
    """POST ``{callId}`` to the release endpoint until it answers 2xx.

    Idempotent on the receiver, and a 2xx is final: an end that beats the
    admission is recorded and refuses it. 5xx, 429 and transport errors are
    retried with backoff for up to *retry_for* seconds; any other answer is
    final. Returns whether the release was confirmed.
    """
    headers = {"Authorization": f"Bearer {service_token}"}
    loop = asyncio.get_running_loop()
    give_up_at = loop.time() + retry_for
    delay = retry_delay

    async def _attempt(c: httpx.AsyncClient) -> bool | None:
        try:
            resp = await c.post(url, json={"callId": call_id}, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Gateway call end report failed: %s", type(exc).__name__)
            return None
        if resp.is_success:
            return True
        if resp.status_code >= 500 or resp.status_code == 429:
            logger.warning("Gateway call end report: HTTP %d", resp.status_code)
            return None
        logger.error(
            "Gateway call end for %s refused (HTTP %d); its hold stays until it "
            "expires",
            call_id,
            resp.status_code,
        )
        return False

    async def _loop(c: httpx.AsyncClient) -> bool:
        nonlocal delay
        while True:
            result = await _attempt(c)
            if result is not None:
                return result
            # >=, not >: uvloop's clock stands still within a tick, so with a zero
            # delay a closed window would otherwise allow more attempts.
            if loop.time() + delay >= give_up_at:
                logger.error(
                    "Gateway call end for %s unconfirmed after retrying; its hold "
                    "stays until it expires",
                    call_id,
                )
                return False
            await asyncio.sleep(delay)
            delay = min(delay * 2, END_MAX_RETRY_DELAY)

    if client is None:
        async with httpx.AsyncClient(timeout=END_TIMEOUT_SECONDS) as own:
            return await _loop(own)
    return await _loop(client)


def schedule_call_end(url: str, service_token: str, call_id: str) -> None:
    """Release *call_id* in the background; the task outlives the call."""
    if call_id in _pending_ends:
        return
    if len(_pending_ends) >= MAX_PENDING_ENDS:
        logger.error(
            "Gateway call end for %s dropped: %d releases already pending; its "
            "hold stays until it expires",
            call_id,
            len(_pending_ends),
        )
        return
    task = asyncio.create_task(report_call_end(url, service_token, call_id))
    _pending_ends[call_id] = task
    task.add_done_callback(
        lambda t: _pending_ends.pop(call_id, None)
        if _pending_ends.get(call_id) is t
        else None
    )


async def heartbeat(
    call: GatewayCall,
    on_revoked: Callable[[], Awaitable[None]],
    *,
    interval: float = HEARTBEAT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Read the bound conversation every *interval* seconds while the call runs.

    Keeps the instance awake through silence. A 401/403/404 means access was
    revoked (membership, subscription, deleted conversation): *on_revoked* ends
    the call. Other failures are transient (the instance may be restarting)
    and the loop keeps going. Run as a task and cancel it when the call ends.
    """
    url = (
        f"{call.server_url.rstrip('/')}/api/v2/conversations/"
        f"{urllib.parse.quote(call.conversation_id, safe='')}"
    )
    headers = {"Authorization": f"Bearer {call.token}"}

    async def _loop(c: httpx.AsyncClient) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                resp = await c.get(url, headers=headers)
            except httpx.HTTPError as exc:
                logger.warning("Gateway heartbeat failed: %s", type(exc).__name__)
                continue
            if resp.status_code in _REVOKED_STATUSES:
                logger.info(
                    "Gateway heartbeat: instance answered %d, ending the call",
                    resp.status_code,
                )
                await on_revoked()
                return

    if client is None:
        async with httpx.AsyncClient(timeout=REDEEM_TIMEOUT_SECONDS) as own:
            await _loop(own)
    else:
        await _loop(client)


def _count(details: object, key: str) -> int:
    value = details.get(key) if isinstance(details, dict) else None
    # bool is an int subclass; a provider sending true is not a token count.
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def usage_counts(usage: dict[str, Any]) -> dict[str, int]:
    """Token counts from a realtime ``response.done`` usage object.

    Audio and text are priced differently, so they are reported separately;
    providers that only send totals still report ``input_tokens`` and
    ``output_tokens``. Missing or malformed fields count as 0.
    """
    inp = usage.get("input_token_details")
    out = usage.get("output_token_details")
    return {
        "input_tokens": _count(usage, "input_tokens"),
        "output_tokens": _count(usage, "output_tokens"),
        "input_text_tokens": _count(inp, "text_tokens"),
        "input_audio_tokens": _count(inp, "audio_tokens"),
        "input_cached_tokens": _count(inp, "cached_tokens"),
        "output_text_tokens": _count(out, "text_tokens"),
        "output_audio_tokens": _count(out, "audio_tokens"),
    }


class UsageReporter:
    """Report each finished reply's provider usage, in order, off the audio path.

    POSTs ``{callId, conversationId, provider, model, responseId, status,
    usage}`` to *url* with the service token. ``responseId`` is stable across
    retries, so the receiver can deduplicate. The receiver answers 402, or
    2xx with ``{"continue": false}``, when the call must stop (balance or
    daily cap exhausted): *on_end* is called with :data:`REASON_CREDITS`.
    Overrun is bounded by the reply already given, as for chat. If
    :data:`MAX_UNREPORTED_REPLIES` replies in a row cannot be reported,
    *on_end* is called with :data:`REASON_BILLING_UNAVAILABLE`.
    *on_end* is called at most once.
    """

    def __init__(
        self,
        url: str,
        service_token: str,
        call: GatewayCall,
        *,
        provider: str,
        model: str | None,
        on_end: Callable[[str], Awaitable[None]],
        client: httpx.AsyncClient | None = None,
        retry_delay: float = 1.0,
    ) -> None:
        self._url = url
        self._headers = {"Authorization": f"Bearer {service_token}"}
        self._call = call
        self._provider = provider
        self._model = model
        self._on_end = on_end
        self._client = client
        self._retry_delay = retry_delay
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._ended = False
        self._unreported = 0

    def report(self, response: dict[str, Any]) -> None:
        """Queue a finished response's usage (``on_response_usage`` callback)."""
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return
        response_id = response.get("id")
        self._queue.put_nowait(
            {
                "callId": self._call.call_id,
                "conversationId": self._call.conversation_id,
                "provider": self._provider,
                "model": self._model,
                "responseId": (
                    response_id
                    if isinstance(response_id, str) and response_id
                    else f"gw-{uuid.uuid4().hex}"
                ),
                "status": response.get("status"),
                "usage": usage_counts(usage),
            }
        )
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def aclose(self, timeout: float = USAGE_FLUSH_SECONDS) -> None:
        """Report what is queued (bounded by *timeout*), then stop."""
        if self._task is None:
            return
        self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout)
        except asyncio.TimeoutError:
            logger.error(
                "Gateway usage: reports for call %s still unsent after %.0f s; "
                "dropping them",
                self._call.call_id,
                timeout,
            )
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        if self._client is None:
            async with httpx.AsyncClient(timeout=USAGE_TIMEOUT_SECONDS) as own:
                await self._drain(own)
        else:
            await self._drain(self._client)

    async def _drain(self, client: httpx.AsyncClient) -> None:
        while True:
            payload = await self._queue.get()
            if payload is None:
                return
            verdict = await self._post(client, payload)
            if verdict is None:
                self._unreported += 1
                if self._unreported >= MAX_UNREPORTED_REPLIES:
                    await self._end(REASON_BILLING_UNAVAILABLE)
            else:
                self._unreported = 0
                if not verdict:
                    await self._end(REASON_CREDITS)

    async def _end(self, reason: str) -> None:
        if self._ended:
            return
        self._ended = True
        logger.info("Gateway usage: ending call %s (%s)", self._call.call_id, reason)
        await self._on_end(reason)

    async def _post(
        self, client: httpx.AsyncClient, payload: dict[str, Any]
    ) -> bool | None:
        """True: carry on. False: stop the call. None: could not report."""
        for attempt in range(USAGE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self._retry_delay * 2 ** (attempt - 1))
            try:
                resp = await client.post(self._url, json=payload, headers=self._headers)
            except httpx.HTTPError as exc:
                logger.warning("Gateway usage report failed: %s", type(exc).__name__)
                continue
            if resp.status_code == 402:
                return False
            if resp.is_success:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                return not (isinstance(data, dict) and data.get("continue") is False)
            if resp.status_code < 500 and resp.status_code != 429:
                # Not transient: retrying the same report cannot succeed.
                logger.error("Gateway usage report rejected: %d", resp.status_code)
                return None
            logger.warning("Gateway usage report failed: %d", resp.status_code)
        return None


# Longest reply a gateway call may stream before it is cancelled. The credit
# hold is sized against what one reply can bill, and xAI's realtime API has no
# per-reply output cap, so the gateway enforces this bound itself.
DEFAULT_MAX_REPLY_MS = 60_000
_BYTES_PER_SAMPLE = {"pcm16": 2, "g711_ulaw": 1, "g711_alaw": 1}


def max_reply_ms(raw: str | None) -> int:
    """``GPTME_VOICE_GATEWAY_MAX_REPLY_MS``; unset or invalid -> the default."""
    try:
        value = int(raw or "")
    except ValueError:
        return DEFAULT_MAX_REPLY_MS
    return value if value > 0 else DEFAULT_MAX_REPLY_MS


# Per-response token caps a gateway call asks OpenAI to enforce (xAI has
# neither field). The audio budget above bounds output audio only; these bound
# output text (reasoning, tool arguments) and the re-sent input context, which
# dominates one reply's worst-case cost.
DEFAULT_MAX_OUTPUT_TOKENS = 4096
DEFAULT_MAX_INPUT_TOKENS = 32_000
# OpenAI Realtime accepts session.max_output_tokens only in 1..4096 (or "inf");
# a larger value makes session.update fail and every gateway call hang up.
PROVIDER_MAX_OUTPUT_TOKENS = 4096


def positive_int(raw: str | None, default: int, maximum: int | None = None) -> int:
    """A positive integer from env; unset or invalid -> ``default``.

    A value above ``maximum`` is clamped to it, so an operator raising a cap
    past what the provider accepts cannot break session setup.
    """
    try:
        value = int(raw or "")
    except ValueError:
        return default
    if value <= 0:
        return default
    return min(value, maximum) if maximum is not None else value


def apply_token_caps(session_cfg: Any, server: Any) -> None:
    """Set the gateway's per-response token caps on a session config.

    Shared by the call path and the preflight probe, so the probe sends the
    same ``session.update`` fields a gateway call will.
    """
    session_cfg.max_output_tokens = server.gateway_max_output_tokens
    session_cfg.input_token_limit = server.gateway_max_input_tokens


def reply_audio_byte_budget(max_ms: int, output_format: str, sample_rate: int) -> int:
    """Output audio bytes that ``max_ms`` of reply audio occupies.

    Unknown formats use the smallest supported sample width (1 byte), so
    a one-byte format cannot receive the larger PCM16 byte ceiling.
    """
    per_sample = _BYTES_PER_SAMPLE.get(output_format, 1)
    return max_ms * sample_rate * per_sample // 1000
