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
        items = json.loads(Path(path).read_text()).get("items", {})
    except (OSError, ValueError, AttributeError) as e:
        logger.warning(
            "PM mention ledger unreadable; treating no mentions as PM-owned",
            extra={"path": path, "error": str(e)},
        )
        return None
    return items if isinstance(items, dict) else None


def pm_unclassified(tweet_id: str) -> bool:
    """True when the ledger is readable and the PM detector has not seen this id yet.

    The detector runs less often than this loop polls, so a new trusted-user mention
    reaches the loop first. Holding it until the detector classifies it (session,
    banter, untrusted, stale) is what lets a session answer it. Unconfigured or
    unreadable means no hold.
    """
    items = _ledger_items()
    return items is not None and str(tweet_id) not in items


def pm_owned_mention_ids() -> set[str]:
    """Mention ids that the PM mention ledger routed to a session.

    The ledger path comes from ``TWITTER_PM_MENTIONS_LEDGER``. Unset or missing
    means no ids are owned, so this pipeline behaves as before. A ledger that is
    set but unreadable is logged: the PM detector writes it from another process.
    """
    items = _ledger_items()
    if items is None:
        return set()
    return {
        str(tweet_id)
        for tweet_id, item in items.items()
        if isinstance(item, dict) and item.get("status") == "session"
    }
