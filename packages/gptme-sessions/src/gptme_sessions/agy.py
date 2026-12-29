"""Antigravity CLI (``agy``) transcript support.

Two on-disk shapes exist:

* **Native** logs written by agy itself under
  ``~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript.jsonl``.
  Each line is one step (``USER_INPUT``, ``PLANNER_RESPONSE``, ``GENERIC``,
  ``SYSTEM_MESSAGE``) keyed by ``step_index``. Long fields are cut in the
  compact log and listed in ``truncated_fields``; the untruncated event sits on
  the same ``step_index`` in ``transcript_full.jsonl`` beside it.
* **Wrapper** logs written by a headless runner: a ``session_meta`` row with
  ``harness: "agy"``, then ``user`` and ``result`` rows. Newer runners also
  mirror the live stream as ``stream_event`` rows whose ``step_update`` carries
  each tool step (``tool_name``, ``tool_info.parameters``, ``state``); older
  wrappers carry the prompt and final response only.

Native planner tool calls carry ``{name, args}`` and no call ID, and ``GENERIC``
results carry no reference back to a call. ``normalize_agy`` pairs them first-in,
first-out within a planner step and gives each pair a generated ``seq-N`` id; see
:mod:`gptme_sessions.agy_transcript` for when it declines to.
"""

from __future__ import annotations

import io
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

AGY_HARNESS = "agy"
AGY_FULL_COMPANION = "transcript_full.jsonl"
# Tool names whose ``Path`` argument is a file the agent wrote.
AGY_WRITE_TOOLS = frozenset({"write_file", "edit_file"})

_AGY_CONV_ID_RE = re.compile(r'"(?:conversationId|conversation_id)"\s*:\s*"([^"\\]+)"')
_AGY_LOG_URI_RE = re.compile(r'"(?:logAbsoluteUri|log_absolute_uri)"\s*:\s*"(file://[^"\\]+)"')
_AGY_NON_SPAWN_OUTPUT_MARKERS = (
    "\nShowing lines ",
    "\nPartial read ",
    "\nCommand exited ",
)


def _unquote_agy_arg(value: object) -> str | None:
    """Decode native agy JSON-quoted string tool arguments (or plain strings)."""
    if not isinstance(value, str):
        return None
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            loaded = json.loads(value)
        except ValueError:
            return value
        if isinstance(loaded, str):
            return loaded
    return value


def _is_safe_conversation_id(value: object) -> bool:
    """Return True if *value* is a single safe brain directory name."""
    if not isinstance(value, str) or not value or value in (".", ".."):
        return False
    if "/" in value or "\\" in value:
        return False
    return Path(value).name == value


def _parse_file_uri(uri: str) -> Path | None:
    """Convert a ``file://`` URI to a local :class:`Path`, rejecting other schemes."""
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    path_str = url2pathname(parsed.path)
    if not path_str:
        return None
    return Path(path_str)


def _extract_pairs_from_obj(obj: object) -> list[tuple[str | None, str | None]]:
    pairs: list[tuple[str | None, str | None]] = []
    if isinstance(obj, dict):
        cid = obj.get("conversationId") or obj.get("conversation_id")
        uri = obj.get("logAbsoluteUri") or obj.get("log_absolute_uri")
        valid_cid = cid if _is_safe_conversation_id(cid) else None
        valid_uri = uri if isinstance(uri, str) and uri.startswith("file:") else None
        if valid_cid or valid_uri:
            pairs.append((valid_cid, valid_uri))
        for key in ("workers", "subagents", "agents", "created"):
            nested = obj.get(key)
            if isinstance(nested, list):
                for item in nested:
                    pairs.extend(_extract_pairs_from_obj(item))
    elif isinstance(obj, list):
        for item in obj:
            pairs.extend(_extract_pairs_from_obj(item))
    return pairs


def _parse_agy_spawn_result(content: str) -> list[tuple[str | None, str | None]]:
    """Extract ``(conversation_id, log_absolute_uri)`` pairs from a spawn tool result.

    Handles both complete JSON payloads emitted by ``invoke_subagent`` / ``swarm``
    and compact ``transcript.jsonl`` rows whose trailing JSON was truncated before
    the closing brace.
    """
    if not content:
        return []
    decoder = json.JSONDecoder()
    pairs: list[tuple[str | None, str | None]] = []
    idx = 0
    length = len(content)
    while idx < length:
        brace = content.find("{", idx)
        bracket = content.find("[", idx)
        starts = [p for p in (brace, bracket) if p != -1]
        if not starts:
            break
        start = min(starts)
        try:
            obj, end = decoder.raw_decode(content, start)
        except ValueError:
            idx = start + 1
            continue
        pairs.extend(_extract_pairs_from_obj(obj))
        idx = end

    if not pairs:
        # Fallback for compact logs truncated mid-JSON before the closing '}'.
        cids = [
            m.group(1)
            for m in _AGY_CONV_ID_RE.finditer(content)
            if _is_safe_conversation_id(m.group(1))
        ]
        uris = [m.group(1) for m in _AGY_LOG_URI_RE.finditer(content)]
        if cids or uris:
            count = max(len(cids), len(uris))
            for i in range(count):
                cid = cids[i] if i < len(cids) else None
                uri = uris[i] if i < len(uris) else None
                pairs.append((cid, uri))

    deduped: list[tuple[str | None, str | None]] = []
    seen: set[tuple[str | None, str | None]] = set()
    seen_cids: set[str] = set()
    for cid, uri in pairs:
        key = (cid, uri)
        if key in seen or (cid is not None and cid in seen_cids):
            continue
        seen.add(key)
        if cid is not None:
            seen_cids.add(cid)
        deduped.append(key)
    return deduped


def _looks_like_non_spawn_output(content: str) -> bool:
    """Reject obvious read_file/run_command outputs during fallback result matching."""
    head = "\n" + content[:256]
    return any(marker in head for marker in _AGY_NON_SPAWN_OUTPUT_MARKERS)


def extract_agy_child_spawns(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract child subagent / swarm spawns from a native agy trajectory.

    Native agy ``PLANNER_RESPONSE`` steps emit ``tool_calls`` and immediately
    follow them with positional ``GENERIC`` tool-result steps. Pairing spawn
    calls (``invoke_subagent`` and ``swarm(action="add")``) strictly with their
    corresponding ``GENERIC`` result(s) prevents false positives when an agent
    merely reads another session's transcript via ``read_file`` or ``run_command``.
    """
    if not is_agy_native(records):
        return []
    spawns: list[dict[str, Any]] = []
    n = len(records)
    idx = 0
    while idx < n:
        rec = records[idx]
        if rec.get("type") != "PLANNER_RESPONSE":
            idx += 1
            continue
        tool_calls = rec.get("tool_calls")
        next_idx = idx + 1
        generics: list[dict[str, Any]] = []
        while next_idx < n and records[next_idx].get("type") not in (
            "PLANNER_RESPONSE",
            "USER_INPUT",
        ):
            if records[next_idx].get("type") == "GENERIC":
                generics.append(records[next_idx])
            next_idx += 1

        if not isinstance(tool_calls, list) or not tool_calls or not generics:
            idx = next_idx
            continue

        spawn_calls: list[tuple[int, str, dict[str, Any]]] = []
        for call_i, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            name = call.get("name")
            raw_args = call.get("args")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            if name == "invoke_subagent":
                spawn_calls.append((call_i, "subagent", args))
            elif name == "swarm" and _unquote_agy_arg(args.get("action")) == "add":
                spawn_calls.append((call_i, "swarm", args))

        if not spawn_calls:
            idx = next_idx
            continue

        claimed: set[int] = set()
        exact_alignment = len(generics) == len(tool_calls)
        spawn_ts = rec.get("created_at") if isinstance(rec.get("created_at"), str) else None

        for call_i, kind, args in spawn_calls:
            pairs: list[tuple[str | None, str | None]] = []
            if call_i < len(generics) and call_i not in claimed:
                content = generics[call_i].get("content")
                if isinstance(content, str) and (
                    exact_alignment or not _looks_like_non_spawn_output(content)
                ):
                    parsed = _parse_agy_spawn_result(content)
                    if parsed:
                        claimed.add(call_i)
                        pairs = parsed
            if not pairs and not exact_alignment:
                for gen_i, gen in enumerate(generics):
                    if gen_i in claimed:
                        continue
                    content = gen.get("content")
                    if not isinstance(content, str) or _looks_like_non_spawn_output(content):
                        continue
                    parsed = _parse_agy_spawn_result(content)
                    if parsed:
                        claimed.add(gen_i)
                        pairs = parsed
                        break

            if not pairs:
                continue

            if kind == "subagent":
                role = _unquote_agy_arg(args.get("Role"))
                type_name = _unquote_agy_arg(args.get("TypeName"))
                prompt = _unquote_agy_arg(args.get("Prompt"))
                agent_type = type_name or role or "subagent"
                base_member_name = role
                description = role or (prompt[:200] if prompt else None)
            else:
                base_member_name = _unquote_agy_arg(args.get("name"))
                brief = _unquote_agy_arg(args.get("brief"))
                agent_type = "swarm"
                description = brief[:200] if brief else base_member_name

            for pair_i, (cid, uri) in enumerate(pairs, 1):
                member_name = base_member_name
                if kind == "swarm" and base_member_name and len(pairs) > 1:
                    member_name = f"{base_member_name}-{pair_i}"
                spawns.append(
                    {
                        "conversation_id": cid,
                        "log_absolute_uri": uri,
                        "kind": kind,
                        "agent_type": agent_type,
                        "member_name": member_name,
                        "description": description,
                        "spawn_ts": spawn_ts,
                    }
                )
        idx = next_idx
    return spawns


def _is_brain_transcript(path: Path, roots: list[Path]) -> bool:
    """Whether *path* is ``<root>/<id>/.system_generated/logs/transcript.jsonl``.

    Symlinks are resolved first, so the file itself has to be in a brain root.
    """
    try:
        resolved = path.resolve()
        resolved_roots = [root.resolve() for root in roots]
    except (OSError, RuntimeError, ValueError):
        return False
    if resolved.parts[-3:] != (".system_generated", "logs", "transcript.jsonl"):
        return False
    return resolved.parents[2].parent in resolved_roots


def resolve_agy_child_path(
    parent_jsonl: Path,
    conversation_id: str | None,
    log_absolute_uri: str | None,
    *,
    brain_dir: Path | None = None,
) -> Path | None:
    """Resolve an agy child transcript path from ``conversationId`` / ``logAbsoluteUri``.

    Prefers an explicit *brain_dir*, then the sibling brain directory beside
    *parent_jsonl* (so copied/relocated brain trees resolve cleanly), and
    finally the ``file://`` URI recorded in ``logAbsoluteUri``. The URI is tool
    output, so it only counts when it names a transcript in one of those brain
    directories or in the configured one.
    """
    if conversation_id and _is_safe_conversation_id(conversation_id):
        if brain_dir is not None:
            candidate = (
                brain_dir / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
            )
            if candidate.is_file():
                return candidate
        if (
            parent_jsonl.parent.name == "logs"
            and parent_jsonl.parent.parent.name == ".system_generated"
        ):
            sibling_root = parent_jsonl.parent.parent.parent.parent
            candidate = (
                sibling_root / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
            )
            if candidate.is_file():
                return candidate

    if log_absolute_uri:
        from .discovery import _get_agy_brain_dir  # deferred: avoid import cycle

        roots = [_get_agy_brain_dir()]
        if brain_dir is not None:
            roots.append(brain_dir)
        if parent_jsonl.parts[-3:-1] == (".system_generated", "logs"):
            roots.append(parent_jsonl.parents[2].parent)
        uri_path = _parse_file_uri(log_absolute_uri)
        if uri_path is not None and _is_brain_transcript(uri_path, roots) and uri_path.is_file():
            return uri_path
    return None


def agy_subagent_tree_entries(
    parent_jsonl: Path,
    *,
    parent_records: list[dict[str, Any]] | None = None,
    brain_dir: Path | None = None,
) -> list[tuple[Path, str, Path, dict[str, Any], int]]:
    """Resolve agy subagent and swarm child brains recursively, cycle-safely.

    Returns ``(child_path, child_session_id, direct_parent_resolved, meta, depth)``
    in DFS pre-order. Missing child transcripts are skipped gracefully.
    """
    records = (
        parent_records
        if parent_records is not None
        else restore_truncated_fields(_read_jsonl_tolerant(parent_jsonl), parent_jsonl)
    )
    if not is_agy_native(records):
        return []

    root_resolved = parent_jsonl.resolve()
    root_id = agy_session_id(records, parent_jsonl)
    visited: set[Path] = {root_resolved}
    seen_ids: set[str] = {root_id} if root_id else set()
    out: list[tuple[Path, str, Path, dict[str, Any], int]] = []

    def walk(current_path: Path, current_records: list[dict[str, Any]], depth: int) -> None:
        current_resolved = current_path.resolve()
        for spawn in extract_agy_child_spawns(current_records):
            cid = spawn.get("conversation_id")
            uri = spawn.get("log_absolute_uri")
            child_path = resolve_agy_child_path(current_path, cid, uri, brain_dir=brain_dir)
            if child_path is None:
                continue
            child_resolved = child_path.resolve()
            if child_resolved in visited:
                continue
            child_records = restore_truncated_fields(_read_jsonl_tolerant(child_path), child_path)
            child_id = (
                cid if isinstance(cid, str) and cid else agy_session_id(child_records, child_path)
            )
            if child_id and child_id in seen_ids:
                continue
            visited.add(child_resolved)
            if child_id:
                seen_ids.add(child_id)
            meta: dict[str, Any] = {
                "session_id": child_id or child_path.stem,
                "agentType": spawn.get("agent_type"),
                "description": spawn.get("description"),
                "kind": spawn.get("kind") or "subagent",
                "member_name": spawn.get("member_name"),
                "spawnDepth": depth,
            }
            out.append((child_path, str(meta["session_id"]), current_resolved, meta, depth))
            if is_agy_native(child_records):
                walk(child_path, child_records, depth + 1)

    walk(parent_jsonl, records, 1)
    return out


def agy_subagent_records(
    parent_jsonl: Path,
    *,
    parent_records: list[dict[str, Any]] | None = None,
    brain_dir: Path | None = None,
) -> list[tuple[Path, dict[str, Any], int]]:
    """Return ``(child_path, meta, depth)`` for all resolved agy subagents/swarm workers."""
    return [
        (child_path, meta, depth)
        for child_path, _child_id, _parent_path, meta, depth in agy_subagent_tree_entries(
            parent_jsonl,
            parent_records=parent_records,
            brain_dir=brain_dir,
        )
    ]


def combine_agy_usage(
    parent_usage: dict[str, Any],
    child_usages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Sum token counts across an agy parent and its children while keeping parent identity."""
    parts = [u for u in [parent_usage, *child_usages] if u]
    if not parts:
        return {}
    combined: dict[str, Any] = {}
    # Identity and context-size fields belong to the parent alone.
    for key in ("model", "sys_prompt_tokens", "context_peak_tokens"):
        if key in parent_usage:
            combined[key] = parent_usage[key]
    for field in ("input_tokens", "output_tokens", "cache_read_tokens"):
        values = [p[field] for p in parts if isinstance(p.get(field), int)]
        if values:
            combined[field] = sum(values)
    total_values = [p["total_tokens"] for p in parts if isinstance(p.get("total_tokens"), int)]
    if total_values:
        combined["total_tokens"] = sum(total_values)
    elif any(f in combined for f in ("input_tokens", "output_tokens", "cache_read_tokens")):
        combined["total_tokens"] = sum(
            combined.get(f, 0) for f in ("input_tokens", "output_tokens", "cache_read_tokens")
        )
    return combined


def is_agy_native_record(record: object) -> bool:
    """Return whether *record* has the shape of a native agy step event."""
    if not isinstance(record, dict):
        return False
    step_index = record.get("step_index")
    return (
        isinstance(step_index, int)
        and not isinstance(step_index, bool)
        and isinstance(record.get("type"), str)
        and isinstance(record.get("source"), str)
        and isinstance(record.get("created_at"), str)
    )


def is_agy_wrapper_meta(record: object) -> bool:
    """Return whether *record* is a runner-wrapper ``session_meta`` for agy."""
    return (
        isinstance(record, dict)
        and record.get("type") == "session_meta"
        and record.get("harness") == AGY_HARNESS
    )


def is_agy_records(msgs: list[dict]) -> bool:
    """Return whether *msgs* is an agy trajectory (native or wrapper)."""
    return bool(msgs) and (is_agy_wrapper_meta(msgs[0]) or is_agy_native_record(msgs[0]))


def is_agy_native(msgs: list[dict]) -> bool:
    return bool(msgs) and is_agy_native_record(msgs[0])


def _read_jsonl_tolerant(path: Path, data: bytes | None = None) -> list[dict]:
    """Read JSON objects from *path*, skipping blank/malformed (e.g. partial) lines."""
    records: list[dict] = []
    try:
        # Decode each line independently: a writer can leave a partial UTF-8
        # code point at EOF without invalidating earlier complete records.
        with io.BytesIO(data) if data is not None else open(path, "rb") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except (OSError, UnicodeDecodeError):
        return []
    return records


def full_companion_path(path: Path) -> Path | None:
    """Return the full-log companion for a native compact log, if one is named."""
    if path.name == AGY_FULL_COMPANION:
        return None
    return path.with_name(AGY_FULL_COMPANION)


def native_full_companion(path: Path) -> Path | None:
    """Return the full companion when *path* is a native compact log, else ``None``.

    Index freshness must include this file: agy can rewrite the full event
    without touching the compact line that points at it.
    """
    companion = full_companion_path(path)
    if companion is None:
        return None
    if (
        path.name == "transcript.jsonl"
        and path.parent.name == "logs"
        and path.parent.parent.name == ".system_generated"
    ):
        return companion
    # Explicit archive paths can have any basename. Match the parser's first
    # JSON object, not the original directory layout, when a companion exists.
    if companion.is_file():
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        return companion if is_agy_native_record(record) else None
        except (OSError, UnicodeDecodeError):
            pass
    return None


def _event_key(record: dict) -> tuple[object, object, object]:
    return (record.get("step_index"), record.get("type"), record.get("created_at"))


def restore_truncated_fields(
    msgs: list[dict], path: Path, *, full_data: bytes | None = None
) -> list[dict]:
    """Restore fields the compact log marked as truncated from the full companion.

    Only fields named in ``truncated_fields`` are replaced, and only from the
    full event with the same ``step_index``, ``type`` and ``created_at``. A
    missing or partially written companion leaves the compact event as is.
    """
    if not any(isinstance(r.get("truncated_fields"), list) for r in msgs):
        return msgs
    companion = full_companion_path(path)
    if companion is None or (full_data is None and not companion.is_file()):
        return msgs
    full_by_key: dict[tuple[object, object, object], dict] = {}
    for record in _read_jsonl_tolerant(companion, full_data):
        if is_agy_native_record(record):
            full_by_key.setdefault(_event_key(record), record)
    restored: list[dict] = []
    for record in msgs:
        fields = record.get("truncated_fields")
        full = full_by_key.get(_event_key(record))
        if not isinstance(fields, list) or full is None:
            restored.append(record)
            continue
        merged = dict(record)
        remaining = []
        for name in fields:
            if isinstance(name, str) and name in full:
                merged[name] = full[name]
            else:
                remaining.append(name)
        if remaining:
            merged["truncated_fields"] = remaining
        else:
            merged.pop("truncated_fields", None)
        restored.append(merged)
    return restored


# The runner stream cuts long tool parameters and appends this mark.
_AGY_CUT_MARK = "\u2026"


def _brain_shell_commands(conversation_id: str) -> dict[int, list[str]]:
    """Return the shell commands of each planner step in a conversation's full log.

    Every planner step is a key, also one without shell calls, so a caller can
    tell which planner step directly precedes a tool step.
    """
    commands: dict[int, list[str]] = {}
    # Same override as discovery.
    override = os.environ.get("AGY_BRAIN_DIR")
    try:
        brain_dir = (
            Path(override).expanduser()
            if override
            else Path.home() / ".gemini" / "antigravity-cli" / "brain"
        )
    except RuntimeError:  # no HOME and no passwd entry
        return commands
    log = brain_dir / conversation_id / ".system_generated" / "logs" / AGY_FULL_COMPANION
    for record in _read_jsonl_tolerant(log):
        if not is_agy_native_record(record) or record["type"] != "PLANNER_RESPONSE":
            continue
        step = commands.setdefault(record["step_index"], [])
        calls = record.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            if not isinstance(call, dict) or call.get("name") != "run_command":
                continue
            args = call.get("args")
            command = _unquote_agy_arg(args.get("CommandLine")) if isinstance(args, dict) else None
            if command:
                step.append(command)
    return commands


def restore_cut_commands(msgs: list[dict]) -> list[dict]:
    """Restore shell commands the runner stream cut, from agy's own full log.

    The stream keeps the first 512 characters of ``CommandLine``, often ending
    inside a quoted commit message or PR body, so the command no longer parses.
    agy's log for the same conversation has the whole command on the planner
    step that directly precedes the tool step. A command stays cut when that log
    is missing or that planner step holds no single command it is the start of.
    """
    logs: dict[str, dict[int, list[str]]] = {}
    restored: list[dict] = []
    for record in msgs:
        restored.append(record)
        event = record.get("event") if record.get("type") == "stream_event" else None
        if not isinstance(event, dict):
            continue
        update = event.get("step_update")
        if not isinstance(update, dict):
            continue
        info = update.get("tool_info")
        if not isinstance(info, dict) or info.get("name") != "run_command":
            continue
        params = info.get("parameters")
        if not isinstance(params, dict):
            continue
        cut = params.get("CommandLine")
        conversation_id = update.get("conversation_id")
        step_index = update.get("step_index")
        if (
            not isinstance(cut, str)
            or not cut.endswith(_AGY_CUT_MARK)
            or not isinstance(conversation_id, str)
            or not _is_safe_conversation_id(conversation_id)
            or not isinstance(step_index, int)
        ):
            continue
        if conversation_id not in logs:
            logs[conversation_id] = _brain_shell_commands(conversation_id)
        by_step = logs[conversation_id]
        planner_step = max((i for i in by_step if i < step_index), default=None)
        if planner_step is None:
            continue
        start = cut[: -len(_AGY_CUT_MARK)]
        full = {c for c in by_step[planner_step] if len(c) > len(start) and c.startswith(start)}
        if len(full) != 1:
            continue
        params = {**params, "CommandLine": full.pop()}
        update = {**update, "tool_info": {**info, "parameters": params}}
        restored[-1] = {**record, "event": {**event, "step_update": update}}
    return restored


def agy_session_id(msgs: list[dict], path: Path) -> str:
    """Return the full agy conversation UUID for *path*.

    Native logs live at ``brain/<uuid>/.system_generated/logs/transcript.jsonl``,
    so the file stem (``transcript``) is never the identity.
    """
    if msgs and is_agy_wrapper_meta(msgs[0]):
        for key in ("session_id", "conversation_id"):
            value = msgs[0].get(key)
            if isinstance(value, str) and value:
                return value
        return path.stem
    if path.parent.name == "logs" and path.parent.parent.name == ".system_generated":
        return path.parent.parent.parent.name
    return path.stem


def agy_model(msgs: list[dict]) -> str | None:
    """Return the last model recorded by the trajectory."""
    if msgs and is_agy_wrapper_meta(msgs[0]):
        model = msgs[0].get("model")
        return str(model) if model else None
    for record in reversed(msgs):
        model = record.get("model")
        if record.get("type") == "PLANNER_RESPONSE" and isinstance(model, str) and model:
            return model
    return None


def _as_count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def extract_usage_agy(msgs: list[dict]) -> dict[str, Any]:
    """Extract token usage from an agy trajectory.

    Native logs report usage per planner step; ``input_tokens`` excludes the
    cached prefix (``cache_read_tokens``), so per-step context is their sum.
    Wrapper logs only carry the runner's terminal totals, which are used as-is
    and never added to step usage. No price is recorded by agy, so ``cost`` is
    left unknown rather than reported as zero.
    """
    result: dict[str, Any] = {}
    model = agy_model(msgs)
    if model:
        result["model"] = model
    if msgs and is_agy_wrapper_meta(msgs[0]):
        for record in reversed(msgs):
            if record.get("type") != "result":
                continue
            usage = record.get("usage")
            if isinstance(usage, dict):
                for field in ("input_tokens", "output_tokens", "cache_read_tokens"):
                    value = _as_count(usage.get(field))
                    if value is not None:
                        result[field] = value
                total = _as_count(usage.get("total_tokens"))
                if total is not None:
                    result["total_tokens"] = total
                elif all(
                    field in result
                    for field in ("input_tokens", "output_tokens", "cache_read_tokens")
                ):
                    result["total_tokens"] = sum(
                        result[field]
                        for field in ("input_tokens", "output_tokens", "cache_read_tokens")
                    )
            break
        return result

    totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
    observed: set[str] = set()
    for record in msgs:
        if record.get("type") != "PLANNER_RESPONSE":
            continue
        context = 0
        for field in totals:
            value = _as_count(record.get(field))
            if value is None:
                continue
            observed.add(field)
            totals[field] += value
            if field != "output_tokens":
                context += value
        if context > 0:
            result.setdefault("sys_prompt_tokens", context)
            result["context_peak_tokens"] = max(result.get("context_peak_tokens", 0), context)
    result.update({field: value for field, value in totals.items() if field in observed})
    if observed:
        result["total_tokens"] = sum(totals.values())
    return result


# ``run_command`` output opens with an optional duration, then the exit code.
_AGY_EXIT_CODE_RE = re.compile(r"\A(?:Duration: [^\n]*\n)?Command exited with code (-?\d+)\.")


def agy_command_results(msgs: list[dict]) -> list[tuple[str, str, int | None]]:
    """Return ``(command, output, exit_code)`` for each finished shell step.

    Only wrapper logs pair a command with its output; native logs yield nothing.
    The exit code is ``None`` when the output doesn't state one.
    """
    results: list[tuple[str, str, int | None]] = []
    seen: set[object] = set()
    for record in msgs:
        event = record.get("event") if record.get("type") == "stream_event" else None
        update = event.get("step_update") if isinstance(event, dict) else None
        if not isinstance(update, dict) or update.get("state") not in ("DONE", "ERROR"):
            continue
        info = update.get("tool_info")
        if not isinstance(info, dict) or info.get("name") != "run_command":
            continue
        key = (update.get("conversation_id"), update.get("step_index"))
        if None not in key and key in seen:
            continue
        seen.add(key)
        params = info.get("parameters")
        command = _unquote_agy_arg(params.get("CommandLine")) if isinstance(params, dict) else None
        output = info.get("output")
        if command and isinstance(output, str):
            match = _AGY_EXIT_CODE_RE.search(output)
            results.append((command, output, int(match.group(1)) if match else None))
    return results


def extract_signals_agy(msgs: list[dict]) -> dict[str, Any]:
    """Extract productivity signals from an agy trajectory.

    Counts tool calls and file writes from native planner ``tool_calls`` or
    wrapper ``stream_event`` tool steps, and errors from ``GENERIC`` results
    with ``status == "ERROR"``, failed wrapper tool steps and a non-success
    runner ``result``. Commits and PRs need command output, so ``agy_signals``
    adds them from :func:`agy_command_results`.
    """
    from .trajectory import _parse_timestamp

    timestamp_key = "recorded_at" if msgs and is_agy_wrapper_meta(msgs[0]) else "created_at"
    timestamps = [
        ts
        for record in msgs
        if isinstance(value := record.get(timestamp_key), str)
        and (ts := _parse_timestamp(value)) is not None
    ]
    duration_s = (
        int((max(timestamps) - min(timestamps)).total_seconds()) if len(timestamps) >= 2 else None
    )
    tool_calls: dict[str, int] = {}
    file_writes: list[str] = []
    journal_paths: list[str] = []
    steps = 0
    error_count = 0
    # Wrapper stream: one terminal (DONE/ERROR) step_update per tool step.
    wrapper_tool_steps: set[object] = set()
    for record in msgs:
        rec_type = record.get("type")
        if rec_type == "stream_event":
            event = record.get("event")
            update = event.get("step_update") if isinstance(event, dict) else None
            if not isinstance(update, dict) or update.get("step_type") != "tool":
                continue
            state = update.get("state")
            if state not in ("DONE", "ERROR"):
                continue
            step_index = update.get("step_index")
            if isinstance(step_index, int) and not isinstance(step_index, bool):
                key = (update.get("conversation_id"), step_index)
                if key in wrapper_tool_steps:
                    continue
                wrapper_tool_steps.add(key)
            steps += 1
            if state == "ERROR":
                error_count += 1
            info = update.get("tool_info")
            info = info if isinstance(info, dict) else {}
            name = update.get("tool_name") or info.get("name")
            if not isinstance(name, str) or not name:
                continue
            tool_calls[name] = tool_calls.get(name, 0) + 1
            params = info.get("parameters")
            if name in AGY_WRITE_TOOLS and state == "DONE" and isinstance(params, dict):
                target = _unquote_agy_arg(params.get("Path"))
                if target:
                    (journal_paths if "/journal/" in target else file_writes).append(target)
        elif rec_type == "PLANNER_RESPONSE":
            calls = record.get("tool_calls")
            if not isinstance(calls, list) or not calls:
                continue
            steps += 1
            for call in calls:
                if not isinstance(call, dict):
                    continue
                name = call.get("name")
                if not isinstance(name, str) or not name:
                    continue
                tool_calls[name] = tool_calls.get(name, 0) + 1
                args = call.get("args")
                if name in AGY_WRITE_TOOLS and isinstance(args, dict):
                    target = _unquote_agy_arg(args.get("Path"))
                    if target:
                        (journal_paths if "/journal/" in target else file_writes).append(target)
        elif rec_type == "GENERIC" and record.get("status") == "ERROR":
            error_count += 1
        elif rec_type == "result":
            status = record.get("status")
            # Runners write "SUCCESS"/"ERROR"; a successful run is not an error.
            if isinstance(status, str) and status.upper() not in ("SUCCESS", "DONE"):
                error_count += 1
    file_writes = list(dict.fromkeys(file_writes))
    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": [],
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "retry_count": 0,
        "deliverables": list(file_writes),
        "summarizer_fired": False,
    }
