"""Find known addresses in recipient header values, however malformed."""

import re
from collections.abc import Iterable
from email.utils import getaddresses

# Characters that would make a match part of a longer address.
_BEFORE = r"(?<![\w.!#$%&'*+/=?^`{|}~-])"
_AFTER = r"(?![\w-]|\.\w)"


def recipients_among(values: Iterable[str], known: set[str]) -> set[str]:
    """Return the lowercase addresses in ``known`` that ``values`` are addressed to.

    Each value is parsed on its own: strict ``getaddresses`` returns ``[("", "")]``
    for a whole batch when any value miscounts commas, so a malformed Cc would hide
    a valid To. Repeated headers arrive joined with commas, so each comma-separated
    piece is checked too.
    """
    found: set[str] = set()
    for value in values:
        text = value.lower()
        # An open quote in one value can pair with the next one's display name
        # and swallow its address, so match the bracketed form directly.
        found |= {k for k in known if f"<{k}>" in text}
        for piece in (text, *text.split(",")):
            addresses = {addr.strip() for _, addr in getaddresses([piece]) if addr}
            if addresses:
                found |= addresses & known
            elif piece is text:
                # Unparseable value: match its raw text instead, so the caller sees
                # at least what inbound_recipient_role's raw-text fallback sees.
                # Not a blanket match: "undisclosed-recipients:;" parses the same
                # way and is ordinary Bcc'd mail.
                found |= {k for k in known if k in text}
            else:
                # Cutting at a comma can break a good value, so look closer here.
                found |= {k for k in known if re.search(_BEFORE + re.escape(k) + _AFTER, piece)}
    return found
