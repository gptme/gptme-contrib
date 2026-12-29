"""Tool calls in gptme ``conversation.jsonl`` assistant messages, as the ledger reads them.

Which text is a call is decided by ``transcript.parse_gptme_toolcalls``. This
module gives every call an id and pairs calls with their results.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from gptme_sessions.transcript import fenced_blocks, parse_gptme_toolcalls, runs_legacy_fences
from gptme_sessions.transcript_source import gptme_parts

# Tools whose block text is a command line.
_COMMAND_TOOLS = frozenset({"shell", "gh", "tmux"})
_FILE_TOOLS = frozenset({"save", "append", "patch", "write", "edit"})
_RAW_PATH_RE = re.compile(r'"path"\s*:\s*"([^"]+)"')


@dataclass(frozen=True)
class GptmeCall:
    """One call. ``call_id`` is synthetic when gptme wrote none (fences, XML)."""

    tool: str
    call_id: str
    args: dict[str, Any]
    has_own_id: bool = False

    @property
    def command(self) -> str:
        """The command line a ``shell``/``gh``/``tmux`` call gives, with ``gh`` in front."""
        command = self.args.get("command")
        if not isinstance(command, str) or not command:
            return ""
        return "gh " + command.removeprefix("gh ") if self.tool == "gh" else command


def _args(tool: str, raw: dict[str, Any]) -> dict[str, Any]:
    """``raw`` with a block's text under the argument name the tool uses."""
    if set(raw) == {"raw"}:
        # Malformed JSON that gptme repaired: a file it wrote is still named there.
        path = _RAW_PATH_RE.search(raw["raw"]) if tool in _FILE_TOOLS else None
        return {**raw, "path": path.group(1)} if path else raw
    if "content" not in raw or "path" in raw:
        return raw
    body = str(raw["content"])
    if tool in _COMMAND_TOOLS:
        # ```gh pr create --title x``` has its command on the fence line.
        return {"command": "\n".join(filter(None, [" ".join(raw.get("args", [])), body]))}
    if tool == "ipython":
        return {"code": body}
    if tool == "read" and raw.get("args"):
        return {**raw, "path": " ".join(raw["args"])}
    return raw


def message_calls(msg: dict, id_prefix: str) -> tuple[list[GptmeCall], list[str]]:
    """``(calls, stamped_ids)`` of an assistant message.

    ``stamped_ids[n]`` is the id of the call whose results carry
    ``metadata["tool_call"] == n`` (see ``result_call_index``). It is empty if
    that cannot be known: the message has a closed block with a tag that is not
    a known tool, which a plugin or alias may have run, or it mixes XML calls
    with others, of which gptme runs only one kind.
    """
    if not isinstance(msg.get("content"), str):
        return [], []
    # gptme does not run a call drafted inside its thinking, nor count it in the stamps.
    content = gptme_parts(msg)[0]
    raw_calls = parse_gptme_toolcalls(
        content, legacy_fences=runs_legacy_fences(msg.get("timestamp"))
    )
    if not raw_calls:
        return [], []
    calls: list[GptmeCall] = []
    fenced: list[str] = []
    native: list[str] = []
    xml: list[str] = []
    for i, raw in enumerate(raw_calls):
        call_id = raw["call_id"] or f"{id_prefix}-{i}"
        if raw["call_id"]:
            native.append(call_id)
        elif content[raw["start"]] == "<":
            xml.append(call_id)
        else:
            fenced.append(call_id)
        tool = raw["tool_name"]
        calls.append(GptmeCall(tool, call_id, _args(tool, raw["tool_input"]), bool(raw["call_id"])))
    if len(fenced_blocks(content)) != len(fenced):
        return calls, []
    if xml:
        return calls, [] if fenced or native else xml
    # gptme runs a message's fenced calls before its native ones.
    return calls, fenced + native


def result_call_index(msg: dict) -> int | None:
    """Index of the call a gptme tool result belongs to.

    gptme stamps a tool's own output with ``metadata["tool_call"]``, the call's
    position among the tool calls of its assistant message. Hook messages are
    not stamped.
    """
    meta = msg.get("metadata")
    index = meta.get("tool_call") if isinstance(meta, dict) else None
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        return index
    return None
