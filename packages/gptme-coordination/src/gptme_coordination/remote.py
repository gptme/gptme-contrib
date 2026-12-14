"""Home-host claims over SSH: one agent, several machines, one claim authority.

Prototype for gptme/gptme-contrib#2797. Every claim mechanism in this package is
local to one SQLite file, so an agent running on two machines has no mutual
exclusion. This module keeps that file as the single authority: one machine is
the *home* for a namespace, and the others ask it over SSH, the same way
``gptmail agent receive`` delivers mail.

Two halves:

- :func:`serve_request` runs on the home host. It reads one JSON request,
  refuses keys outside the allowed namespaces, and does the compare-and-swap in
  the local DB through :class:`~gptme_coordination.work.WorkClaimManager`. It is
  meant to sit behind a forced command in ``authorized_keys``::

      command="gptme-coordination --db /path/to/coord.db claim-serve --expect-agent-prefix bob",restrict ssh-ed25519 AAAA...

- :func:`request` runs on any host. ``home="local"`` serves in-process; any
  other value is an SSH destination. An unreachable home **fails closed**: the
  caller gets ``unreachable`` and must not act, so a partition costs
  availability, never a double reply.

Fencing: a grant carries the row's ``epoch`` as ``fence``. ``complete`` and
``abandon`` must present the fence of the current grant, so a holder whose lease
expired and was taken over (a laptop that slept through its TTL) cannot
complete or release the new holder's claim. Fencing the *effect* itself (the
reply) still needs the effect's receiver to check the fence; that is out of
scope here.

Completed keys stay completed: a reply key that was answered once is never
granted again, unlike task keys, which this package lets an agent reclaim.
"""

from __future__ import annotations

import json
import math
import re
import socket
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gptme_coordination.db import CoordinationDB
from gptme_coordination.work import WorkClaim, WorkClaimManager

#: Namespaces the home serves by default: only ones that must be exclusive
#: across hosts (#2797 Q1). Anything else is refused, not silently served.
DEFAULT_ALLOWED_PREFIXES: tuple[str, ...] = ("agent-msg:reply:",)

#: One request is one small JSON object; refuse a stream. Sized for the
#: largest valid request: a 1024-character result of 4-byte UTF-8 characters
#: (4096 bytes) plus the key (512), agent (128) and JSON envelope. The client
#: sends raw UTF-8 (``ensure_ascii=False``), not 6-12 byte ``\uXXXX`` escapes.
MAX_REQUEST_BYTES = 8192

OPS = ("claim", "complete", "abandon", "status")

#: Exit codes for the CLI client. ``UNREACHABLE`` is distinct from a denial so
#: callers can tell "someone else holds it" from "nobody could say".
EXIT_GRANTED = 0
EXIT_DENIED = 1
EXIT_ERROR = 2
EXIT_UNREACHABLE = 3

_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$")
_KEY = re.compile(r"^[\x21-\x7e]{1,512}$")

#: TTL bounds in minutes. The floor is low enough for lease-expiry tests.
MIN_TTL_MINUTES = 0.05
MAX_TTL_MINUTES = 120.0

DEFAULT_SERVE_COMMAND = "gptme-coordination claim-serve"


class RequestError(ValueError):
    """A request the home refuses before touching the DB."""


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _view(claim: WorkClaim | None) -> dict[str, Any]:
    if claim is None:
        return {"status": "absent", "holder": None, "fence": None, "expires_at": None}
    return {
        "status": claim.status,
        "holder": claim.claimer,
        "fence": claim.epoch,
        "expires_at": _iso(claim.expires_at),
    }


def parse_request(
    raw: bytes | str,
    *,
    allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_PREFIXES,
    expected_agent_prefix: str | None = None,
) -> dict[str, Any]:
    """Validate one request. Raises :class:`RequestError` on anything off."""
    if isinstance(raw, str):
        raw = raw.encode()
    if len(raw) > MAX_REQUEST_BYTES:
        raise RequestError(f"request larger than {MAX_REQUEST_BYTES} bytes")
    try:
        req = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RequestError(f"request is not JSON: {exc}") from exc
    if not isinstance(req, dict):
        raise RequestError("request must be a JSON object")

    op, key, agent = req.get("op"), req.get("key"), req.get("agent")
    if op not in OPS:
        raise RequestError(f"op must be one of {OPS}")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise RequestError("key must be 1-512 printable non-space ASCII characters")
    if not any(key.startswith(p) for p in allowed_prefixes):
        raise RequestError(f"key {key!r} is outside the served namespaces")
    if not isinstance(agent, str) or not _AGENT.fullmatch(agent):
        raise RequestError("agent must be a plain token")
    if expected_agent_prefix is not None and not (
        agent == expected_agent_prefix or agent.startswith(expected_agent_prefix + "-")
    ):
        raise RequestError(f"agent {agent!r} is not bound to this key")

    ttl = req.get("ttl_minutes", 30)
    if isinstance(ttl, bool) or not isinstance(ttl, int | float):
        raise RequestError("ttl_minutes must be a number")
    try:
        ttl = float(ttl)
    except OverflowError as exc:
        raise RequestError("ttl_minutes is too large") from exc
    if not math.isfinite(ttl):
        raise RequestError("ttl_minutes must be finite")
    req["ttl_minutes"] = min(max(ttl, MIN_TTL_MINUTES), MAX_TTL_MINUTES)

    if op in ("complete", "abandon"):
        fence = req.get("fence")
        if isinstance(fence, bool) or not isinstance(fence, int):
            raise RequestError(f"{op} needs the integer fence from the grant")
    result = req.get("result")
    if result is not None and (not isinstance(result, str) or len(result) > 1024):
        raise RequestError("result must be a string of at most 1024 characters")
    return req


def serve_request(
    raw: bytes | str,
    db_path: str | Path,
    *,
    allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_PREFIXES,
    expected_agent_prefix: str | None = None,
    home: str | None = None,
) -> dict[str, Any]:
    """Run one request against the home DB and return the JSON response."""
    home = home or socket.gethostname()
    try:
        req = parse_request(
            raw,
            allowed_prefixes=allowed_prefixes,
            expected_agent_prefix=expected_agent_prefix,
        )
    except RequestError as exc:
        return {"ok": False, "error": str(exc), "home": home}

    op, key, agent = req["op"], req["key"], req["agent"]
    base: dict[str, Any] = {"op": op, "key": key, "agent": agent, "home": home}
    with CoordinationDB(db_path) as db:
        # Refuse to reclaim a completed key inside the claim transaction, so a
        # completion that lands between a snapshot and the CAS cannot be undone.
        work = WorkClaimManager(db, on_completed_check=lambda *_: False)
        current = work.get(key)

        if op == "status":
            view = _view(current)
            # Decide expiry on the home clock, at the same second precision as
            # the SQLite claim/complete CAS. Keep the old grant for diagnostics.
            if (
                current is not None
                and current.status == "claimed"
                and current.expires_at is not None
                and current.expires_at
                < datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
            ):
                view["status"] = "expired"
            return {**base, "ok": True, **view}

        if op == "claim":
            granted = work.claim(agent, key, ttl_minutes=req["ttl_minutes"])
            if granted is None:
                after = work.get(key)
                why = "completed" if after and after.status == "completed" else "held"
                return {**base, "ok": False, "reason": why, **_view(after)}
            return {**base, "ok": True, **_view(granted)}

        # complete / abandon: the caller must hold the *current* grant.
        if current is None or current.claimer != agent or current.status != "claimed":
            return {**base, "ok": False, "reason": "not-holder", **_view(current)}
        if current.epoch != req["fence"]:
            return {**base, "ok": False, "reason": "stale-fence", **_view(current)}
        if op == "complete":
            ok = work.complete(
                agent, key, result=req.get("result"), expected_epoch=req["fence"]
            )
            reason = None if ok else "expired"
        else:
            ok = work.abandon(
                agent, key, reason=req.get("result"), expected_epoch=req["fence"]
            )
            reason = None if ok else "not-holder"
        out = {**base, "ok": ok, **_view(work.get(key))}
        if reason:
            out["reason"] = reason
        return out


def request(
    home: str,
    payload: dict[str, Any],
    *,
    db_path: str | Path | None = None,
    serve_command: str = DEFAULT_SERVE_COMMAND,
    connect_timeout: float = 5.0,
    timeout: float = 15.0,
    ssh_options: Sequence[str] = (),
) -> dict[str, Any]:
    """Send one request to ``home`` and return the response.

    ``home="local"`` serves in-process against ``db_path``. Otherwise ``home``
    is an SSH destination whose (forced) command is ``serve_command``. Any
    transport failure returns ``{"ok": False, "unreachable": True}``: the
    caller must treat that as "not granted" and not act.

    A request that timed out after reaching the home may still have been
    granted there. Retrying ``claim`` with the same agent is safe: the home
    renews the agent's own grant and returns the same fence.
    """
    body = json.dumps(payload, ensure_ascii=False)
    started = time.monotonic()
    try:
        body.encode("utf-8")
    except UnicodeEncodeError as exc:
        return _unreachable(payload, home, f"request is not UTF-8: {exc}", started)
    if home.startswith("-"):
        # ssh would parse it as an option (e.g. -oProxyCommand=...).
        return _unreachable(payload, home, "home must not start with '-'", started)
    if home == "local":
        if db_path is None:
            raise ValueError("home='local' needs db_path")
        try:
            response = serve_request(body, db_path)
        except (sqlite3.Error, OSError) as exc:
            return _unreachable(payload, home, f"home DB failed: {exc}", started)
        response["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
        return response

    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={max(1, int(connect_timeout))}",
        *ssh_options,
        "--",
        home,
        serve_command,
    ]
    try:
        # ssh can emit bytes that are not UTF-8 (a latin-1 pre-auth banner or
        # warning on stderr). Decode leniently: a strict decode raises
        # UnicodeDecodeError here, after the home may already have granted.
        proc = subprocess.run(
            argv,
            input=body,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return _unreachable(payload, home, "timeout", started)
    except (OSError, UnicodeError) as exc:
        return _unreachable(payload, home, f"ssh failed: {exc}", started)
    try:
        response = _parse_response(proc.stdout)
    except ValueError:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        reason = detail[-1] if detail else f"ssh exit {proc.returncode}"
        return _unreachable(payload, home, reason, started)
    if any(response.get(f) != payload.get(f) for f in ("op", "key", "agent")):
        # A refusal before parsing carries no op/key/agent; either way the
        # response does not answer this request, so the caller must not act.
        if not response.get("error"):
            return _unreachable(
                payload, home, "response does not match request", started
            )
    response["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
    return response


def _parse_response(stdout: str) -> dict[str, Any]:
    """Parse the home's JSON response from ssh stdout.

    ``claim-serve`` prints exactly one JSON line, last. A login shell on the
    home account may print lines first (``.bashrc`` echo, "Last login: ...")
    before the forced command runs, so when the whole of stdout is not JSON,
    fall back to its last non-empty line. A preamble written without a
    trailing newline (``echo -n``, a terminal-title escape) shares that line
    with the response, so the response is then the JSON object that ends the
    line. The response is still checked against the request's op/key/agent
    by the caller.
    """
    try:
        response = json.loads(stdout)
    except ValueError:
        lines = [line for line in stdout.splitlines() if line.strip()]
        if not lines:
            raise
        response = _trailing_object(lines[-1])
    if not isinstance(response, dict):
        raise ValueError("response is not an object")
    return response


def _trailing_object(line: str) -> Any:
    """Decode ``line``, or the JSON object that runs to the end of it."""
    try:
        return json.loads(line)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    start = line.find("{")
    while start != -1:
        try:
            obj, end = decoder.raw_decode(line, start)
        except ValueError:
            obj, end = None, -1
        if end != -1 and not line[end:].strip():
            return obj
        start = line.find("{", start + 1)
    raise ValueError("no JSON object ends the last line")


def _unreachable(
    payload: dict[str, Any], home: str, error: str, started: float
) -> dict[str, Any]:
    return {
        "ok": False,
        "unreachable": True,
        "op": payload.get("op"),
        "key": payload.get("key"),
        "agent": payload.get("agent"),
        "home": home,
        "error": error,
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
    }


def exit_code(response: dict[str, Any]) -> int:
    if response.get("unreachable"):
        return EXIT_UNREACHABLE
    if response.get("error"):
        return EXIT_ERROR
    if not response.get("ok"):
        return EXIT_DENIED
    if (
        response.get("op") == "status"
        and response.get("status") in ("claimed", "completed")
        and response.get("holder") != response.get("agent")
    ):
        return EXIT_DENIED
    return EXIT_GRANTED
