"""Ingest lesson-injection events emitted by the Claude Code hook.

The ``match-lessons.py`` Claude Code hook appends one JSON object per injected
lesson to ``$TMPDIR/cc-session-{id}-lessons.jsonl`` (see
``scripts/claude-code-hooks/match-lessons.py::_get_lesson_events_file``).  Until
this module existed the producer ran on every session while nothing ever read
the files back, so ``lesson_events`` never reached a session record.

The filename contract is duplicated from the hook on purpose: the hook must stay
dependency-free, so it cannot import from this package.  ``test_lesson_events``
pins the two implementations together.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Upper bound on events attached to one record. Long sessions inject a few
#: hundred lessons; the cap stops a runaway hook from bloating the ledger.
MAX_LESSON_EVENTS = 500


def lesson_events_path(harness_session_id: str) -> Path:
    """Return the hook's events file for ``harness_session_id``.

    Mirrors ``match-lessons.py::_get_lesson_events_file``.
    """
    tmpdir = Path(os.environ.get("TMPDIR", "/tmp"))
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", harness_session_id)
    return tmpdir / f"cc-session-{safe_id}-lessons.jsonl"


def load_lesson_events(
    harness_session_id: str | None = None,
    *,
    max_events: int = MAX_LESSON_EVENTS,
) -> list[dict[str, Any]]:
    """Load lesson-injection events for a harness session.

    Parameters
    ----------
    harness_session_id:
        The harness-native session id the hook used to name its file — for
        Claude Code, the transcript UUID.  Defaults to ``$CC_SESSION_ID``, which
        the autonomous runner exports before launching the harness, so callers
        running inside the session's process tree need not pass anything.
    max_events:
        Truncate to this many events, keeping the earliest.

    Returns an empty list when the id is unknown or the file is absent; a
    missing file is the normal case for non-Claude-Code harnesses.
    """
    if harness_session_id is None:
        harness_session_id = os.environ.get("CC_SESSION_ID") or ""
    if not harness_session_id:
        return []

    path = lesson_events_path(harness_session_id)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # The hook appends while the session runs, so the trailing line can
            # be mid-write. Skip it rather than dropping the whole file.
            continue
        if isinstance(event, dict):
            events.append(event)

    if len(events) > max_events:
        logger.warning(
            "truncating lesson_events for %s: %d events > max %d",
            harness_session_id,
            len(events),
            max_events,
        )
        events = events[:max_events]
    return events


#: gptme appends per-item receipts to one shared store (opt-in via
#: ``GPTME_LESSONS_ITEM_RECEIPTS_DIR``). Receipts carry the rendered prompt, so the
#: store grows large; a just-finished session's receipts sit at its tail.
#: Measured on a 1.4 GB production store (2026-12-01): one session spans at
#: most 2.3 MB (p90 0.4 MB).
GPTME_RECEIPTS_TAIL_BYTES = 8 * 2**20


def load_gptme_lesson_events(
    logdir: Path,
    *,
    receipts_dir: str | None = None,
    tail_bytes: int = GPTME_RECEIPTS_TAIL_BYTES,
    max_events: int = MAX_LESSON_EVENTS,
) -> list[dict[str, Any]]:
    """Load lessons gptme injected into the session whose log dir is ``logdir``.

    Reads only the tail of ``$GPTME_LESSONS_ITEM_RECEIPTS_DIR/lesson-items.jsonl``
    and maps each item to the Claude Code event shape. Returns ``[]`` when item
    receipts are not enabled, the store is missing, or the session has none.
    """
    directory = receipts_dir or os.environ.get("GPTME_LESSONS_ITEM_RECEIPTS_DIR") or ""
    if not directory:
        return []
    path = Path(directory) / "lesson-items.jsonl"
    # Receipts are keyed by the absolute, unresolved log dir gptme wrote. Accept
    # the caller's path in the forms it can arrive in (relative, or through a
    # symlinked logs dir) instead of silently matching nothing.
    session_ids = {str(logdir), os.path.abspath(logdir), os.path.realpath(logdir)}
    needles = [json.dumps(session_id).encode("utf-8") for session_id in session_ids]
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            start = max(0, fh.tell() - tail_bytes)
            # Back up one byte so a line that begins exactly at ``start`` is not
            # dropped by the partial-line skip below; a boundary inside a line
            # still drops only that line's remainder.
            fh.seek(start - 1 if start else 0)
            if start:
                fh.readline()  # drop the partial first line
            lines = [line for line in fh if any(n in line for n in needles)]
    except OSError:
        return []

    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            receipt = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # A run killed mid-append leaves a line ending inside a multi-byte
            # character; decoding the raw bytes then raises UnicodeDecodeError,
            # which is not a JSONDecodeError. Skip the line, never the session.
            continue
        if not isinstance(receipt, dict) or receipt.get("session_id") not in session_ids:
            continue
        items = receipt.get("items")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not item.get("item_id"):
                continue
            events.append(
                {
                    "lesson_file": item["item_id"],
                    "lesson_name": Path(str(item["item_id"])).stem,
                    "match_type": "keyword",
                    "injection_point": "STEP_PRE",
                    "sequence_order": len(events) + 1,
                    "event_id": receipt.get("event_id"),
                }
            )
    return events[:max_events]
