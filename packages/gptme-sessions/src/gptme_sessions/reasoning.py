"""Read only explicitly recorded reasoning fields. Never change the search index."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .cc_usage import CCUsage, token_counter
from .discovery import parse_gptme_config
from .pi import active_pi_records
from .signals import detect_format, extract_usage_codex, parse_trajectory


@dataclass
class Observation:
    model: str
    text: str = ""
    tokens: int | None = None
    marked: bool = False  # Includes empty, signed and redacted blocks.
    after_tool: str | None = None


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _count(value: object) -> int | None:
    n = token_counter(value)
    return n if n is not None and n >= 0 else None


def _blocks(content: object) -> Iterator[dict]:
    if isinstance(content, list):
        yield from (b for b in content if isinstance(b, dict))


def _thinking(obs: Observation, content: object) -> None:
    for block in _blocks(content):
        if block.get("type") == "redacted_thinking" or block.get("redacted"):
            obs.marked = True
        elif block.get("type") == "thinking":
            obs.marked = True
            text = _text(block.get("thinking"))
            if text:
                obs.text = f"{obs.text}\n{text}".strip()


def _claude(rows: list[dict]) -> list[Observation]:
    # Claude Code splits a single response into multiple JSONL records with
    # identical message.id and repeated usage (even on tool_use records).
    responses: list[Observation] = []
    prior_key = None
    seen: set[str] = set()
    previous = None
    for row in rows:
        if row.get("type") == "user":
            prior_key = None
            # A batch counts as an error if any result explicitly failed.
            results = [
                b
                for b in _blocks(_dict(row.get("message")).get("content"))
                if b.get("type") == "tool_result"
            ]
            if not results:
                previous = None
            elif any(b.get("is_error") is True for b in results):
                previous = "error"
            elif previous is None:
                previous = "other"
        if row.get("type") != "assistant":
            continue
        msg = _dict(row.get("message"))
        model = _text(msg.get("model"))
        uuid = _text(row.get("uuid"))
        if model == "<synthetic>" or (uuid and uuid in seen):
            continue
        seen.add(uuid)
        key = CCUsage.parse(msg.get("usage")).key(msg.get("id"))
        if key is None or key != prior_key:
            responses.append(Observation(model, after_tool=previous))
            previous = None
        prior_key = key
        obs = responses[-1]
        obs.model = obs.model or model
        _thinking(obs, msg.get("content"))
        details = _dict(_dict(msg.get("usage")).get("output_tokens_details"))
        tokens = _count(details.get("thinking_tokens"))
        if tokens is not None:
            obs.tokens = max(obs.tokens or 0, tokens)
    return responses


def _gptme(rows: list[dict], path: Path) -> Iterator[Observation]:
    config = parse_gptme_config(path.parent) if path.name == "conversation.jsonl" else {}
    for row in rows:
        if row.get("role") != "assistant":
            continue
        meta = _dict(row.get("metadata"))
        model = (
            _text(meta.get("served_model"))
            or _text(meta.get("model"))
            or _text(config.get("model"))
        )
        tokens = _count(_dict(meta.get("usage")).get("reasoning_tokens"))
        # Prefer dedicated fields over a serialized copy. Only a leading,
        # complete think block is eligible, never a quoted example in an answer.
        text = _text(row.get("reasoning_content")) or _text(meta.get("reasoning_content"))
        content = _text(row.get("content"))
        marked = content.startswith(("<think>", "<thinking>"))
        if not text and marked:
            parts = []
            while content.startswith(("<think>", "<thinking>")):
                tag, _, rest = content.partition(">")
                body, end, content = rest.partition(f"</{tag[1:]}>")
                if not end:
                    break
                parts.append(body)
                content = content.lstrip()
            text = "\n".join(parts)
        text = re.sub(r"<!--\s*think-sig:.*?(?:-->|$)", "", text, flags=re.DOTALL).strip()
        yield Observation(model, text, tokens, marked or bool(text))


def _codex(rows: list[dict]) -> Iterator[Observation]:
    model = ""
    for row in rows:
        payload = _dict(row.get("payload"))
        if row.get("type") in ("session_meta", "turn_context"):
            model = _text(payload.get("model")) or model
        elif row.get("type") == "response_item" and payload.get("type") == "reasoning":
            # Never consume encrypted_content or its event_msg mirrors.
            parts = [
                _text(block.get("text"))
                for block in _blocks(payload.get("summary"))
                if block.get("type") == "summary_text"
            ]
            yield Observation(model, "\n".join(parts).strip(), marked=True)


def read_observations(path: Path) -> tuple[str, str, list[Observation], int | None]:
    """Return harness, source, observations and any session-only token total."""
    rows = parse_trajectory(path)
    fmt = detect_format(rows)
    if fmt == "claude_code":
        return "claude-code", "thinking", _claude(rows), None
    if fmt == "gptme":
        return fmt, "thinking", list(_gptme(rows, path)), None
    if fmt == "codex":
        items = list(_codex(rows))
        # Cumulative usage is never attributable to individual summaries.
        total = _count(extract_usage_codex(rows).get("reasoning_tokens"))
        return fmt, "summary", items, total
    items = []
    previous = None
    if fmt == "pi":
        for row in active_pi_records(rows):
            msg = _dict(row.get("message"))
            if row.get("type") != "message":
                continue
            if msg.get("role") == "toolResult":
                previous = "error" if msg.get("isError") is True else previous or "other"
            elif msg.get("role") == "user":
                previous = None
            elif msg.get("role") == "assistant":
                obs = Observation(
                    _text(msg.get("model")), tokens=_count(_dict(msg.get("usage")).get("reasoning"))
                )
                obs.after_tool = previous
                previous = None
                _thinking(obs, msg.get("content"))
                items.append(obs)
    elif fmt == "agy":
        for row in rows:
            if row.get("type") == "GENERIC":
                previous = "error" if row.get("status") == "ERROR" else previous or "other"
            elif row.get("type") == "USER_INPUT":
                previous = None
            elif row.get("type") == "PLANNER_RESPONSE":
                items.append(
                    Observation(
                        _text(row.get("model")),
                        _text(row.get("thinking")),
                        marked="thinking" in row,
                        after_tool=previous,
                    )
                )
                previous = None
    else:
        raise ValueError(f"Unsupported reasoning format: {fmt}")
    return fmt, "thinking", items, None
