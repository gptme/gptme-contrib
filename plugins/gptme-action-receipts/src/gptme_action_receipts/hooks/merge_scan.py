"""The ``gh ... merge`` fallback pattern of the scope gate.

It finds merges the shell walk could not parse (``ssh host 'gh ... pr merge'``).
Kept out of ``scope_gate`` so that file stays under the size ratchet.
"""

from __future__ import annotations

import re

from gptme_action_receipts.hooks.shell_text import _UNRESOLVED

# One shell word of the merge fallback: a run of segments. A segment is a
# double-quoted part (spaces, escaped quotes and newlines allowed), a single-quoted
# part, a backslash escape, or plain characters (``"a b"'c d'e``, ``\\-R``).
_MERGE_ARG = r"(?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|\\.|[^\s\"'\\])+"
# A word that can lead the command: a flag, or an expansion that may hide the
# subcommand. A flag's value must NOT look like one (the lookahead): if a word
# could be both a flag and the previous flag's value, the run of ``-x`` words in
# ``gh -x -x -x ...`` splits 2^N ways and a no-merge command hangs the hook.
_MERGE_LEAD_START = r"[\"'\\]*[-$`]"
_MERGE_LEAD = rf"(?={_MERGE_LEAD_START}){_MERGE_ARG}"
# A value is never the subcommand word that follows the leading words.
_MERGE_VALUE = rf"(?!{_MERGE_LEAD_START})(?!(?:pr|stack|ext|extensions?)\s){_MERGE_ARG}"
# The leading words are matched atomically (lookahead plus backreference; the
# ``(?>...)`` form needs Python 3.11): the lazy prefix after them also accepts
# plain flags, so a backtracking split of one run between the two is quadratic.
MERGE_LEADING = (
    r"(?=(?P<lead>(?:"
    + _MERGE_LEAD
    + r"\s+(?:"
    + _MERGE_VALUE
    + r"\s+)?|\\\r?\n[ \t]*)*))(?P=lead)"
)

# Every ``gh`` restarts the scan, so it is quadratic in the worst case. Text with
# no ``merge`` word is not scanned; text past MAX_SCAN_CHARS that names ``gh``
# and ``merge`` is denied unscanned (fail closed).
MAX_SCAN_CHARS = 4096
_MERGE = re.compile(r"\bmerge\b", re.IGNORECASE)
_GH = re.compile(r"\bgh\b", re.IGNORECASE)


def skip(text: str) -> list[tuple[str, str]] | None:
    """The actions to record instead of scanning ``text``, or ``None`` to scan."""
    if not _MERGE.search(text):
        return []
    if len(text) > MAX_SCAN_CHARS and _GH.search(text):
        return [("merge_repos", _UNRESOLVED.format("merge text too long to scan"))]
    return None


# ``gh`` (or ``gh-stack``) then the leading words, then the subcommand and ``merge``.
MERGE_FALLBACK_PATTERN = (
    r"\bgh(?:-stack|\s+"
    + MERGE_LEADING
    + r"(?:(?:[^\s;|&'\"`()\\]+[^\S\n]+|\\\r?\n[ \t]*)*?pr|(?:ext|extension|extensions)\s+exec\s+stack|stack))\s+merge\b"
)
