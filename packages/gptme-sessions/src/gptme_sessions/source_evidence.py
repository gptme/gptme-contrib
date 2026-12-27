"""What a harness recorded about a message, in the shape every reader shares.

Usage counters, models, compactions, permission decisions and the parent session.
A value that was not recorded stays absent; nothing here adds or moves a message.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cc_usage import token_counter

if TYPE_CHECKING:
    from .transcript import NormalizedMessage

CC_USAGE_FIELDS: dict[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_creation_input_tokens": "cache_creation_tokens",
    "cache_read_input_tokens": "cache_read_tokens",
}

CC_REASONING_FIELDS: dict[str, str] = {"thinking_tokens": "reasoning_tokens"}

CODEX_USAGE_FIELDS: dict[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cached_input_tokens": "cache_read_tokens",
    "reasoning_output_tokens": "reasoning_tokens",
}


def normalize_usage(raw: object, field_map: dict[str, str]) -> dict[str, int] | None:
    """Normalize a provider usage dict into gptme's per-message usage shape."""
    if not isinstance(raw, dict):
        return None
    usage: dict[str, int] = {}
    for source, target in field_map.items():
        val = token_counter(raw.get(source))
        if val is not None and val >= 0:
            usage[target] = val
    return usage or None


def merge_usage(before: dict | None, now: dict | None) -> dict[str, int] | None:
    """Counters of one reply after another block of it reported ``now``.

    Each block repeats the reply's counters so far, so the later value counts.
    Reasoning is the exception: a later block can report less, and the ledger
    keeps the largest.
    """
    merged = {**(before or {}), **(now or {})}
    reasoning = [u["reasoning_tokens"] for u in (before, now) if u and "reasoning_tokens" in u]
    if reasoning:
        merged["reasoning_tokens"] = max(reasoning)
    return merged or None


def attach_usage(fragments: list[NormalizedMessage], usage: dict | None) -> None:
    """Put one source record's usage on the first visible message it became."""
    if usage is None or not fragments:
        return
    target = next((m for m in fragments if not m.is_reasoning), fragments[0])
    target.usage = usage
    for message in fragments:
        message.usage_carried = message is not target


def annotate_models(messages: list[NormalizedMessage], starts: list[tuple[int, object]]) -> None:
    """Set ``model`` on assistant messages from ``(first index, model)`` spans."""
    from .discovery import _SENTINEL_MODELS

    for n, (start, model) in enumerate(starts):
        if not isinstance(model, str) or not model or model in _SENTINEL_MODELS:
            continue
        end = starts[n + 1][0] if n + 1 < len(starts) else len(messages)
        for message in messages[start:end]:
            if message.role == "assistant":
                message.model = model


def codex_compaction(record: dict) -> dict[str, Any]:
    """What a Codex ``compacted`` record says: the summary, when it has one."""
    payload = record.get("payload")
    summary = payload.get("message") if isinstance(payload, dict) else None
    return known(summary=summary if isinstance(summary, str) and summary else None)


def _attach_compaction(message: NormalizedMessage, info: dict[str, Any]) -> None:
    """Put ``info`` on ``message``, keeping compactions already recorded there."""
    if message.compaction is not None:
        before = dict(message.compaction)
        info = {**info, "earlier": [*before.pop("earlier", []), before]}
    message.compaction = info


def annotate_compactions(
    messages: list[NormalizedMessage], compactions: list[tuple[int, dict[str, Any]]]
) -> None:
    """Attach each compaction to the message that follows it."""
    for index, info in compactions:
        if index < len(messages):
            _attach_compaction(messages[index], info)


def known(**values: object) -> dict[str, Any]:
    """Keep the values a harness recorded; a missing one stays absent."""
    return {k: v for k, v in values.items() if v is not None}


def cc_approval(record: dict) -> dict[str, Any] | None:
    """Permission decision of a Claude Code tool-result record, if recorded."""
    raw = record.get("permissionDecision")
    details = raw if isinstance(raw, dict) else {}
    denial = record.get("toolDenialKind")
    denial = denial if isinstance(denial, str) and denial else None
    decision = details.get("decision")
    if not isinstance(decision, str) or not decision:
        if denial is None:
            return None
        decision = "reject"
    source = details.get("source")
    who = source if isinstance(source, str) and source else denial
    reason = details.get("reasonCode") or details.get("reasonType") or denial
    return known(
        decision={"accept": "approved", "reject": "rejected"}.get(decision, decision),
        authority=None if who is None else "user" if who.startswith("user") else "policy",
        reason=reason if isinstance(reason, str) else None,
    )


def parent_session(fmt: str, msgs: list[dict], path: Path) -> tuple[str | None, str | None]:
    """``(parent session ID, reason)`` when the harness recorded one."""
    if fmt == "claude_code":
        # A child's records carry the parent's sessionId next to their own agentId.
        if not path.stem.startswith("agent-"):
            return None, None
        for record in msgs:
            parent = record.get("sessionId")
            if record.get("agentId") and isinstance(parent, str) and parent:
                return parent, "subagent"
    elif fmt == "codex":
        # Only the first header is the session's own; a fork copies its parent's.
        header = next((m for m in msgs if m.get("type") == "session_meta"), {})
        payload = header.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        node: object = payload.get("source")
        for key in ("subagent", "thread_spawn", "parent_thread_id"):
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, str) and node:
            return node, "subagent"
        fork = payload.get("forked_from_id")
        if isinstance(fork, str) and fork:
            return fork, "fork"
    elif fmt == "gptme" and path.name == "conversation.jsonl":
        try:
            meta = json.loads((path.parent / "subagent-meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        logdir = meta.get("parent_logdir") if isinstance(meta, dict) else None
        if isinstance(logdir, str) and Path(logdir).name:
            return Path(logdir).name, "subagent"
    return None, None


def shift_marks(
    model_starts: list[tuple[int, object]],
    compactions: list[tuple[int, dict[str, Any]]],
    index: int,
    models_before: int,
    compactions_before: int,
) -> None:
    """Move what was recorded after a message that is now inserted at ``index``.

    Entries recorded before it was noticed (the first ``*_before``) keep their
    index and so still come before it; later ones come after it.
    """
    model_starts[models_before:] = [
        (i + 1 if i >= index else i, m) for i, m in model_starts[models_before:]
    ]
    compactions[compactions_before:] = [
        (i + 1 if i >= index else i, info) for i, info in compactions[compactions_before:]
    ]


def merge_placeholders(
    normalized: list[NormalizedMessage],
    placeholders: dict[int, list[tuple[str, NormalizedMessage]]],
    compactions: list[tuple[int, dict[str, Any], frozenset[str]]],
    summaries: set[int],
) -> list[NormalizedMessage]:
    """Interleave usage-only placeholders in file order and anchor compactions.

    A placeholder sits before the message recorded at its index. A compaction
    belongs to the first message after it, which may be a placeholder (a reply
    that showed nothing). A summary is the message that stands for the latest
    boundary before it that no earlier summary took, however many messages came
    between.
    """
    for at in sorted(summaries):
        boundary = max(
            (
                i
                for i, (index, info, _) in enumerate(compactions)
                if index <= at and not info.get("is_summary")
            ),
            key=lambda i: (compactions[i][0], i),
            default=None,
        )
        earlier = compactions.pop(boundary)[1] if boundary is not None else {}
        # All placeholders at this index preceded the summary itself.
        waiting = frozenset(msg_id for msg_id, _ in placeholders.get(at, []))
        compactions.append((at, {**earlier, "is_summary": True}, waiting))
    for index, info, waiting in compactions:
        anchor = next(
            (message for msg_id, message in placeholders.get(index, []) if msg_id not in waiting),
            normalized[index] if index < len(normalized) else None,
        )
        if anchor is not None:
            _attach_compaction(anchor, info)
    merged: list[NormalizedMessage] = []
    for index in range(len(normalized) + 1):
        merged.extend(message for _, message in placeholders.get(index, []))
        if index < len(normalized):
            merged.append(normalized[index])
    return merged
