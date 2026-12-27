"""Observed tool dispatches and static Codex code-mode call sites.

Nested counts describe direct ``tools.name(...)`` sites in submitted code, not
runtime executions: a loop is one site, and a branch may never run. Computed
properties, aliases and dynamically generated code are not resolved. Counters
for spawns and image views include those sites, and count attempts, not success.
Compactions count explicit native markers, never prose or retained snapshots.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from .gptme_tool_calls import has_tool_format_call, markdown_format_calls, tool_format_calls

_JS_TOKEN = re.compile(r"[a-zA-Z_$][\w$]*|\d+(?:\.\d+)?|\?\.|[^\s]")
# ">" ends an arrow ("=>") and is a comparison otherwise: a "/" after either
# starts a regex, never a division.
_REGEX_PREFIX = frozenset({"=", ">", "(", "[", "{", ",", ":", ";", "!", "?", "&", "|", "return"})
_SPAWNS = frozenset({"spawn_agent", "Agent", "Task", "subagent"})
_IMAGES = frozenset({"view_image", "read_image"})
_IMAGE_PATH = re.compile(r"\.(?:png|jpe?g|gif|webp|bmp|tiff?|ico)$", re.IGNORECASE)


def _js_tokens(source: str) -> list[str]:
    """Lex enough JavaScript to ignore examples in comments and literals.

    This is deliberately not an evaluator. Template interpolation is code;
    the literal around it is not. Regex literals are recognised in expression
    positions, the usual form in code-mode snippets.
    """
    tokens: list[str] = []
    pos = 0
    # Each template's interpolation depth, or None while in literal text.
    templates: list[int | None] = []
    while pos < len(source):
        char = source[pos]
        if templates and templates[-1] is None:
            if char == "\\":
                pos += 2
            elif char == "`":
                templates.pop()
                tokens.append("<literal>")
                pos += 1
            elif source.startswith("${", pos):
                templates[-1] = 0
                tokens.append("{")
                pos += 2
            else:
                pos += 1
            continue
        if char.isspace():
            pos += 1
            continue
        if source.startswith("//", pos):
            end = source.find("\n", pos + 2)
            pos = len(source) if end < 0 else end + 1
            continue
        if source.startswith("/*", pos):
            end = source.find("*/", pos + 2)
            pos = len(source) if end < 0 else end + 2
            continue
        if char in "\"'":
            quote = char
            pos += 1
            while pos < len(source):
                if source[pos] == "\\":
                    pos += 2
                elif source[pos] == quote:
                    pos += 1
                    break
                else:
                    pos += 1
            tokens.append("<literal>")
            continue
        if char == "`":
            templates.append(None)
            pos += 1
            continue
        if char == "/" and (not tokens or tokens[-1] in _REGEX_PREFIX or tokens[-2:] == ["=", ">"]):
            pos += 1
            in_class = False
            while pos < len(source):
                current = source[pos]
                if current == "\\":
                    pos += 2
                    continue
                if current == "[":
                    in_class = True
                elif current == "]":
                    in_class = False
                elif current == "/" and not in_class:
                    pos += 1
                    while pos < len(source) and source[pos].isalpha():
                        pos += 1
                    break
                pos += 1
            tokens.append("<literal>")
            continue
        if templates:
            depth = templates[-1]
            assert depth is not None
            if char == "{":
                templates[-1] = depth + 1
            elif char == "}":
                templates[-1] = depth - 1 if depth else None
        match = _JS_TOKEN.match(source, pos)
        if match is None:
            pos += 1
        else:
            tokens.append(match.group())
            pos = match.end()
    return tokens


def _nested_tools(source: str) -> Counter[str]:
    tokens = _js_tokens(source)
    return Counter(
        tokens[index + 2]
        for index in range(len(tokens) - 3)
        if tokens[index] == "tools"
        and (index == 0 or tokens[index - 1] not in {".", "?."})
        and tokens[index + 1] in {".", "?."}
        and re.fullmatch(r"[a-zA-Z_$][\w$]*", tokens[index + 2])
        and tokens[index + 3] == "("
    )


def extract_tool_breakdown(records: list[dict], harness: str) -> dict[str, Any]:
    """Return JSON-ready dispatch counts for one transcript (excluding children).

    ``tool_calls`` and ``nested_tool_calls`` are separate populations. A Codex
    exec wrapper and its nested sites are not interchangeable calls. Native
    call IDs deduplicate repeated stream snapshots where the harness has IDs.
    Zero means no observed matching marker, not proven absence of activity.
    """
    calls: Counter[str] = Counter()
    nested: Counter[str] = Counter()
    seen: set[str] = set()
    compactions = compaction_events = 0
    image_reads = 0
    markdown = not any(
        record.get("role") == "assistant"
        and isinstance(record.get("content"), str)
        and has_tool_format_call(record["content"])
        for record in records
    )

    def add(name: object, call_id: object = None, args: object = None) -> bool:
        nonlocal image_reads
        if not isinstance(name, str) or not name:
            return False
        if isinstance(call_id, str) and call_id:
            if call_id in seen:
                return False
            seen.add(call_id)
        # Native Codex versions vary in whether the namespace is retained.
        tool = name.rsplit(".", 1)[-1]
        calls[tool] += 1
        if tool in {"Read", "read"} and isinstance(args, dict):
            path = args.get("file_path") or args.get("path")
            if isinstance(path, str) and _IMAGE_PATH.search(path):
                image_reads += 1
        return True

    for index, record in enumerate(records):
        kind = record.get("type")
        payload = record.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if harness == "codex":
            if kind == "compacted":
                compactions += 1
            elif kind == "event_msg" and payload.get("type") == "context_compacted":
                compaction_events += 1
            if kind == "response_item" and payload.get("type") in {
                "function_call",
                "custom_tool_call",
            }:
                name = payload.get("name")
                if add(name, payload.get("call_id")) and name in {"exec", "functions.exec"}:
                    source = payload.get("input")
                    if not isinstance(source, str):
                        source = payload.get("arguments")
                        if isinstance(source, str):
                            try:
                                arguments = json.loads(source)
                                source = (
                                    arguments.get("code") if isinstance(arguments, dict) else None
                                )
                            except ValueError:
                                source = None
                    if isinstance(source, str):
                        nested.update(_nested_tools(source))
        elif harness in {"claude-code", "claude_code"}:
            if kind == "system" and record.get("subtype") == "compact_boundary":
                compactions += 1
            message = record.get("message")
            if kind != "assistant" or not isinstance(message, dict):
                continue
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    add(block.get("name"), block.get("id"), block.get("input"))
        elif harness == "gptme":
            content = record.get("content")
            if record.get("role") != "assistant" or not isinstance(content, str):
                continue
            parsed = (
                markdown_format_calls(content, f"md{index}")
                if markdown
                else tool_format_calls(content)
            )
            for name, call_id, arguments_text in parsed:
                try:
                    arguments = json.loads(arguments_text)
                except ValueError:
                    arguments = None
                add(name, call_id, arguments)
        elif harness == "pi":
            if kind == "compaction":
                compactions += 1
            message = record.get("message")
            if (
                kind == "message"
                and isinstance(message, dict)
                and message.get("role") == "assistant"
            ):
                content = message.get("content")
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "toolCall":
                        add(block.get("name"), block.get("id"), block.get("arguments"))

    return {
        "tool_calls": dict(calls),
        "nested_tool_calls": dict(nested),
        "subagent_spawns": sum(calls[name] + nested[name] for name in _SPAWNS),
        # A Codex version may write both records for one compaction.
        "compactions": compactions or compaction_events,
        "image_views": image_reads + sum(calls[name] + nested[name] for name in _IMAGES),
    }
