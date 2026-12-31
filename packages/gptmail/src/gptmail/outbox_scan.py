"""Bounded outbox scans for reply detection.

``agent_cli`` is well over the repo's source-size threshold, so the bounded scan
lives here. The helpers it needs stay in ``agent_cli`` (and are imported lazily,
because ``agent_cli`` imports this module) so tests that monkeypatch them keep
working.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path


def file_arrival(path: Path) -> datetime | None:
    """Local write time of an inbox file; a reply cannot predate it.

    ``pull`` stamps mtime with receiver-local arrival rather than the sender's
    timestamp, so this is the one local clock bound that survives a sender whose
    clock runs ahead of ours (frontmatter ``timestamp`` and, for pulled mail, the
    inbox filename both carry the sender's clock).
    """
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        return None


def scan_replies(
    outbox_files: list[Path],
    cutoff: datetime | None,
    agents: dict[str, dict[str, str]],
    my_outbox_ids: set[str],
) -> set[tuple[str, str, str]]:
    """Stat the outbox files that can answer a surviving candidate."""
    from .agent_cli import (
        _is_push_reachable,
        _parse_filename_timestamp,
        entry_key,
        meta_of,
        normalize_message_id,
    )

    replied_to: set[tuple[str, str, str]] = set()
    for f in outbox_files:
        if cutoff is not None:
            fn_ts = _parse_filename_timestamp(f.name)
            if fn_ts is not None and fn_ts < cutoff:
                continue
        m = meta_of(f)
        if m and m.get("in_reply_to") and not m.get("receipt_for"):
            recipient = str(m.get("to") or "").strip().lower()
            key = entry_key(agents, recipient, m.get("to_host"))
            if m.get("delivered") is not False or not _is_push_reachable(key, agents):
                replied_to.add(
                    (recipient, str(m["in_reply_to"]), str(m.get("to_host") or "").strip().lower())
                )
        if m and m.get("message_id"):
            my_outbox_ids.add(normalize_message_id(m["message_id"]))
    return replied_to
