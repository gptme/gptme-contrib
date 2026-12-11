"""Body fingerprints and dates used by mail duplicate detection."""

import hashlib
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


# A same-thread reply from the same sender with an identical body is only a
# re-delivered copy when its Date is close to the stored one; the same text sent
# again hours later is a new message (gptme/gptme-contrib#3092).
_SAME_THREAD_DUP_WINDOW_S = 3600


def _dedup_date(date_str: str) -> datetime | None:
    """Return a real date for dedup, never a sorting/display fallback."""
    try:
        parsed = parsedate_to_datetime(date_str)
    except (ValueError, TypeError, IndexError, OverflowError):
        return None
    # Zone-less email dates (including -0000) are interpreted as UTC.
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _strip_send_audit(body: str) -> str:
    """Remove only the recognized terminal trailer, preserving the original body."""
    return re.sub(
        r"\n<!-- send-audit: allowlist=(?:default|wildcard|\d+) "
        r"sent_at=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z -->\s*\Z",
        "",
        body,
    )


def _body_dedup_snippet(body: str, *, local_sent: bool = False) -> str:
    """Fingerprint the whole body, ignoring whitespace, for duplicate detection.

    Ignore local send-audit metadata, never arbitrary incoming content. The full
    body is compared (not a prefix): two replies sharing long boilerplate, such as
    an HTML preamble or a confidentiality notice, are different messages.
    """
    if local_sent:
        body = _strip_send_audit(body)
    # Sync removes NULs before storage; compare incoming copies the same way.
    normalized = "".join(body.replace("\0", "").split())
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
