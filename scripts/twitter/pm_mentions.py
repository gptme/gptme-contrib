"""Mentions the PM mention ledger routed to a full session."""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def pm_owned_mention_ids() -> set[str]:
    """Mention ids that the PM mention ledger routed to a session.

    The ledger path comes from ``TWITTER_PM_MENTIONS_LEDGER``. Unset or missing
    means no ids are owned, so this pipeline behaves as before. A ledger that is
    set but unreadable is logged: the PM detector writes it from another process.
    """
    path = os.environ.get("TWITTER_PM_MENTIONS_LEDGER")
    if not path:
        return set()
    try:
        items = json.loads(Path(path).read_text()).get("items", {})
    except (OSError, ValueError, AttributeError) as e:
        logger.warning(
            "PM mention ledger unreadable; treating no mentions as PM-owned",
            extra={"path": path, "error": str(e)},
        )
        return set()
    if not isinstance(items, dict):
        return set()
    return {
        str(tweet_id)
        for tweet_id, item in items.items()
        if isinstance(item, dict) and item.get("status") == "session"
    }
