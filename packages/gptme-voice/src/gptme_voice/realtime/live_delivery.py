"""Client side of delivering a scheduled request into a call already in progress.

A scheduler that is about to dial someone first asks the voice server whether
that person is on a live call. If so, the request is spoken there and the phone
does not ring. Standard library only: schedulers load this file without
installing gptme-voice (as with ``planned_calls``).
"""

import hashlib
import hmac
import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Callable

logger = logging.getLogger(__name__)

DELIVER_PATH = "/calls/deliver"
SIGNATURE_HEADER = "X-Voice-Signature"
SIGNATURE_TTL_SECONDS = 60
# Generous: a refused request means ringing someone who is on a call.
MAX_BODY_BYTES = 100_000
POLL_SECONDS = 5.0
_VERSION = "v1"
# A server restart ends its calls, but a short outage must not cause a second call.
# The live call is hosted by this server, so one that stays unreachable has ended it.
_MAX_CONSECUTIVE_ERRORS = 12
# Tries while no live call was seen and an answer may only have been lost.
_MAX_UNSEEN_TRIES = 3


def _digest(auth_token: str, issued_at: int, body: bytes) -> str:
    # Purpose-bound key: a stream token can never pass as a delivery signature.
    key = hmac.new(
        auth_token.encode(), b"gptme-voice-live-delivery", hashlib.sha256
    ).digest()
    message = f"{_VERSION}.{issued_at}.".encode() + body
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign_body(body: bytes, auth_token: str, *, now: float | None = None) -> str:
    issued_at = int(time.time() if now is None else now)
    return f"{_VERSION}.{issued_at}.{_digest(auth_token, issued_at, body)}"


def verify_body(
    body: bytes, signature: str | None, auth_token: str, *, now: float | None = None
) -> bool:
    parts = (signature or "").split(".")
    if len(parts) != 3 or parts[0] != _VERSION:
        return False
    if not (parts[1].isascii() and parts[1].isdigit() and len(parts[1]) <= 12):
        return False
    issued_at = int(parts[1])
    if abs((time.time() if now is None else now) - issued_at) > SIGNATURE_TTL_SECONDS:
        return False
    return hmac.compare_digest(
        _digest(auth_token, issued_at, body).encode(), parts[2].encode()
    )


def _post(base_url: str, auth_token: str, body: bytes) -> str:
    request = urllib.request.Request(
        base_url.rstrip("/") + DELIVER_PATH,
        data=body,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign_body(body, auth_token),
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return str(json.loads(response.read())["status"])


def _may_have_arrived(exc: Exception) -> bool:
    """Whether the server may have processed a request whose answer was lost."""
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, Exception) else exc
    return isinstance(
        exc,
        http.client.HTTPException
        | TimeoutError
        | ConnectionResetError
        | ConnectionAbortedError
        | BrokenPipeError,
    )


def deliver_into_live_call(
    base_url: str,
    auth_token: str,
    *,
    request_id: str,
    caller: str,
    purpose: str,
    text: str,
    notes: str = "",
    wait_seconds: float = 5400.0,
    post: Callable[[str, str, bytes], str] = _post,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Deliver the request into the person's live call and wait for the outcome.

    Returns:
        ``delivered``: it was spoken on a live call; do not dial.
        ``no_live_call``: nobody received it (no call, or the call ended first);
        the caller of this function should place the outbound call.
        ``unconfirmed``: that person is still on the call after ``wait_seconds``
        and the request has not been seen spoken. Dialing would ring them mid-call.

    Repeating the request is safe: the server keys it on ``request_id``.
    """
    body = json.dumps(
        {
            "request_id": request_id,
            "caller": caller,
            "purpose": purpose,
            "text": text,
            "notes": notes,
        },
        ensure_ascii=False,
    ).encode()
    deadline = clock() + wait_seconds
    seen_live = False
    absent = errors = 0
    while True:
        try:
            status = post(base_url, auth_token, body)
            errors = 0
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code != 404:
                # Still dialed below, but a bad request or clock must be visible.
                logger.warning("Voice server refused request %s: %s", request_id, exc)
            # Includes HTTPError: a server without this route answers 404.
            errors += 1
            if not seen_live and _may_have_arrived(exc) and errors < _MAX_UNSEEN_TRIES:
                # The server may have taken the request and lost the answer:
                # ask again (it is keyed on ``request_id``) before dialing.
                sleep(POLL_SECONDS)
                continue
            if not seen_live or errors >= _MAX_CONSECUTIVE_ERRORS:
                return "no_live_call"
            status = "error"
        if status == "delivered":
            return status
        if status == "no_live_call":
            absent += 1
            # The media stream of a live call can drop and reconnect.
            if not seen_live or absent >= 2:
                return status
        elif status != "error":
            seen_live = True
            absent = 0
            # Only a call that has the request can use up the wait. "busy" (starting,
            # ending, may reconnect) ends by itself; an absence or an outage is
            # settled by its own limit above.
            if status == "injected" and clock() >= deadline:
                return "unconfirmed"
        sleep(POLL_SECONDS)
