"""One Anthropic Messages API call per request, from this process (no harness
processes). The API key never appears in errors or logs."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from . import config

API_URL = "https://api.anthropic.com/v1/messages"
_STRING_OR_BRACE = re.compile(r'"(?:\\.|[^"\\])*"|[{}"]')
_BRACE = re.compile(r"[{}]")
# "{" followed by a key or "}": the start of an object, not a brace in prose
_OBJECT_OPENING = re.compile(r"""\{\s*(?:["'}]|[\w-]+\s*:)""")
# "{" followed by an unquoted key, which prose like "{name: label" also matches
_BARE_KEY_OPENING = re.compile(r"\{\s*[\w-]+\s*:")
_VALUE_POSITION = re.compile(r'(?:\[|"\s*:|\{\s*[\w-]+\s*:)$')
# A comma after the end of a JSON value, and maybe an unquoted key. A number or
# literal counts only where JSON allows one, so "S1 and S2," is prose.
_NEXT_VALUE_POSITION = re.compile(
    r'(?:["}\]]|[:\[,]\s*(?:-?\d[\d.eE+-]*|true|false|null))\s*,(?:\s*[\w-]+\s*:)?$'
)
# A later key without double quotes, whatever the value before the comma
_LATER_KEY_POSITION = re.compile(r",\s*['\w-]+\s*:$")


@dataclass
class Completion:
    text: str
    seconds: float


Transport = Callable[[str, dict, bytes, float], dict]


def _http(url: str, headers: dict, body: bytes, timeout: float) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data: dict = json.loads(resp.read())
            return data
    except urllib.error.HTTPError as e:
        # The response body names the problem; the request (and key) is not echoed.
        detail = e.read()[:300].decode("utf8", "replace")
        raise RuntimeError(f"Anthropic API error {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Anthropic API unreachable: {e.reason}") from None


_transport: Transport = _http


def set_transport(t: Transport) -> None:
    """Tests replace the HTTP call."""
    global _transport
    _transport = t


def complete(
    prompt: str,
    *,
    system: str,
    model: str,
    max_tokens: int = 2000,
    timeout: float = 60,
    no_thinking: bool = False,
) -> Completion:
    """``max_tokens`` covers thinking too (models think by default), so keep it
    well above the expected answer. ``no_thinking`` asks the model to skip
    thinking (faster for summaries); models that cannot turn it off this way
    are retried with their default."""
    req: dict = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": prompt}],
    }
    if no_thinking:
        req["thinking"] = {"type": "disabled"}
    headers = {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        "x-api-key": config.api_key(),
    }
    t0 = time.monotonic()
    try:
        data = _transport(API_URL, headers, json.dumps(req).encode(), timeout)
    except RuntimeError as e:
        if not (no_thinking and "thinking" in str(e)):
            raise
        req.pop("thinking")
        data = _transport(API_URL, headers, json.dumps(req).encode(), timeout)
    text = "".join(
        b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text"
    )
    return Completion(text=text.strip(), seconds=time.monotonic() - t0)


def _raw_closing_brace_end(text: str, start: int) -> tuple[int, bool] | None:
    depth = 0
    for m in _BRACE.finditer(text, start):
        depth += 1 if m.group() == "{" else -1
        if depth == 0:
            rest = text[m.end() :].lstrip()
            return m.end(), bool(rest) and not rest.startswith("{")
    return None


def _closing_brace_end(text: str, start: int) -> tuple[int, bool] | None:
    """Index after the brace closing ``text[start]``, or None if it never closes.

    The flag is set when that brace may sit inside a string, so what follows
    may still belong to the broken object."""
    depth = 0
    for m in _STRING_OR_BRACE.finditer(text, start):
        tok = m.group()
        if tok == '"':
            # Unbalanced quotes shifted string pairing; recount braces raw.
            return _raw_closing_brace_end(text, start)
        depth += {"{": 1, "}": -1}.get(tok, 0)
        if depth == 0:
            return m.end(), False
    return None


def parse_json(text: str) -> dict:
    """The decision object in a model reply (tolerates code fences).

    Prose may hold other objects (``{}``, an echoed example), so the one with
    the most of ``choice`` and ``confidence`` wins, the last one on a tie. If
    whole decisions disagree, its confidence is 0, so nothing is auto-sent."""
    decoder = json.JSONDecoder()
    found: list[dict] = []
    start = 0
    unsure = broken = False
    bare: int | None = None  # first unclosed brace followed by an unquoted key
    while True:
        start = text.find("{", start)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            # Skip the whole broken span, so an object nested inside it is
            # not returned in its place.
            close = _closing_brace_end(text, start)
            is_object = bool(_OBJECT_OPENING.match(text, start))
            if not is_object:
                # A brace in prose is stepped over, even if a later "}" pairs
                # with it. If that span holds other braces, it may be a broken
                # object, so only a whole decision is taken after it.
                holds = close is not None and "{" in text[start + 1 : close[0]]
                unsure |= holds
                broken |= close is None or holds
                start += 1
            elif close is None and _BARE_KEY_OPENING.match(text, start):
                # Prose or a truncated object: only a whole decision that is
                # not written as a JSON value is taken after it.
                unsure = broken = True
                bare = start if bare is None else bare
                start += 1
            elif close is None:
                # A truncated object takes the rest of the reply with it.
                start = len(text)
            else:
                start, ambiguous = close
                unsure |= ambiguous
                broken |= ambiguous
            continue
        # After an unclear end, only a whole decision is safe from fragments.
        # One written as a JSON value belongs to the broken object around it.
        before = text[:start].rstrip()
        nested = broken and bool(
            _VALUE_POSITION.search(before) or _NEXT_VALUE_POSITION.search(before)
        )
        if bare is not None:
            # Values there may be unquoted too, so an open list or a later key
            # is enough to tell that the object is nested.
            in_list = before.count("[", bare) > before.count("]", bare)
            nested |= in_list or bool(_LATER_KEY_POSITION.search(before))
        if not nested and (not unsure or ("choice" in obj and "confidence" in obj)):
            found.append(obj)
        start = end
    if not found:
        raise ValueError("no JSON object in reply")
    best = max(found[::-1], key=lambda o: ("choice" in o) + ("confidence" in o))
    if any(
        (o["choice"], o["confidence"]) != (best["choice"], best["confidence"])
        for o in found
        if "choice" in o and "confidence" in o
    ):
        # An example or hypothetical reads the same as the answer, before or
        # after it, so leave the choice to the user.
        return {**best, "confidence": 0.0}
    return best
