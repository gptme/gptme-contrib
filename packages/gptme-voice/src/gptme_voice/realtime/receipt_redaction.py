"""What the call archive may persist for a tool call: redacted, never raw."""

from .session_operator import NAMES

# Receipts for these tools omit queries, paths and file content.
REDACTED_TOOL_NAMES = (
    frozenset({"workspace_search", "workspace_read", "web_search"}) | NAMES
)
# subagent_status carries subagent answers and child stdout, which is workspace
# content the subagent read. The archive keeps its status metadata only, as the
# per-call timing record already does ("output text is not in the timing record").
_SUBAGENT_OUTPUT_FIELDS = ("output", "last_output", "progress")


def archived_result(name: str, result: object) -> object:
    """The tool result as the call archive may persist it."""
    if name in REDACTED_TOOL_NAMES:
        return {"redacted": True}
    if name != "subagent_status" or not isinstance(result, dict):
        return result

    def _strip(rows: object) -> object:
        if not isinstance(rows, list):
            return rows
        return [
            {k: v for k, v in row.items() if k not in _SUBAGENT_OUTPUT_FIELDS}
            if isinstance(row, dict)
            else row
            for row in rows
        ]

    archived = dict(result)
    for key in ("pending", "recent_completions"):
        if key in archived:
            archived[key] = _strip(archived[key])
    return archived
