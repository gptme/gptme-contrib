"""Gateway mode: one gptme-voice process serving browser calls for many instances.

gptme-cloud runs gptme-voice as a shared ``voice-gateway`` next to its
instances (design: gptme-cloud ``docs/REALTIME_VOICE_GATEWAY.md``). The browser
opens ``/voice?ticket=<code>``. The gateway trades the single-use ticket at the
configured redeem endpoint for the call's instance URL, a conversation-bound
instance token and the conversation id. Nothing about the call comes from the
browser's query string.

Enabled by ``GPTME_VOICE_GATEWAY_REDEEM_URL`` plus ``GPTME_VOICE_GATEWAY_TOKEN``
(the service token the redeem endpoint expects).

One process serves many tenants, so a gateway call uses none of this process's
own state: no workspace prompt, digest, call history, resume or handoff, no
local lookups, body or search tools, and no call record. Lookups run as steps of
the bound conversation, on the instance.
"""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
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


class TicketRejected(Exception):
    """The ticket could not be redeemed; the call must not start."""


@dataclass(frozen=True)
class GatewayCall:
    """What a redeemed ticket grants: one conversation on one instance."""

    server_url: str
    token: str
    conversation_id: str

    def __repr__(self) -> str:  # never log the token
        return (
            f"GatewayCall(server_url={self.server_url!r}, "
            f"conversation_id={self.conversation_id!r})"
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
    client: httpx.AsyncClient | None = None,
) -> GatewayCall:
    """Trade a single-use *ticket* for the call's instance credentials.

    Expects ``{"instanceUrl", "instanceToken", "conversationId"}``. Raises
    :class:`TicketRejected` on any failure: there is no fallback.
    """
    if not ticket:
        raise TicketRejected("no ticket")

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
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TicketRejected(f"redeem failed: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise TicketRejected("redeem response is not an object")

    server_url = _required_str(data, "instanceUrl")
    scheme = urllib.parse.urlsplit(server_url).scheme
    if scheme not in ("http", "https"):
        raise TicketRejected("instanceUrl is not http(s)")
    return GatewayCall(
        server_url=server_url,
        token=_required_str(data, "instanceToken"),
        conversation_id=_required_str(data, "conversationId"),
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
