"""Mentions the PM mention ledger routed to a full session."""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _ledger_items() -> dict | None:
    """The ledger's ``items`` dict, or None when unconfigured or unreadable."""
    path = os.environ.get("TWITTER_PM_MENTIONS_LEDGER")
    if not path:
        return None
    try:
        items = json.loads(Path(path).read_text(encoding="utf-8")).get("items", {})
    except (OSError, ValueError, AttributeError) as e:
        logger.warning(
            "PM mention ledger unreadable; treating no mentions as PM-owned",
            extra={"path": path, "error": str(e)},
        )
        return None
    return items if isinstance(items, dict) else None


def pm_defers(tweet_id: str, hold_if_unclassified: bool) -> bool:
    """True when the PM pipeline owns this mention, so this loop must not reply.

    One ledger read decides both cases, so a detector write between two reads
    cannot slip a session-routed id past both. Owned: the ledger marks the id
    ``session``. Held: ``hold_if_unclassified`` and the detector has not seen the id
    yet. The detector runs less often than this loop polls, so a new trusted-user
    mention reaches the loop first; holding it until the detector classifies it
    (session, banter, untrusted, stale) lets a session answer it. Unconfigured or
    unreadable ledger means no deferral.
    """
    items = _ledger_items()
    if items is None:
        return False
    item = items.get(str(tweet_id))
    if item is None:
        return hold_if_unclassified
    return isinstance(item, dict) and item.get("status") == "session"
