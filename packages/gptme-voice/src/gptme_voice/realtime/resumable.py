"""Rejoining a gateway call after a short browser disconnect.

A gateway call's provider session outlives its websocket for a grace period,
so a browser that lost its connection can carry on the same call. The call runs
against a :class:`ResumableSocket`, which looks like the websocket it wraps; a
rejoining browser's websocket is swapped in underneath.

Protocol: the browser opts in with ``?resumable=1`` next to its ticket and gets
``resume_token`` and ``resume_grace_seconds`` in its ``ready`` message. After a
drop it opens ``/voice?resume=<token>`` and gets a new ``ready`` with
``"resumed": true`` and the next token. A refused token closes the websocket
with 1008. Opting in is needed because a browser's ``close()`` without a code
and a lost connection look the same here (uvicorn reports 1005 for both): a
resumable browser ends its call by closing with 1000.

The token is the rejoin's only credential. It names exactly one call, works
once, and dies with the call. One exception: until the browser has sent
something over the websocket a token brought it back on, the server cannot know
whether the ``ready`` with the next token arrived, so the token it was opened
with is honoured once more until then. A browser whose ``ready`` was lost is not
locked out of its own call, even while the server has yet to notice the
dead connection. It lives in this process's memory only: a gateway
restart drops the provider session too.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any

from starlette.websockets import WebSocketDisconnect

logger = logging.getLogger(__name__)

RESUME_GRACE_SECONDS = 30.0
# The browser hung up (1000), navigated away (1001), or this server is shutting
# down (1012). Anything else may be a lost connection.
_FINAL_CLOSE_CODES = frozenset({1000, 1001, 1012})
_DISCONNECT: dict[str, Any] = {"type": "websocket.disconnect", "code": 1000}


class _Link:
    """One browser websocket, until the call lets go of it."""

    def __init__(self, websocket: Any, rejoined_with: str | None = None) -> None:
        self.websocket = websocket
        # The token this link was rejoined with, until the browser shows it is
        # here (and so got the ``ready`` with the next one) by sending anything.
        self.unconfirmed_token = rejoined_with
        self.released: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def release(self) -> None:
        if not self.released.done():
            self.released.set_result(None)


class ResumableSocket:
    """A call's websocket, replaceable while the call goes on.

    Implements what a call uses (``send_text``, ``send_bytes``, ``receive``,
    ``close``). Output sent while no browser is connected is dropped: it is
    live audio and status, stale by the time anyone rejoins.
    """

    def __init__(
        self,
        websocket: Any,
        registry: dict[str, ResumableSocket],
        grace_seconds: float | None = None,
    ) -> None:
        self.grace_seconds = (
            RESUME_GRACE_SECONDS if grace_seconds is None else grace_seconds
        )
        self._registry = registry
        self._token: str | None = None
        self._fallback: str | None = None
        # Fallbacks a browser retired by sending over the link they rejoined:
        # it holds the next token, so these must never be honoured again.
        self._confirmed: set[str] = set()
        self._rejoin_generation = 0
        self._link: _Link | None = _Link(websocket)
        loop = asyncio.get_running_loop()
        self._ended: asyncio.Future[Any] = loop.create_future()
        self._rejoined = asyncio.Event()
        self._deadline = 0.0
        self._closing: set[asyncio.Task[None]] = set()

    @property
    def ended(self) -> bool:
        return self._ended.done()

    def issue_token(self) -> str:
        """A fresh single-use token; any earlier one stops working."""
        self._drop_token()
        if self.ended:  # would stay registered with nothing left to drop it
            raise RuntimeError("the call has ended")
        self._token = secrets.token_urlsafe(32)
        self._registry[self._token] = self
        return self._token

    def reserve_rejoin(self) -> tuple[str | None, int]:
        """Consume aliases and identify this handshake before it yields.

        A browser can redeem the next token before its ready send returns.
        Only the newest reservation may attach or roll back token rotation.
        """
        current = self._token
        self._drop_token()
        self._rejoin_generation += 1
        return current, self._rejoin_generation

    def restore_rejoin(
        self, current: str | None, redeemed: str, generation: int
    ) -> None:
        """Roll back a failed handshake unless a newer one has taken over."""
        if self.ended or generation != self._rejoin_generation:
            return
        self._drop_token()
        self._token = current
        if current is not None:
            self._registry[current] = self
        # An attached browser may have confirmed its token while the retry
        # was accepting/sending. Do not revive its retired fallback then,
        # including when that link has since dropped too.
        if redeemed in self._confirmed:
            return
        if (
            self._link is None
            or self._link.unconfirmed_token == redeemed
            or redeemed == current
        ):
            self.keep_token(redeemed)

    def keep_token(self, token: str) -> None:
        """Honour an already redeemed *token* once more.

        For a rejoin whose ``ready`` may not have reached the browser: the
        browser still holds only *token*. Replaces any earlier kept token.
        """
        if self.ended:
            return
        if self._fallback is not None and self._fallback != token:
            self._registry.pop(self._fallback, None)
        self._fallback = token
        self._registry[token] = self

    def _drop_fallback(self, token: str) -> None:
        if self._fallback == token:
            self._registry.pop(token, None)
            self._fallback = None

    def _drop_token(self) -> None:
        for token in (self._token, self._fallback):
            if token is not None:
                self._registry.pop(token, None)
        self._token = self._fallback = None

    def end(self) -> None:
        """The call is over: no rejoin from here on. Idempotent."""
        self._drop_token()
        if not self._ended.done():
            self._ended.set_result(None)
        link, self._link = self._link, None
        if link is not None:
            link.release()

    def attach(
        self,
        websocket: Any,
        rejoined_with: str | None = None,
        *,
        generation: int | None = None,
    ) -> _Link | None:
        """Carry on over *websocket* unless ended or the handshake is stale.

        *rejoined_with* is the token it came back with: it stays redeemable
        until the browser sends something over *websocket*. When supplied,
        *generation* must still name the latest reserved handshake.

        Also takes over from a websocket that still looks connected: the
        browser notices a dead connection long before the server does.
        """
        if self.ended or (
            generation is not None and generation != self._rejoin_generation
        ):
            return None
        old, self._link = self._link, _Link(websocket, rejoined_with)
        if rejoined_with is not None:
            self.keep_token(rejoined_with)
        self._rejoined.set()
        if old is not None:
            old.release()
            task = asyncio.create_task(_close_quietly(old.websocket, 1000))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
        return self._link

    async def receive(self) -> dict[str, Any]:
        while not self.ended:
            link = self._link
            if link is None:
                if not await self._wait_for_rejoin():
                    self.end()
                continue
            message = await self._receive_from(link)
            if link is not self._link or message is None:
                continue  # superseded or ended: nothing from it counts any more
            if message.get("type") != "websocket.disconnect":
                if link.unconfirmed_token is not None:
                    self._confirmed.add(link.unconfirmed_token)
                    self._drop_fallback(link.unconfirmed_token)
                    link.unconfirmed_token = None
                return message
            if message.get("code") in _FINAL_CLOSE_CODES:
                self.end()
                return message
            self._link = None
            self._rejoined.clear()
            self._deadline = asyncio.get_running_loop().time() + self.grace_seconds
            link.release()
            logger.info(
                "Gateway call: browser lost (code %s), holding the call for %.0f s",
                message.get("code"),
                self.grace_seconds,
            )
        return dict(_DISCONNECT)

    async def _receive_from(self, link: _Link) -> dict[str, Any] | None:
        receiving: asyncio.Future[Any] = asyncio.ensure_future(link.websocket.receive())
        try:
            await asyncio.wait(
                {receiving, link.released, self._ended},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not receiving.done():
                return None
            message: dict[str, Any] = receiving.result()
            return message
        except (RuntimeError, WebSocketDisconnect):
            # Starlette: the websocket is already closed.
            return {"type": "websocket.disconnect", "code": 1006}
        finally:
            if not receiving.done():
                receiving.cancel()
                await asyncio.gather(receiving, return_exceptions=True)

    async def _wait_for_rejoin(self) -> bool:
        remaining = self._deadline - asyncio.get_running_loop().time()
        joining = asyncio.ensure_future(self._rejoined.wait())
        try:
            await asyncio.wait(
                {joining, self._ended},
                timeout=max(remaining, 0),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            joining.cancel()
        return self._link is not None

    async def send_text(self, message: str) -> None:
        link = self._link
        if link is not None:
            await self._send(link, link.websocket.send_text(message))

    async def send_bytes(self, data: bytes) -> None:
        link = self._link
        if link is not None:
            await self._send(link, link.websocket.send_bytes(data))

    @staticmethod
    async def _send(link: _Link, sending: Any) -> None:
        # A send into a dead connection can block on a full buffer until the
        # keepalive gives up; a rejoin must not wait for that.
        task: asyncio.Future[Any] = asyncio.ensure_future(sending)
        try:
            await asyncio.wait(
                {task, link.released}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if not task.done():
                task.cancel()
            results = await asyncio.gather(task, return_exceptions=True)
        if isinstance(results[0], Exception):
            # receive() reports the loss; output must not fail the call.
            logger.debug("Gateway call: send to a lost browser: %r", results[0])

    async def close(self, code: int = 1000) -> None:
        """End the call, also when no browser is connected."""
        link = self._link
        self._drop_token()
        if not self._ended.done():
            self._ended.set_result(None)
        if link is not None:
            await link.websocket.close(code=code)


async def _close_quietly(websocket: Any, code: int) -> None:
    try:
        await websocket.close(code=code)
    except Exception as exc:
        logger.debug("Closing a browser websocket failed: %r", exc)
