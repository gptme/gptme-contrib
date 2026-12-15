"""Conservative source classification for local prompt analysis."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .pi import active_pi_records
from .signals import detect_format, parse_trajectory
from .transcript import _is_injected_context

INJECTED = re.compile(
    r"^(?:# AGENTS\.md instructions for |<(?:environment_context|system-reminder|task-notification|"
    r"local-command-[\w-]+|command-name|command-message|subagent_notification|turn_aborted|"
    r"teammate-message|tool_result|permissions instructions)\b|This session is being continued from a previous conversation)"
)


@dataclass
class Prompt:
    harness: str
    source: str
    text: str
    timestamp: str | None
    model: str = ""
    evidence: str = ""
    question: str = ""
    pasted_words: int = 0


def _text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        b["text"]
        for b in content
        if isinstance(b, dict)
        and b.get("type") in ("text", "input_text", "output_text")
        and isinstance(b.get("text"), str)
    ).strip()


def _timestamp(row: dict) -> str | None:
    sent = row.get("sentAtMs")
    if isinstance(sent, (float, int)):
        try:
            return datetime.fromtimestamp(sent / 1000, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return row.get("timestamp") or row.get("created_at")


def _claude_source(r: dict) -> tuple[str, str]:
    origin = r.get("origin") or {}
    kind = origin.get("kind") if isinstance(origin, dict) else None
    turn, source = r.get("turnOrigin"), r.get("promptSource")
    if r.get("isSidechain") or r.get("agentId"):
        return "agent", "child"
    if (
        r.get("isCompactSummary")
        or r.get("isMeta")
        or r.get("scheduledTaskId")
        or source == "system"
        or turn in ("task_notification", "scheduled", "peer", "auto_continuation")
    ):
        return "injected", "metadata"
    if source == "sdk" or turn == "sdk" or r.get("entrypoint") == "sdk-cli":
        return "automation", "sdk"
    if turn == "human" or kind == "human":
        return "human", "origin"
    if source == "typed":
        return "likely", "typed"
    return "unknown", "unmarked"


def _codex_source(payload: dict, interactive: bool) -> tuple[str, str]:
    meta = payload.get("internal_chat_message_metadata_passthrough") or {}
    provenance = {
        (b.get("provenance") or {}).get("type")
        for b in meta.get("content_item_metadata", [])
        if isinstance(b, dict)
    }
    if provenance and provenance != {"user"}:
        return ("unknown", "mixed") if "user" in provenance else ("injected", "metadata")
    if not interactive:
        return "unknown", "noninteractive"
    if provenance == {"user"}:
        return "human", "provenance"
    return "likely", "interactive"


def _calls(name: str, args: dict, model: str, harness: str, ts: str | None) -> Prompt | None:
    if name in (
        "Agent",
        "Task",
        "spawn_agent",
        "followup_task",
        "send_input",
        "send_message",
        "subagent",
    ):
        text = _text(args.get("prompt") or args.get("message") or args.get("task"))
        if text:
            category = (
                "delegated"
                if name in ("spawn_agent", "Agent", "Task", "subagent")
                else "agent_message"
            )
            if re.fullmatch(r"[a-zA-Z0-9_+/=-]{64,}", text):
                return Prompt(harness, category + "_opaque", "", ts, model or "unknown", name)
            return Prompt(harness, category, text, ts, model or "unknown", name)
    return None


def read_prompts(path: Path, excluded: Counter[str]) -> Iterator[Prompt]:
    rows = parse_trajectory(path)
    fmt = detect_format(rows)
    harness = "claude-code" if fmt == "claude_code" else fmt
    if fmt == "pi":
        rows = active_pi_records(rows)
    if fmt not in ("claude_code", "gptme", "pi", "agy", "codex"):
        raise ValueError("Unsupported transcript")
    model = ""
    interactive = False
    question = ""
    pending_question = ""
    asked: dict[str, str] = {}
    seen = set()
    for r in rows:
        kind = r.get("type")
        ts = _timestamp(r)
        msg = r.get("message") or {}
        text = ""
        source, evidence = "unknown", "unmarked"
        assistant = False
        if fmt == "claude_code":
            if kind not in ("user", "assistant"):
                continue
            if r.get("uuid") and r["uuid"] in seen:
                continue
            seen.add(r.get("uuid"))
            assistant = kind == "assistant"
            source, evidence = _claude_source(r)
        elif fmt == "codex":
            msg = r.get("payload") or {}
            if kind in ("session_meta", "turn_context"):
                model = msg.get("model") or model
                if kind == "session_meta":
                    interactive = msg.get("source") in ("cli", "vscode") or (
                        not msg.get("source") and msg.get("originator") == "codex-tui"
                    )
                continue
            if kind != "response_item":
                continue
            if msg.get("type") in ("function_call", "custom_tool_call"):
                question = ""
            if msg.get("type") == "function_call":
                try:
                    args = json.loads(msg.get("arguments") or "{}")
                except (ValueError, TypeError):
                    continue
                if isinstance(args, dict) and msg.get("name") in (
                    "request_user_input_async",
                    "request_user_input",
                ):
                    pending_question = " ".join(
                        _text(q.get("title") or q.get("question"))
                        for q in args.get("questions", [])
                        if isinstance(q, dict)
                    )
                call = (
                    _calls(msg.get("name", ""), args, model, harness, ts)
                    if isinstance(args, dict)
                    else None
                )
                if call:
                    yield call
                continue
            if msg.get("type") != "message" or msg.get("role") not in ("assistant", "user"):
                continue
            assistant = msg.get("role") == "assistant"
            source, evidence = _codex_source(msg, interactive)
        elif fmt == "agy":
            if kind not in ("USER_INPUT", "PLANNER_RESPONSE"):
                continue
            msg = r
            assistant = kind == "PLANNER_RESPONSE"
            source, evidence = "likely", "user-input"
        else:
            if fmt == "gptme":
                msg = r
            elif kind != "message":
                continue
            if msg.get("role") not in ("user", "assistant"):
                continue
            assistant = msg.get("role") == "assistant"
            if msg.get("hide") or msg.get("synthetic"):
                source, evidence = "injected", "hidden"
        content = msg.get("content")
        text = _text(content)
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if assistant:
            model = msg.get("model") or (msg.get("metadata") or {}).get("model") or model
            if text or (msg.get("metadata") or {}).get("tool_calls"):
                question = ""
            if (
                text
                and source not in ("injected", "agent")
                and not (msg.get("metadata") or {}).get("tool_calls")
            ):
                # A question mark is weak evidence. Only use the last visible
                # sentence, never a reasoning block or a tool argument.
                tail = text.rsplit("</think>", 1)[-1].rsplit("</thinking>", 1)[-1].strip()
                if tail.endswith("?") and not re.search(r"<think(?:ing)?>", tail):
                    question = re.split(r"(?<=[.!])\s+", tail.splitlines()[-1])[-1][-300:]
            for b in blocks:
                if b.get("type") in ("tool_use", "toolCall"):
                    question = ""
                    if b.get("name") == "AskUserQuestion" and b.get("id"):
                        asked[b["id"]] = " ".join(
                            _text(q.get("question"))
                            for q in (b.get("input") or {}).get("questions", [])
                            if isinstance(q, dict)
                        )
                    call = _calls(
                        b.get("name", ""),
                        b.get("input") or b.get("arguments") or {},
                        model,
                        harness,
                        ts,
                    )
                    if call:
                        yield call
            continue
        if any(b.get("type") == "tool_result" for b in blocks):
            for block in blocks:
                key = block.get("tool_use_id")
                if (
                    key in asked
                    and not block.get("is_error")
                    and source not in ("injected", "automation", "agent")
                ):
                    yield Prompt(
                        harness,
                        "reply",
                        "",
                        ts,
                        evidence="question_result",
                        question=asked.pop(key),
                    )
                    question = ""
            excluded["tool_result"] += 1
            if not text:
                continue
        if not text:
            excluded["no_text"] += 1
            continue
        if INJECTED.match(text) or _is_injected_context(text):
            source, evidence = "injected", "format"
        if source in ("injected", "automation", "agent"):
            excluded[source] += 1
            continue
        if text.startswith("<send_user_message_question_reply>") and source in ("human", "likely"):
            # An async reply can arrive after more messages and tool calls.
            # Use only the echoed questions, never the serialized answers.
            raw = text.removeprefix("<send_user_message_question_reply>").split(
                "</send_user_message_question_reply>", 1
            )[0]
            try:
                replies = json.loads(raw)
            except ValueError:
                replies = []
            echoed = (
                " ".join(
                    _text(entry.get("question")) for entry in replies if isinstance(entry, dict)
                ).strip()
                if isinstance(replies, list)
                else ""
            )
            yield Prompt(
                harness, "reply", "", ts, evidence="structured", question=echoed or pending_question
            )
            pending_question = ""
        else:
            # New Claude Code logs wrap pastes with numbered opening and
            # closing tags. Keep the submission, omit those words from style.
            paste = r"<pasted_content\b[^>]*>.*?(?:</pasted_content\b[^>]*>|$)"
            typed = re.sub(paste, " ", text, flags=re.DOTALL).strip()
            pasted_words = sum(
                len(re.findall(r"\w+", re.sub(r"</?pasted_content\b[^>]*>", "", chunk)))
                for chunk in re.findall(paste, text, re.DOTALL)
            )
            yield Prompt(
                harness,
                source,
                typed,
                ts,
                evidence=evidence,
                question=question,
                pasted_words=pasted_words,
            )
        question = ""
