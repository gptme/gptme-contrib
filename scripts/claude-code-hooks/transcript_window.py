"""Tool-result text and output-window budgeting for lesson matching."""

import re
from collections.abc import Iterable

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def tool_result_text(content: object) -> str:
    """Text of a tool_result ``content``: a string, or a list's text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    return ""


def message_tool_results(content: object) -> list[str]:
    """Texts of every tool_result block in one user message, siblings included."""
    if not isinstance(content, list):
        return []
    return [
        tool_result_text(block.get("content", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def select_window(
    recent: Iterable[list[str]], max_chars_per_message: int, max_total_chars: int
) -> str:
    """Join the retained tool-result texts, oldest first, under both caps.

    Complete reminders are stripped from each result before slicing: otherwise
    the slice can remove the closing tag and leave injected lesson text in the
    next match query (gptme-contrib#341, #2515). The total budget is allocated
    newest-first, including separators, so earlier long siblings cannot hide
    the latest output. Each result keeps its prefix (a tail slice would drop
    error headers), and the selection is returned in transcript order.
    """
    cleaned = (
        _REMINDER_RE.sub("", text)[:max_chars_per_message]
        for results in reversed(list(recent))
        for text in reversed(results)
    )
    selected: list[str] = []
    remaining = max_total_chars
    for text in cleaned:
        available = remaining - bool(selected)
        if available <= 0:
            break
        if text.strip():
            selected.append(text[:available])
            remaining = available - len(selected[-1])
    return "\n".join(reversed(selected))
