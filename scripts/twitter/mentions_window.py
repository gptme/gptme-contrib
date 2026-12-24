"""Lower bound for the mentions poll, kept out of ``workflow.py``.

X bills a post again on every UTC day it is returned, so an unbounded poll pays
for the same weeks-old mentions daily. ``TWITTER_MENTIONS_MAX_AGE_HOURS`` bounds
that window. This lives in its own module because ``workflow.py`` is already
over the file-size ratchet's threshold: the ratchet allows growth only when the
new code is moved into a new file.

An age window rather than a ``since_id`` cursor: a mention whose draft failed,
or that is held for another pipeline, must be read again on the next poll.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from rich.console import Console
from rich.markup import escape

console = Console()

# The mentions endpoint serves the 800 most recent mentions; a start_time far in
# the past is outside anything it can page back to. Clamp to 30 days so an
# oversized value cannot produce a start_time the endpoint rejects, which would
# fail every poll.
MAX_MENTIONS_AGE_HOURS = 24 * 30


def mentions_window() -> dict[str, datetime]:
    """``start_time`` for the mentions poll, from TWITTER_MENTIONS_MAX_AGE_HOURS.

    Unset or 0 keeps the poll unbounded. A non-integer or negative value also
    falls back to unbounded, but says so, since otherwise the only symptom is
    the bill: ``int("-48")`` parses fine, so without an explicit check a sign
    slip would silently re-bill weeks-old mentions every UTC day. Values above
    MAX_MENTIONS_AGE_HOURS are clamped to it, with a warning.
    """
    raw = os.getenv("TWITTER_MENTIONS_MAX_AGE_HOURS", "0")
    try:
        hours = int(raw)
    except ValueError:
        console.print(
            f"[red]Invalid TWITTER_MENTIONS_MAX_AGE_HOURS={escape(repr(raw))}, "
            "polling mentions unbounded"
        )
        return {}
    if hours < 0:
        console.print(
            f"[red]Invalid TWITTER_MENTIONS_MAX_AGE_HOURS={escape(repr(raw))}, "
            "polling mentions unbounded"
        )
        return {}
    if hours == 0:
        return {}
    if hours > MAX_MENTIONS_AGE_HOURS:
        console.print(
            f"[yellow]TWITTER_MENTIONS_MAX_AGE_HOURS={hours} exceeds "
            f"{MAX_MENTIONS_AGE_HOURS}h, using {MAX_MENTIONS_AGE_HOURS}h"
        )
        hours = MAX_MENTIONS_AGE_HOURS
    return {"start_time": datetime.now(timezone.utc) - timedelta(hours=hours)}
