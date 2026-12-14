"""Transport-neutral wire models for gptme body nodes.

The protocol is intentionally small: one JSON object per framed transport
message. Body nodes and clients share these DTOs without importing either the
voice runtime or a body-specific driver.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

PROTOCOL_VERSION = "bob-body/0"


@dataclass(frozen=True)
class Handshake:
    """Authenticate a controller and negotiate one body-node session."""

    token: str
    controller_id: str
    protocol: str = PROTOCOL_VERSION
    type: Literal["handshake"] = "handshake"


@dataclass(frozen=True)
class Command:
    """A bounded, idempotent body goal."""

    command_id: str
    controller_id: str
    command: Literal["status", "move", "turn", "stop", "interact", "sensor_frame"]
    args: dict[str, Any] = field(default_factory=dict)
    ttl_ms: int = 2_000
    sent_at_ms: int = field(default_factory=lambda: int(time.time() * 1_000))
    type: Literal["command"] = "command"


def encode_message(message: Handshake | Command) -> bytes:
    """Encode one newline-framed protocol message."""
    # allow_nan=False: NaN/Infinity are not JSON, and a non-finite goal must be
    # refused here rather than framed for the body node.
    try:
        payload = json.dumps(asdict(message), separators=(",", ":"), allow_nan=False)
    except RecursionError as exc:
        # Deeply nested args overflow ``asdict``/``json``; keep the documented
        # ValueError contract instead of leaking RecursionError to callers.
        raise ValueError("body message is nested too deeply to encode") from exc
    return (payload + "\n").encode()


def _reject_constant(token: str) -> Any:
    raise ValueError(f"body-node response contains non-JSON constant {token}")


def _reject_non_finite(raw: str) -> float:
    """Reject a number literal that overflows to infinity (e.g. ``1e999``).

    ``1e999`` is valid JSON, so it reaches ``json`` as a float without going
    through ``parse_constant``; refusing it here keeps the non-finite guard
    from being bypassed by an overflowing literal.
    """
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"body-node response contains a non-finite number: {raw}")
    return value


def decode_message(line: bytes) -> dict[str, Any]:
    """Decode one response, rejecting non-object JSON and foreign protocols."""
    try:
        value = json.loads(
            line, parse_constant=_reject_constant, parse_float=_reject_non_finite
        )
    except RecursionError as exc:
        # A hostile or corrupt frame with ~100k nested ``[``/``{`` overflows the
        # parser; callers catch ValueError for malformed frames.
        raise ValueError("body-node response is nested too deeply") from exc
    if not isinstance(value, dict):
        raise ValueError("body-node response must be a JSON object")
    protocol = value.get("protocol")
    if protocol is not None and protocol != PROTOCOL_VERSION:
        raise ValueError(f"incompatible body protocol: {protocol}")
    return value


def require_handshake_ok(response: dict[str, Any]) -> None:
    """Reject anything that is not a compatible handshake_ok.

    ``bob-body/0`` authenticates the controller: the client sends the bearer
    token, and this check requires ``type=handshake_ok`` plus a protocol echo.
    It is not a mutual proof that the peer holds the token. A later protocol
    can add a challenge if body-to-controller authentication is required.
    """
    if response.get("type") != "handshake_ok":
        raise PermissionError(
            response.get("detail") or response.get("code", "body handshake rejected")
        )
    if response.get("protocol") != PROTOCOL_VERSION:
        raise ValueError(f"incompatible body protocol: {response.get('protocol')!r}")


def require_command_result(response: dict[str, Any], command_id: str) -> None:
    """Reject mismatched, delayed, or non-result command frames.

    Protocol version is gated at handshake_ok. Native body nodes omit
    ``protocol`` on ``command_result``; ``decode_message`` still rejects a
    foreign protocol when the field is present.
    """
    if response.get("type") != "command_result":
        raise ValueError(f"unexpected body response type: {response.get('type')!r}")
    if response.get("command_id") != command_id:
        raise ValueError("body response command_id does not match")


__all__ = [
    "PROTOCOL_VERSION",
    "Command",
    "Handshake",
    "decode_message",
    "encode_message",
    "require_command_result",
    "require_handshake_ok",
]
