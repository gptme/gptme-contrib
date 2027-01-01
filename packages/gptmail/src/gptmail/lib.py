"""Core library for the email-based message system.

This module provides the AgentEmail class which handles all email operations for
AI agent communication, including:
- Composing, sending, and receiving emails
- Managing email folders (inbox, sent, archive, drafts)
- Tracking conversation threads and reply states
- Syncing with external maildir sources (Gmail via mbsync)
- Rate limiting and duplicate detection
- Converting between markdown and MIME formats

The email system uses markdown files for storage, making emails version-controllable
and human-readable while supporting full MIME features including HTML rendering.

Example:
    Initialize and send an email::

        from gptmail.lib import AgentEmail

        agent = AgentEmail("/path/to/workspace", "agent@example.com")
        msg_id = agent.compose(
            to="user@example.com",
            subject="Test",
            content="Hello world!"
        )
        agent.send(msg_id)

    Check for unreplied emails::

        unreplied = agent.get_unreplied_emails()
        for email in unreplied:
            print(f"Need to reply to: {email.subject} from {email.sender}")
"""

import email.charset
import errno
import hashlib
import html
import inspect
import logging
import os
import re
import subprocess
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone
from email import message_from_bytes
from email.errors import HeaderParseError
from email.header import Header, decode_header
from email.message import EmailMessage, Message
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.policy import default
from email.utils import (
    format_datetime,
    formataddr,
    getaddresses,
    parseaddr,
    parsedate_to_datetime,
)
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, NamedTuple, Tuple

import markdown

from gptmail.body_parts import body_parts, carries_more_than_text, is_attached, mime_digest
from gptmail.communication_utils.outbound_redact import guard_outbound
from gptmail.communication_utils.private_io import open_private, write_private_text
from gptmail.communication_utils.rate_limiting.limiters import RateLimiter
from gptmail.communication_utils.state.locks import FileLock, LockError
from gptmail.communication_utils.state.tracking import (
    ConversationTracker,
    MessageInfo,
    MessageState,
)
from gptmail.dedup import (
    _SAME_THREAD_DUP_WINDOW_S,
    _body_dedup_snippet,
    _dedup_date,
    _strip_send_audit,
)
from gptmail.from_header import single_sender
from gptmail.mail_text import (
    add_notes,
    BODY_TYPE_HEADER,
    as_mime,
    not_stored_notes,
    widen_nested_lists,
    without_notes,
)
from gptmail.maildir_headers import IMPORT_POLICY, generated_message_id, imported_from_headers
from gptmail.message_ids import bare_message_id, header_message_ids
from gptmail.recipient_match import recipients_among

logger = logging.getLogger(__name__)

# Covers a full send under the lock: up to 60s rate-limit wait + 30s msmtp timeout.
SEND_LOCK_TIMEOUT = 120.0

# Use quoted-printable instead of base64 for UTF-8 email parts.
# Base64-encoded multipart emails are more likely to trigger spam filters.
_utf8_qp = email.charset.Charset("utf-8")
_utf8_qp.body_encoding = email.charset.QP

# Sidecar record of filenames sent by this instance (see _record_local_send).
_LOCAL_SENT_RECORD = ".local-sent"


class _HTMLTextCollector(HTMLParser):
    """Collect another scan representation without markup separating literals."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _is_html(text: str) -> bool:
    """Detect if text content is already HTML."""
    stripped = text.strip().lower()
    return stripped.startswith(("<html", "<!doctype"))


def _format_address_header(value: str) -> str:
    """Build an RFC 5322-valid address-header value from ``Name <addr>`` entries.

    A raw ``"Recipient Name <recipient@example.com>"`` assigned directly to an email
    header is mishandled by Python's serializer when the display name is
    non-ASCII: the *entire* string is treated as one non-ASCII phrase and
    RFC2047-encoded, producing a header with no parseable addr-spec (e.g.
    ``To: =?utf-8?b?...?=``) — which makes the message undeliverable while still
    being accepted by the SMTP envelope.

    This splits each mailbox into ``(display-name, addr-spec)`` and re-joins with
    :func:`email.utils.formataddr`, which RFC2047-encodes only the name and keeps
    ``<addr>`` intact. A mailbox without a display name stays a bare address.

    Parses with :func:`email.utils.getaddresses`, as the send path does for the
    msmtp recipients, so the header names every mailbox that gets delivery.
    """
    mailboxes = getaddresses([value])
    if not mailboxes or not all(addr for _, addr in mailboxes):
        # Unparseable: return input untouched so the caller's downstream
        # handling still applies.
        return value
    # formataddr handles RFC2047 encoding of a non-ASCII name itself.
    return ", ".join(formataddr((name, addr)) if name else addr for name, addr in mailboxes)


# Envelope headers that survive BCC stripping. Gmail's IMAP copy of a blind
# copy has Delivered-To set to the agent and no Bcc header.
_ENVELOPE_RECIPIENT_HEADERS = (
    "Delivered-To",
    "X-Original-To",
    "Envelope-To",
    "X-Envelope-To",
)

# A message can carry several of these, one per recipient or delivery hop, and
# every value is a recipient.
_RECIPIENT_HEADERS = ("To", "Cc", "Bcc", *_ENVELOPE_RECIPIENT_HEADERS)
_CANONICAL_RECIPIENT_HEADER = {name.lower(): name for name in _RECIPIENT_HEADERS}

# Headers preserved when importing a maildir message into markdown. Recipient
# provenance must survive sync or get_unreplied_emails cannot see a BCC.
_SYNC_HEADERS = (
    "MIME-Version",
    "From",
    "Reply-To",
    "To",
    "Cc",
    "Bcc",
    *_ENVELOPE_RECIPIENT_HEADERS,
    "Date",
    "Subject",
    "Message-ID",
    "In-Reply-To",
    "References",
    "Content-Type",
    # The receiving MTA's verdicts (see _receiver_auth_results). Kept so the
    # agent and get_unreplied_emails can see a forged From that failed SPF/DMARC.
    "Authentication-Results",
)

# Headers added to _SYNC_HEADERS after mail had already been stored. A copy
# written by an older version lacks them, so their absence there is no conflict.
_LATE_SYNC_HEADERS = (
    "X-Gptmail-Mime-Digest",
    BODY_TYPE_HEADER,
    "Reply-To",
    "Cc",
    "Bcc",
    *_ENVELOPE_RECIPIENT_HEADERS,
    "Authentication-Results",
)


def _joined_to(email_msg: Message) -> str:
    """The ``To`` value as ``AgentEmail._parse_headers`` reads it from a stored copy."""
    return ", ".join(v for v in map(_single_line_header, email_msg.get_all("To", [])) if v)


def _same_stored_message(stored: str, incoming: str) -> bool:
    """Whether ``incoming`` is the message already stored as ``stored``.

    True when they are equal, or differ only by ``_LATE_SYNC_HEADERS`` that
    ``stored`` lacks entirely. A late header present in both must match, except
    that older versions stored only the first value of a repeated recipient header.
    """
    if stored == incoming:
        return True
    stored_head, stored_sep, stored_body = stored.partition("\n\n")
    head, sep, body = incoming.partition("\n\n")
    # Without a separator the header block cannot be told apart from the body.
    if not (stored_sep and sep):
        return False
    if body != stored_body:
        return False
    stored_names = Counter(line.partition(":")[0].lower() for line in stored_head.split("\n"))
    absent = {name.lower() for name in _LATE_SYNC_HEADERS} - stored_names.keys()
    kept = []
    seen: set[str] = set()
    for line in head.split("\n"):
        name = line.partition(":")[0].lower()
        first_only = name in _CANONICAL_RECIPIENT_HEADER and stored_names[name] == 1
        if name in absent or (first_only and name in seen):
            continue
        seen.add(name)
        kept.append(line)
    return "\n".join(kept) == stored_head


_AUTH_RESULT_RE = re.compile(r"^\s*(spf|dkim|dmarc)\s*=\s*([a-z]+)(?=\s|$)", re.IGNORECASE)


def _authentication_clauses(value: str) -> list[str]:
    """Split result clauses, ignoring RFC comments and quoted property values.

    A semicolon inside either is data, not a new method. Comments can nest and
    both comments and quoted strings allow backslash-escaped delimiters.
    """
    clauses = []
    current: list[str] = []
    depth = 0
    quoted = False
    escaped = False
    for char in value:
        if escaped:
            escaped = False
            continue
        if char == "\\" and (depth or quoted):
            escaped = True
        elif depth:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
        elif quoted:
            if char == '"':
                quoted = False
        elif char == "(":
            depth = 1
            current.append(" ")
        elif char == '"':
            quoted = True
            current.append(" ")
        elif char == ";":
            clauses.append("".join(current))
            current = []
        else:
            current.append(char)
    clauses.append("".join(current))
    return clauses


def _authserv_id(auth_results: str) -> str:
    """Return the lowercased authserv-id, or "" when the value omits it."""
    first = _authentication_clauses(auth_results)[0]
    if _AUTH_RESULT_RE.match(first):
        return ""
    words = first.split()
    return words[0].lower() if words else ""


def _receiver_auth_results(values: list[str]) -> list[str]:
    """Select the receiving MTA's ``Authentication-Results`` instances.

    ``values`` is in header order. The receiver prepends its headers, so these
    are the topmost instance and any other one carrying the same authserv-id.
    """
    if not values:
        return []
    receiver = _authserv_id(values[0])
    return [values[0], *(v for v in values[1:] if _authserv_id(v) == receiver)]


def _authentication_verdicts(auth_results: str) -> dict[str, set[str]]:
    verdicts: dict[str, set[str]] = {}
    for clause in _authentication_clauses(auth_results):
        # An authserv-id clause never matches: it cannot contain "=".
        match = _AUTH_RESULT_RE.match(clause)
        if match:
            method, result = match.groups()
            verdicts.setdefault(method.lower(), set()).add(result.lower())
    return verdicts


def authentication_failed(*auth_results: str) -> bool:
    """Whether ``Authentication-Results`` shows a forged/unauthenticated From.

    Takes every instance of the header, topmost first. True when any of the
    receiving MTA's instances reports ``dmarc=fail``, or reports
    ``spf=fail/softfail`` while the topmost one lacks ``dmarc=pass``. Only the
    topmost can excuse a failure (for example SPF after forwarding), because a
    lower instance may be sender-supplied. A bare DKIM pass does not establish
    alignment with From. This is a negative filter, not proof that the sender is
    authenticated.
    """
    verdicts = [_authentication_verdicts(v) for v in _receiver_auth_results(list(auth_results))]
    if not verdicts:
        return False
    if any("fail" in v.get("dmarc", set()) for v in verdicts):
        return True
    spf_failed = any({"fail", "softfail"} & v.get("spf", set()) for v in verdicts)
    return spf_failed and "pass" not in verdicts[0].get("dmarc", set())


_HEADER_LINE_BREAK_RE = re.compile(r"[\r\n]+")


def _single_line_header(value: object) -> str:
    """Collapse line breaks in a decoded header value to single spaces.

    An RFC 2047 encoded-word can decode to CR or LF. Written verbatim into the
    markdown header block, that line break would start a forged header (e.g. a
    ``To:`` naming the agent) or end the block early, pushing Message-ID and
    In-Reply-To into the body. Read-back uses universal newlines, so a lone CR
    is a line break too.

    The result is also stripped: a folded header (``Message-ID:\r\n <id>``,
    common from Exchange/Outlook) unfolds to a value with leading whitespace,
    which would otherwise end up in the stored filename and Subject.
    """
    return _HEADER_LINE_BREAK_RE.sub(" ", str(value)).strip()


def _outgoing_header(name: str, value: str) -> str:
    """Return ``value`` without outer line breaks; refuse one with a break inside.

    A draft is text with one header per line, and the last ``To:`` or ``From:``
    wins when it is read back for sending. Joining the lines instead would hide
    a wrong recipient, so the caller gets an error.
    """
    value = value.strip("\r\n")
    if _HEADER_LINE_BREAK_RE.search(value):
        raise ValueError(f"{name} must not contain a line break")
    return value


def _header_values_ci(headers: dict[str, str], names: tuple[str, ...]) -> list[str]:
    """Return header values matching ``names``, case-insensitively."""
    lookup = {key.lower(): value for key, value in headers.items()}
    return [
        lookup[name.lower()] for name in names if name.lower() in lookup and lookup[name.lower()]
    ]


def _header_mentions_agent(values: list[str], own_emails: tuple[str, ...]) -> bool:
    """True if any address in ``values`` is one of the agent's own addresses."""
    if not values or not own_emails:
        return False
    # ASCII-only fold, as for the sender allowlist: `str.lower()` maps e.g.
    # U+212A KELVIN SIGN onto `k`, so a different mailbox would match.
    addrs = {_ascii_lower(addr) for _, addr in getaddresses(values) if addr}
    if addrs:
        return bool(addrs.intersection(own_emails))
    blob = _ascii_lower(" ".join(values))
    return any(own in blob for own in own_emails)


def inbound_recipient_role(headers: dict[str, str], own_emails: tuple[str, ...]) -> str | None:
    """Classify how a message was addressed to the agent.

    Inspects header fields only — a ``To:`` line in the body is not evidence.

    Returns:
        ``"to"``: agent is in To (normal auto-reply).
        ``"cc"``: agent is in Cc and not To (private triage, no auto-reply).
        ``"bcc"``: agent is in Bcc and not To/Cc (private auto-reply).
        ``"envelope"``: transport stripped Bcc; Delivered-To / X-Original-To /
            Envelope-To names the agent (private auto-reply).
        ``None``: no inbound recipient provenance for the agent.
    """
    if not own_emails:
        return "to"
    if _header_mentions_agent(_header_values_ci(headers, ("To",)), own_emails):
        return "to"
    if _header_mentions_agent(_header_values_ci(headers, ("Cc",)), own_emails):
        return "cc"
    if _header_mentions_agent(_header_values_ci(headers, ("Bcc",)), own_emails):
        return "bcc"
    if _header_mentions_agent(_header_values_ci(headers, _ENVELOPE_RECIPIENT_HEADERS), own_emails):
        return "envelope"
    return None


def quarantined_recipient_hit(headers: dict[str, str]) -> str | None:
    """Return the quarantined recipient this message was addressed to, if any.

    Quarantine is **recipient**-scoped and matches the raw address, so plus-tags
    are significant. It is deliberately independent of the sender allowlist: a
    notice from an allowlisted or machine sender still may not be ingested,
    because allowlisting a sender is not consent to pull a bearer credential
    (e.g. a managed canary's per-token management URL) into a model's context.

    Configured with ``EMAIL_QUARANTINE_RECIPIENTS``; unset means no quarantine,
    which keeps this a strict no-op for every existing deployment.
    """
    raw = os.getenv("EMAIL_QUARANTINE_RECIPIENTS", "")
    quarantine = {entry.strip().lower() for entry in raw.split(",") if "@" in entry}
    if not quarantine:
        return None
    hits = recipients_among(_header_values_ci(headers, _RECIPIENT_HEADERS), quarantine)
    return min(hits, default=None)


def fix_list_spacing(markdown_text: str) -> str:
    """
    Add blank lines before lists if missing.

    This ensures the markdown library recognizes lists properly.
    Only adds a blank line before the first item of each list.

    Indented content that belongs to the current item (wrapped text, a
    fenced code block, ...) keeps the list context, so the next item is not
    treated as the start of a new list. Inserting a blank line there would
    make the list loose and wrap every ``<li>`` in ``<p>``.

    Args:
        markdown_text: The markdown text to process

    Returns:
        The markdown text with proper list spacing
    """
    lines = markdown_text.split("\n")
    result = []
    prev_was_list = False
    fence = ""  # opening fence marker while inside a code block
    fence_indented = False  # opener was indented, so it belongs to an item
    in_ordered_item = False  # previous line is an ordered item or its wrap

    for i, line in enumerate(lines):
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if fence or marker:
            # A fence closes only on the same character, at least as long as
            # the opener, with nothing but whitespace after it; a "~~~" or
            # "``` python" line inside a ``` block is code.
            if not fence:
                fence = marker.group(1)  # type: ignore[union-attr]
                fence_indented = bool(line[:1].isspace())
            elif (
                marker
                and marker.group(1)[0] == fence[0]
                and len(marker.group(1)) >= len(fence)
                and not marker.group(2).strip()
            ):
                fence = ""
                # An unindented fence is top-level code, which ends any list;
                # a fence indented under an item belongs to that item, so the
                # list context survives it. Blank and code lines *inside* the
                # block must not touch the list state either — an indented
                # block containing a blank line otherwise ended the list and
                # got the next item's ordinal escaped (#2264).
                if not fence_indented:
                    in_ordered_item = False
                    prev_was_list = False
            result.append(line)
            continue

        # A hard-wrapped line that happens to start with "2023. " is not a
        # list item. Python-Markdown would still parse it as one, swallowing
        # the number (a sentence ending "11.4 in\n  2023. It was ..." rendered
        # as "11.4 in" plus a new bullet "It was ..."). CommonMark only lets
        # "1." interrupt a paragraph; do the same by escaping the dot unless
        # it is "1." or the line above is an ordered item (or its wrapped
        # continuation). Any blank line ends that, so a later paragraph inside
        # or after the list is treated like any other paragraph.
        ordinal = re.match(r"^(\s*)(\d+)\.(\s+)", line)
        prev_nonblank = i > 0 and lines[i - 1].strip() != ""
        if ordinal and prev_nonblank and ordinal.group(2) != "1" and not in_ordered_item:
            line = (
                f"{ordinal.group(1)}{ordinal.group(2)}\\.{ordinal.group(3)}{line[ordinal.end() :]}"
            )

        if re.match(r"^\s*\d+\.\s+", line):
            in_ordered_item = True
        elif not line.strip() or re.match(r"^[-*+]\s+", line):
            in_ordered_item = False
        # else: a wrapped (or lazy) continuation, or an indented sub-bullet
        # of the current item, keeps the current state

        # Check if this line is a list item
        is_list_item = bool(
            re.match(r"^\s*[-*+]\s+", line)  # Unordered list
            or re.match(r"^\s*\d+\.\s+", line)
        )  # Numbered list

        # Check if previous line is blank
        prev_is_blank = i == 0 or (i > 0 and lines[i - 1].strip() == "")

        # If this is a list item, previous line is not blank,
        # and we're not continuing a list, add blank line
        if is_list_item and not prev_is_blank and not prev_was_list and i > 0:
            result.append("")  # Add blank line before first list item

        result.append(line)
        # An indented line right after a list item is that item's wrapped
        # continuation (including an indented fence or its code); the list is
        # still going. Without this, every such item got a blank line before
        # the next one, making the list loose.
        is_continuation = (
            prev_was_list and not prev_is_blank and line[:1].isspace() and line.strip() != ""
        )
        prev_was_list = is_list_item or is_continuation

    return "\n".join(result)


_NOTIFICATION_SENDER = re.compile(
    r"(?:^|[._+-])(?:no[-_]?reply|do[-_]?not[-_]?reply)(?:[._+-][^@]*)?@"
    r"|@(?:[^@]+\.)?(?:no[-_]?reply|do[-_]?not[-_]?reply)\.|^notifications@github\.com$",
    re.IGNORECASE,
)
_NOTIFICATION_SUBJECT = re.compile(
    r"^\W*new login to .*(?:\bfrom\b|\baccount\W*$)|\baccepted your .*\binvit(?:e|ation)\W*$"
    # These only as the whole subject: "Password reset page is broken" is a person's.
    r"|^\W*(?:your )?(?:\w+ ){0,2}(?:security alert|verification code|password reset|account activity"
    r"|github notifications?)(?: request(?:s|ed)?| is| for your account)?[\W\d_]*$"
    r"|^\W*automat(?:ed|ic) (?:e-?mail|message|notification)(?:$|[^\w\s])",
    re.IGNORECASE,
)
_REPLY_PREFIX = re.compile(r"\s*(?:re|fwd?|aw|wg|sv|vs)\s*:", re.IGNORECASE)
_NOTIFICATION_BODY = re.compile(
    r"\bthis is an automat(?:ed|ic) (?:e-?mail|message|notification)\b"
    r"|\b(?:sent|comes|generated) from an? (?:no-?reply|unmonitored)\b"
    r"|\bdo not reply to this (?:e-?mail|message)\b"
    r"|\byour (?:\w+ ){0,3}verification code is\b",
    re.IGNORECASE,
)
_HTML_TAG = re.compile(r"</?[a-z][^<>]*>", re.IGNORECASE)
# Where a reply starts to quote: Gmail/Apple attribution (which may wrap onto a
# second line), Outlook's quoted header block, or a forwarded-message rule. A mail
# without a plain part is stored as HTML, where a quote is an element.
_QUOTE_START = re.compile(
    r"^On [^\n]{4,200}(?:\n[^\n]{1,200})?\bwrote:[ \t]*$"
    r"|^-{2,} ?(?:Original|Forwarded) message ?-{2,}"
    r"|^\*?From:\*? [^\n]+\n\*?(?:Sent|Date):"
    r"|<blockquote\b|<div\b[^>]*\b(?:gmail_quote|gmail_attr|divRplyFwdMsg)\b",
    re.IGNORECASE | re.MULTILINE,
)


def _part_text(part: EmailMessage) -> str:
    """Text of a MIME part; an unknown or missing charset decodes as UTF-8.

    ``get_content()`` raises ``LookupError`` for e.g. ``charset=unknown-8bit``,
    and returns ``bytes`` for a non-text part, which must decode rather than
    become its ``b'...'`` repr. A text part with no charset (or no
    Content-Type at all, as cron/sendmail scripts send) is decoded by
    ``get_content()`` as us-ascii, turning every 8-bit byte into U+FFFD;
    UTF-8 is a superset of ASCII, so decode those as UTF-8 too.
    """
    if part.get_content_maintype() == "text" and not part.get_param("charset"):
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload.decode("utf-8", errors="replace")
    try:
        content = part.get_content()
        if isinstance(content, bytes):
            return content.decode("utf-8", errors="replace")
        return str(content)
    except LookupError:
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload.decode("utf-8", errors="replace")
        return str(payload or "")


class MailboxSetupError(RuntimeError, ValueError):
    """The workspace isn't set up for email: no address, or folders are missing."""


class MsmtpUnavailableError(RuntimeError):
    """msmtp is missing or does not run, so no mail can be sent."""


class ReplyStateError(ValueError):
    """The reply tracker could not be read, so no mail can be called handled."""


class UnrepliedEmail(NamedTuple):
    """Typed representation of an unreplied email.

    Attributes:
        message_id: The Message-ID header value (with angle brackets).
        subject: The Subject header value.
        sender: The sanitized sender email address.
        date: Parsed Date header as a timezone-aware datetime, or
            datetime.min if the header was missing or unparseable.
        folder: The folder the email was found in (e.g. "inbox", "archive").
        path: The stored file that passed the sender checks. Consumers must read
            this file: searching again by ``message_id`` can find another one.
    """

    message_id: str
    subject: str
    sender: str
    date: datetime
    folder: str
    path: Path


def _decoded_text(part: Message) -> str:
    """Decoded text of one leaf part (``_part_text`` for modern parts)."""
    if isinstance(part, EmailMessage):
        return _part_text(part)
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return str(payload or "")


def _body_text(msg: Message) -> str | None:
    """Inline body text in MIME order; ``None`` when no body text exists."""
    parts = body_parts(msg)
    if not parts:
        return None
    return "\n".join(_decoded_text(part) for part in parts)


def _body_type(msg: Message) -> str:
    """Type of the text ``_body_text`` keeps; empty when there is none."""
    types = {part.get_content_type() for part in body_parts(msg)}
    return "text/html" if "text/html" in types else "text/plain" if types else ""


def _stored_body(email_msg: EmailMessage, *, include_notes: bool = True) -> str:
    """The text to store for a mail: its body, and a line for each part left out."""
    if email_msg.is_multipart():
        body = _body_text(email_msg) or ""
    elif email_msg.get_content_maintype() == "multipart":
        # A multipart header without its boundary: the parser leaves the whole
        # mail as text in the payload. Keep that text, it is the mail itself.
        return _decoded_text(email_msg)
    elif email_msg.get_content_maintype() == "text" and not is_attached(email_msg):
        return _part_text(email_msg)
    else:
        # The whole mail is one file, such as a PDF from a scanner or a named log
        # sent as the mail itself; it is a part left out, never the body.
        body = ""
    if not include_notes:
        return body
    notes = not_stored_notes(email_msg)
    if "text/html" in (_body_type(email_msg), email_msg.get_content_type()):
        notes = [html.escape(note, quote=False) for note in notes]
    return add_notes(body, notes)


def _stored_form(email_msg: EmailMessage, *, include_notes: bool = True) -> str:
    """A mail from a Maildir as the text file to store: decoded headers and body.

    Keeps envelope/Cc/Bcc so a transport-stripped BCC remains attributable.
    """
    headers = []
    for key in _SYNC_HEADERS:
        if key not in email_msg:
            continue
        if key == "Authentication-Results":
            values = _receiver_auth_results(
                [_single_line_header(v) for v in email_msg.get_all(key, [])]
            )
        elif key == "From":
            headers.extend(imported_from_headers(email_msg))
            continue
        elif key in _RECIPIENT_HEADERS:
            values = [_single_line_header(v) for v in email_msg.get_all(key, [])]
        else:
            values = [_single_line_header(email_msg[key])]
        headers.extend(f"{key}: {value}" for value in values)
    # Locally computed, never copied from an incoming header.
    if digest := mime_digest(email_msg):
        headers.append(f"X-Gptmail-Mime-Digest: {digest}")
        # The Content-Type above is the container's; say what the stored text is.
        if body_type := _body_type(email_msg):
            headers.append(f"{BODY_TYPE_HEADER}: {body_type}")
    body = (
        _stored_body(email_msg, include_notes=include_notes).replace("\0", "").replace("\r\n", "\n")
    )
    return "\n".join(headers) + "\n\n" + body


def _bare_address(header: str) -> str:
    """Lower-cased address part of a From/To header ("" when none)."""
    from email.utils import parseaddr

    return parseaddr(header or "")[1].strip().lower()


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _ascii_lower(address: str) -> str:
    """Lowercase ASCII letters only.

    ``str.lower()`` maps some non-ASCII code points onto ASCII letters, so two
    distinct mailboxes could compare equal. Non-ASCII characters are kept as-is.
    """
    return address.translate(_ASCII_LOWER)


class AgentEmail:
    """Handles email operations for agent communication.

    This class provides a complete email management system for AI agents, with support
    for composing, sending, receiving, and organizing emails. It uses a markdown-based
    storage format for easy version control and human readability.

    Attributes:
        workspace (Path): Path to the workspace directory.
        email_dir (Path): Path to the email storage directory (workspace/email).
        own_email (str): The agent's own email address (used to filter self-replies).
        external_maildir_inbox (Path): Path to external inbox maildir (for syncing).
        external_maildir_sent (Path): Path to external sent maildir (for syncing).
        processed_state_file (Path): File tracking processed email IDs.
        locks_dir (Path): Directory for lock files (prevents concurrent processing).
        rate_limiter (RateLimiter): Rate limiter for email sending operations.
        tracker (ConversationTracker): Tracks reply states and conversation threads.

    Example:
        >>> agent = AgentEmail("/home/user", "agent@example.com")
        >>> msg_id = agent.compose("user@example.com", "Hello", "Test message")
        >>> agent.send(msg_id)
    """

    def __init__(
        self,
        workspace_dir: str | Path,
        own_email: str | None = None,
        own_email_name: str | None = None,
    ):
        """Initialize with workspace directory.

        Args:
            workspace_dir: Path to the workspace directory
            own_email: The agent's own email address (used to avoid replying to self).
                      If None, will use AGENT_EMAIL environment variable (required)
            own_email_name: Display name for the agent's email (e.g. "Thomas, Michael's Assistant").
                      If None, will use AGENT_EMAIL_NAME environment variable (optional)
        """
        # Clear message index cache at start of sync
        # This ensures we rebuild the index with current state
        self._message_index_cache: dict[str, Any] = {}

        self.workspace = Path(workspace_dir)
        self.email_dir = self.workspace / "email"
        # Ensure own_email is always a string - require AGENT_EMAIL env var if not provided
        self.own_email: str = own_email if own_email is not None else os.getenv("AGENT_EMAIL", "")
        if not self.own_email:
            raise MailboxSetupError(
                "The agent's email address is not set. Set AGENT_EMAIL in the environment or in "
                "the workspace's .env file (in Python, own_email works too)."
            )
        aliases = [
            _ascii_lower(alias.strip())
            for alias in os.getenv("AGENT_EMAIL_ALIASES", "").split(",")
            if alias.strip()
        ]
        self.own_emails: tuple[str, ...] = tuple(
            dict.fromkeys([_ascii_lower(self.own_email), *aliases])
        )
        # Optional display name for the agent's email
        self.own_email_name: str | None = (
            own_email_name if own_email_name is not None else os.getenv("AGENT_EMAIL_NAME")
        )

        # External maildir paths (from mbsync)
        # Use environment variables with fallback to defaults for backward compatibility
        self.external_maildir_inbox = Path(
            os.getenv("MAILDIR_INBOX", str(Path.home() / ".local/share/mail/gmail/INBOX"))
        )
        self.external_maildir_sent = Path(
            os.getenv("MAILDIR_SENT", str(Path.home() / ".local/share/mail/gmail/Sent"))
        )

        # Build folder mappings from environment variables
        # Supports MAILDIR_INBOX, MAILDIR_SENT, MAILDIR_ARCHIVE, MAILDIR_<NAME>, etc.
        self.external_maildir_folders: dict[str, Path] = {
            "inbox": self.external_maildir_inbox,
            "sent": self.external_maildir_sent,
        }

        # Add any additional MAILDIR_* folders from environment
        for key, value in os.environ.items():
            if key.startswith("MAILDIR_") and key not in ("MAILDIR_INBOX", "MAILDIR_SENT"):
                folder_name = key[8:].lower()  # MAILDIR_ARCHIVE -> archive
                self.external_maildir_folders[folder_name] = Path(value)

        # State files for tracking
        self.processed_state_file = self.email_dir / "processed_state.txt"
        self.locks_dir = self.email_dir / "locks"

        # Rate limiting for email sending (1 request per second)
        self.rate_limiter = RateLimiter.for_platform("email")

        # Initialize conversation tracker for reply state management
        self.tracker = ConversationTracker(self.locks_dir)

        self._validate_structure()
        self._ensure_processed_state()

    def _validate_structure(self) -> None:
        """Ensure email directory structure exists.

        Raises:
            MailboxSetupError: If required directories (inbox, sent, archive, drafts, filters) are missing.
        """
        # Main folders for markdown messages
        required_dirs = ["inbox", "sent", "archive", "drafts", "filters"]
        missing = [name for name in required_dirs if not (self.email_dir / name).exists()]
        if missing:
            raise MailboxSetupError(
                f"Required folders are missing in {self.email_dir}: {', '.join(missing)}. "
                "Create them with mkdir -p."
            )

    def _ensure_processed_state(self) -> None:
        """Ensure processed state file exists (tracker handles reply state)."""
        # Create locks directory (also used by ConversationTracker)
        self.locks_dir.mkdir(exist_ok=True)

        # Initialize processed state file if it doesn't exist
        if not self.processed_state_file.exists():
            self.processed_state_file.write_text("", encoding="utf-8")

    def _tracked_state(self, message_id: str) -> MessageInfo | None:
        """The recorded state, also under the key that earlier versions used."""
        key = bare_message_id(message_id)
        old_key = message_id.strip("<>")
        info = self.tracker.get_message_state("email", key)
        if info is None and old_key != key:
            info = self.tracker.get_message_state("email", old_key)
        return info

    def _is_replied(self, message_id: str) -> bool:
        """Check if we've already replied to this message.

        Args:
            message_id: The message ID to check (with or without angle brackets).

        Returns:
            True if the message has been replied to, False otherwise.
        """
        msg_info = self._tracked_state(message_id)
        return msg_info is not None and msg_info.state == MessageState.COMPLETED

    def _mark_replied(self, original_message_id: str, reply_message_id: str) -> None:
        """Mark a message as replied to.

        Args:
            original_message_id: The message ID of the original message.
            reply_message_id: The message ID of the reply message.
        """
        # Normalize message ID format
        normalized_id = bare_message_id(original_message_id)
        conversation_id = "email"  # Single conversation for all emails

        # Set state to COMPLETED with reply info
        self.tracker.set_message_state(
            conversation_id=conversation_id,
            message_id=normalized_id,
            state=MessageState.COMPLETED,
            metadata={"reply_id": reply_message_id},
        )

    def _mark_no_reply_needed(self, message_id: str, reason: str = "no reply needed") -> None:
        """Mark a message as processed but no reply needed.

        Args:
            message_id: The message ID to mark.
            reason: Optional reason for not replying (default: "no reply needed").
        """
        # Normalize message ID format
        normalized_id = bare_message_id(message_id)
        conversation_id = "email"  # Single conversation for all emails

        # Set state to NO_REPLY_NEEDED
        self.tracker.set_message_state(
            conversation_id=conversation_id,
            message_id=normalized_id,
            state=MessageState.NO_REPLY_NEEDED,
            metadata={"reason": reason},
        )

    def _is_completed(self, message_id: str) -> bool:
        """Check if message has been completed (replied or marked as no reply needed).

        Args:
            message_id: The message ID to check.

        Returns:
            True if the message is completed (replied or no reply needed), False otherwise.

        Raises:
            ReplyStateError: If the tracker cannot be read (corrupt, locked, ...).
        """
        try:
            msg_info = self._tracked_state(message_id)
        except Exception as e:
            state_file = self.locks_dir / "email.json"
            raise ReplyStateError(
                f"Cannot read reply state for {message_id} from {state_file}: "
                f"{type(e).__name__}: {e}"
            ) from e
        return msg_info is not None and msg_info.state in (
            MessageState.COMPLETED,
            MessageState.NO_REPLY_NEEDED,
        )

    def _replied_message_ids(self) -> set[str]:
        """Message IDs, without brackets, that the sent mail replies to.

        Reads the ``In-Reply-To`` header only. The same text in a Subject or in
        a quoted body does not make a message a reply.
        """
        replied: set[str] = set()
        for sent_file in (self.email_dir / "sent").glob("*.md"):
            try:
                headers, _body = self._markdown_to_email(sent_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            value = headers.get("In-Reply-To", "").strip()
            replied |= header_message_ids(value)
        return replied

    def _has_sent_reply(self, message_id: str) -> bool:
        """Whether the sent folder holds a reply to this message."""
        return bare_message_id(message_id) in self._replied_message_ids()

    def is_handled(self, message_id: str) -> bool:
        """Whether the message was replied to or marked as needing no reply.

        Check this after taking a message's processing lock: another run may
        have finished it since the unreplied list was built.
        """
        return self._is_completed(message_id) or self._has_sent_reply(message_id)

    def get_unreplied_emails(self, folders: list[str] | None = None) -> list[UnrepliedEmail]:
        """Get list of emails that haven't been replied to, sorted by date (oldest first).

        Args:
            folders: List of folders to scan (default: ["inbox"])
                     Pass ["inbox", "archive"] to also check archived emails.

        Returns:
            List of UnrepliedEmail named tuples, sorted by date oldest-first.

        Raises:
            ReplyStateError: If the reply tracker cannot be read.

        Auto-reply candidates are To, Bcc, or envelope-delivered (stripped BCC)
        messages. Cc is visible via ``list_messages`` but never auto-replied.
        """
        if folders is None:
            # Default to inbox only - caller can pass ["inbox", "archive"] if needed
            folders = ["inbox"]

        replied_ids: set[str] | None = None  # Read from sent/ when first needed
        unreplied_with_dates: list[tuple[datetime, str, UnrepliedEmail]] = []
        # Only admitted mail counts as seen: a rejected file claiming the same
        # ID must not hide the real one.
        seen_message_ids: set[str] = set()

        for folder in folders:
            folder_dir = self.email_dir / folder
            if not folder_dir.exists():
                continue

            for email_file in folder_dir.glob("*.md"):
                try:
                    content = email_file.read_text(encoding="utf-8")

                    # Parse the header block only. A "To:" line in a forwarded
                    # body is not delivery evidence.
                    headers, _body = self._markdown_to_email(content)
                    message_id = (
                        headers.get("Message-ID") or headers.get("Message-Id") or ""
                    ).strip()
                    subject = (headers.get("Subject") or "").strip()
                    from_line = (headers.get("From") or "").strip()
                    # A missing or empty Subject is legitimate mail, not a
                    # reason to drop it from the reply queue.
                    if not (message_id and from_line):
                        continue

                    # Skip if we've already seen this message in another folder
                    if message_id in seen_message_ids:
                        continue

                    # Recipient-scoped quarantine outranks sender trust: the
                    # forwarder announces these messages to the operator, so
                    # skipping here is not a silent loss.
                    if quarantined_recipient_hit(headers):
                        continue

                    date_header = headers.get("Date", "")
                    role = inbound_recipient_role(headers, self.own_emails)
                    # Cc is for deliberate private triage, not the auto-reply loop.
                    if role in (None, "cc"):
                        continue

                    # Trust the RFC 5322 addr-spec, never text inside the display
                    # name: '"Erik <erik@x.com>" <mallory@evil.com>' is mallory.
                    # Require exactly one mailbox even on Python versions whose
                    # parseaddr silently picks the first of several addresses.
                    # Never fall back to raw header text for allowlist matching.
                    sender = single_sender(from_line)
                    if not sender:
                        continue

                    # Skip if already completed (replied or marked as no reply needed)
                    if self._is_completed(message_id):
                        continue

                    # Skip if not from allowlisted sender
                    if not self._is_allowlisted_sender(sender):
                        continue

                    # An allowlisted From that failed SPF/DMARC at the receiving
                    # MTA is a forgery candidate, not a trusted auto-reply.
                    header_block = content.split("\n\n", 1)[0]
                    auth_results = [
                        value
                        for key, value in self._header_fields(header_block)
                        if key == "Authentication-Results"
                    ]
                    if authentication_failed(*auth_results):
                        continue

                    # Skip notification-type emails that don't need replies
                    body = content.partition("\n\n")[2]
                    if self._is_notification_email(subject, body, sender):
                        continue

                    # Skip if we already replied to this email
                    # (check sent folder for In-Reply-To pointing to this message)
                    if replied_ids is None:
                        replied_ids = self._replied_message_ids()
                    if bare_message_id(message_id) in replied_ids:
                        continue

                    sort_date = self._parse_email_date(date_header)
                    seen_message_ids.add(message_id)
                    unreplied_with_dates.append(
                        (
                            sort_date,
                            email_file.name,
                            UnrepliedEmail(
                                message_id=message_id,
                                subject=subject,
                                sender=sender,
                                date=sort_date,
                                folder=folder,
                                path=email_file,
                            ),
                        )
                    )

                except ReplyStateError:
                    # Skipping would report pending mail as "nothing to do".
                    raise
                except Exception as e:
                    print(f"Error processing {email_file}: {e}")
                    continue

        # Oldest-first keeps watcher and CLI processing deterministic.
        unreplied_with_dates.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in unreplied_with_dates]

    def _is_allowlisted_sender(self, sender: str) -> bool:
        """Check if sender is allowlisted for auto-responses.

        Normalizes email addresses by removing +tags and checks against
        allowlist from EMAIL_ALLOWLIST env var. Self-emails are automatically excluded.

        Args:
            sender: The email address to check.

        Returns:
            True if the sender is allowlisted and not self, False otherwise.
        """
        # Read from environment variable, fall back to defaults
        env_allowlist = os.getenv("EMAIL_ALLOWLIST", "")
        if env_allowlist == "*":
            # Wildcard - allow all senders (except self)
            pass  # Will check self below
        elif env_allowlist:
            allowlisted = [e.strip() for e in env_allowlist.split(",") if e.strip()]
        else:
            # Default allowlist if not configured (RFC 5737 fake addresses)
            # Real addresses should be supplied via EMAIL_ALLOWLIST env var at deploy time
            allowlisted = [
                "erik@example.com",
                "filip@example.com",
                "rickard@example.com",
            ]

        # Remove +tag from email address for comparison
        clean_sender = _ascii_lower(sender)
        if "+" in clean_sender and "@" in clean_sender:
            local, domain = clean_sender.split("@", 1)
            if "+" in local:
                local = local.split("+")[0]
                clean_sender = f"{local}@{domain}"

        # Don't reply to emails from ourselves
        clean_own_email = _ascii_lower(self.own_email)
        if "+" in clean_own_email and "@" in clean_own_email:
            local, domain = clean_own_email.split("@", 1)
            if "+" in local:
                local = local.split("+")[0]
                clean_own_email = f"{local}@{domain}"

        if clean_sender == clean_own_email:
            return False

        # Check wildcard mode
        if os.getenv("EMAIL_ALLOWLIST", "") == "*":
            return True

        # Check if sender's domain matches any allowlisted domain
        sender_domain = clean_sender.split("@")[-1] if "@" in clean_sender else ""
        for allowed in allowlisted:
            allowed_lower = _ascii_lower(allowed)
            # Match full email OR domain
            if clean_sender == allowed_lower or sender_domain == allowed_lower:
                return True
        return False

    def _is_allowlisted_recipient(
        self, recipient: str, *, env_allowlist: str | None = None
    ) -> bool:
        """Check if recipient is allowlisted for outbound send.

        Fail-closed: empty or unparseable recipients are blocked.
        Uses EMAIL_SEND_ALLOWLIST env var; falls back to RFC 5737 fake
        default addresses (example.com) plus own address. Real addresses
        should be configured via EMAIL_SEND_ALLOWLIST at deploy time.

        Matching rules:
        - Full address match (``user@example.com``): only that address.
        - Bare domain (``example.com``): all addresses at that domain.
          Use with care — a bare domain allowlists every recipient there.
        - ``+tag`` suffixes are stripped before matching (``user+tag@x.com``
          matches an allowlisted ``user@x.com``).
        - ``*`` wildcard allows any recipient.

        Args:
            recipient: The email address or "Name <addr>" string to check.

        Returns:
            True if the recipient is in the allowlist, False otherwise.
        """
        # Validate before the wildcard shortcut: it bypasses trust policy, not
        # recipient syntax or the prohibition on option-shaped addresses.
        if not recipient:
            return False
        addresses = [addr for _, addr in getaddresses([recipient])]
        # msmtp splits comma-separated recipients. Reject ambiguous quoted
        # commas and empty/unparseable elements rather than discarding them.
        # Leading "-" would be an msmtp option without our argv terminator.
        if not addresses or any(
            not addr or "," in addr or addr.startswith("-") for addr in addresses
        ):
            return False

        if env_allowlist is None:
            env_allowlist = os.getenv("EMAIL_SEND_ALLOWLIST", "")
        if env_allowlist == "*":
            return True
        elif env_allowlist:
            allowlisted = [e.strip() for e in env_allowlist.split(",") if e.strip()]
        else:
            # Default allowlist (RFC 5737 fake addresses)
            # Real addresses should be supplied via EMAIL_SEND_ALLOWLIST env var at deploy time
            allowlisted = [
                "erik@example.com",
                "filip@example.com",
                "rickard@example.com",
            ]
            if self.own_email:
                allowlisted.append(_ascii_lower(self.own_email))

        # Every address in a list must be allowlisted on its own.
        allowed_lower = [_ascii_lower(allowed) for allowed in allowlisted]

        def _allowed(address: str) -> bool:
            clean = _ascii_lower(address)
            if "+" in clean and "@" in clean:
                local, domain = clean.split("@", 1)
                if "+" in local:
                    clean = f"{local.split('+')[0]}@{domain}"
            recipient_domain = clean.split("@")[-1] if "@" in clean else ""
            return any(clean == a or recipient_domain == a for a in allowed_lower)

        return all(_allowed(address) for address in addresses)

    def _is_notification_email(self, subject: str, body: str, sender: str = "") -> bool:
        """Check if email is a notification that doesn't need a reply.

        A person's mail that is taken for a notification is never answered, and
        nobody is told, so only what a machine says about itself counts: the
        sender's address, the subject, or a full phrase in the body. A person may
        well write about a password reset, or quote a no-reply address.

        Args:
            subject: The email subject line.
            body: The email text, without its headers.
            sender: The sender's address.

        Returns:
            True if the email matches notification patterns, False otherwise.
        """
        if _NOTIFICATION_SENDER.search(sender):
            return True
        # An answer or a forward is a person's, whatever its subject quotes.
        if not _REPLY_PREFIX.match(subject) and _NOTIFICATION_SUBJECT.search(subject):
            return True
        # Our own lines about parts left out repeat file names and forwarded subjects.
        body = without_notes(body)
        # Quoted text is somebody else's: lines starting with ">", and everything
        # below an attribution line or a quoted header block.
        quote = _QUOTE_START.search(body)
        own = body[: quote.start()] if quote else body
        own = "\n".join(line for line in own.split("\n") if not line.lstrip().startswith(">"))
        # A phrase may hold markup, wrap onto the next line or hold a no-break space.
        own = html.unescape(_HTML_TAG.sub(" ", own))
        return bool(_NOTIFICATION_BODY.search(" ".join(own.split())))

    def process_unreplied_emails(self, callback_func, folders: list[str] | None = None) -> int:
        """Process unreplied emails with locking to prevent duplicates.

        Args:
            callback_func: Function to call for each unreplied email,
                          should accept (message_id, subject, sender) and may
                          opt into date, folder, and email_item keyword args
            folders: List of folders to scan (default: ["inbox"])

        Returns:
            Number of emails processed
        """
        unreplied = self.get_unreplied_emails(folders=folders)
        processed_count = 0

        for email_item in unreplied:
            # Try to acquire lock (non-blocking with timeout=0)
            lock_file = self.locks_dir / f"{self._format_filename(email_item.message_id)}.lock"
            try:
                with FileLock(lock_file, timeout=0):
                    if self.is_handled(email_item.message_id):
                        print(f"Skipping {email_item.message_id} (handled by another run)")
                        continue
                    print(
                        f"Processing unreplied email from {email_item.sender}: {email_item.subject}"
                    )
                    self._call_unreplied_callback(callback_func, email_item)
                    processed_count += 1
            except LockError:
                print(f"Skipping {email_item.message_id} (already being processed)")
            except Exception as e:
                print(f"Error processing {email_item.message_id}: {e}")

        return processed_count

    def _call_unreplied_callback(self, callback_func, email_item: UnrepliedEmail) -> None:
        """Invoke an unreplied-email callback without breaking legacy consumers."""
        legacy_args = (email_item.message_id, email_item.subject, email_item.sender)

        try:
            signature = inspect.signature(callback_func)
        except (TypeError, ValueError):
            callback_func(*legacy_args)
            return

        parameters = signature.parameters
        accepts_varkw = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )

        extra_kwargs = {}
        for name, value in (
            ("date", email_item.date),
            ("folder", email_item.folder),
            ("email_item", email_item),
        ):
            if accepts_varkw or name in parameters:
                extra_kwargs[name] = value

        callback_func(*legacy_args, **extra_kwargs)

    def _generate_message_id(self) -> str:
        """Generate a unique, RFC 5322-valid message ID: ``<uuid@sender-domain>``.

        A msg-id needs an ``@``. A bare ``<uuid>`` is invalid, and Gmail replaced
        it on send, so recipients replied to an ID that was never stored and no
        reply could be joined back to the sent message. The domain comes from
        the agent's own address, never the host name.
        """
        _, at, domain = self.own_email.rpartition("@")
        domain = domain.strip().lower()
        label = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
        if not at or not re.fullmatch(rf"{label}(?:\.{label})*", domain):
            domain = "localhost"
        return f"<{uuid.uuid4()}@{domain}>"

    def _preserve_edited_draft(self, content: str) -> Path | None:
        """Save a draft edit that missed delivery as a new, sendable draft.

        The delivered message id is already in ``sent/``, so ``send()`` refuses
        the edited copy forever. Re-mint the ``Message-ID`` (and the matching
        filename) so the edit is a real draft the user can send explicitly
        instead of an unreachable file.

        ``send()`` also refuses a reply whose original is already completed, and
        the reply this edit belonged to has just been delivered. Drop its
        ``In-Reply-To``/``References`` headers so the preserved edit is a
        standalone message that sends without ``force``. Only the header block
        is rewritten: a quoted ``Message-ID:`` line in the body is left alone.
        """
        message_id = self._generate_message_id()
        header, separator, body = content.partition("\n\n")
        header = re.sub(r"(?mi)^In-Reply-To:.*\n?", "", header)
        header = re.sub(r"(?mi)^References:.*\n?", "", header)
        header, replaced = re.subn(
            r"(?mi)^Message-ID:.*$", f"Message-ID: {message_id}", header, count=1
        )
        if not replaced:
            header = f"Message-ID: {message_id}\n{header}"
        rewritten = header + separator + body
        path = self.email_dir / "drafts" / self._format_filename(message_id)
        try:
            write_private_text(path, rewritten)
        except OSError as e:
            logger.warning("Failed to preserve the edited draft as %s: %s", path, e)
            return None
        return path

    def _format_filename(self, message_id: str) -> str:
        """Convert message ID to filename.

        Strips angle brackets and replaces problematic characters
        to create a filesystem-safe filename.

        Args:
            message_id: The message ID to convert (with or without angle brackets).

        Returns:
            A filesystem-safe filename with .md extension.
        """
        # Strip < > and replace problematic characters
        filename = message_id.strip("<>").replace("@", "_at_").replace("/", "_")
        return f"{filename}.md"

    _MESSAGE_FOLDERS = ("inbox", "sent", "archive", "drafts")

    def _message_folder_of(self, filename: str) -> str | None:
        """Return the local folder already holding ``filename``, if any.

        Stored mail is keyed only by the (sender-chosen) Message-ID, and
        ``read_message``/thread views search every folder. A second message
        reusing a known Message-ID — or one that maps to the same filename —
        must not be stored next to the original, or it shadows it.
        """
        for folder in self._MESSAGE_FOLDERS:
            if (self.email_dir / folder / filename).exists():
                return folder
        return None

    def _message_store_lock(self) -> FileLock:
        """Lock making "is this filename taken?" atomic with writing or moving it."""
        return FileLock(self.locks_dir / "message_store.lock")

    def _exported_original(self, filename: str, content: str) -> str | None:
        """The stored mail that ``content`` is an export of, read back.

        An export describes the decoded text and not the original's format, so the
        two differ in their headers.
        """
        locally_sent = self._load_local_sends()
        for folder in self._MESSAGE_FOLDERS:
            path = self.email_dir / folder / filename
            if path.is_file():
                stored = path.read_text(encoding="utf-8")
                _, body = self._markdown_to_email(stored)
                markdown_body = folder == "drafts" or self._matches_local_send(
                    locally_sent.get(filename), body
                )
                exported = message_from_bytes(
                    as_mime(stored, markdown_body=markdown_body).encode(),
                    policy=IMPORT_POLICY,
                )
                if _stored_form(exported) == content:
                    return stored
        return None

    def _stored_form_for_filing(self, filename: str, email_msg: EmailMessage) -> str:
        """Keep a legacy copy's body on overlapping deliveries.

        Derive that body from the original MIME, never by stripping note-looking
        text. Keeping the same body in every folder also keeps archive() safe.
        The caller holds the message store lock.
        """
        legacy = _stored_form(email_msg, include_notes=False)
        for folder in self._MESSAGE_FOLDERS:
            path = self.email_dir / folder / filename
            if path.is_file() and _same_stored_message(path.read_text(encoding="utf-8"), legacy):
                return legacy
        return _stored_form(email_msg)

    def _conflicts_with_stored(self, filename: str, content: str) -> bool:
        """Whether storing ``content`` would shadow a different stored message.

        A copy in any message folder may overlap (All Mail/Inbox) only when it
        is the same stored message.
        """
        originals = (self.email_dir / folder / filename for folder in self._MESSAGE_FOLDERS)
        return any(
            not _same_stored_message(path.read_text(encoding="utf-8"), content)
            for path in originals
            if path.is_file()
        )

    def compose(
        self,
        to: str,
        subject: str,
        content: str,
        from_address: str | None = None,
        reply_to: str | None = None,
        references: list[str] | None = None,
    ) -> str:
        """Create new email in drafts directory.

        Args:
            to: Recipient email address
            subject: Email subject
            content: Message content in Markdown
            from_address: Optional custom sender address (uses AGENT_EMAIL env var)
            reply_to: Optional message ID being replied to
            references: Optional list of referenced message IDs

        Returns:
            Message ID of the created draft

        Raises:
            ValueError: If content is empty or invalid, or a header value
                contains a line break
        """
        if not content or not content.strip():
            raise ValueError("Message content cannot be empty")

        message_id = self._generate_message_id()
        now = datetime.now(timezone.utc)

        # Use custom from_address or default
        sender_email = from_address or self.own_email
        # Format sender with display name if available
        # Display name must be quoted if it contains special characters (RFC 5322)
        if self.own_email_name and not from_address:
            # Always quote the display name to handle commas, apostrophes, etc.
            sender = f'"{self.own_email_name}" <{sender_email}>'
        else:
            sender = sender_email

        # Build headers
        headers = [
            "MIME-Version: 1.0",
            f"From: {_outgoing_header('From', sender)}",
            f"To: {_outgoing_header('To', to)}",
            f"Date: {format_datetime(now)}",
            f"Subject: {_outgoing_header('Subject', subject)}",
            f"Message-ID: {message_id}",
            "Content-Type: text/html; charset=utf-8",
        ]

        # Add threading headers if needed
        if reply_to:
            # One ID in one pair of brackets, or the draft would answer every
            # message that the original's sender named in its Message-ID.
            original_id = _outgoing_header("In-Reply-To", bare_message_id(reply_to))
            headers.append(f"In-Reply-To: <{original_id}>")
        if references:
            # Ensure each reference has angle brackets
            formatted_refs = []
            for ref in references:
                ref = _outgoing_header("References", ref)
                ref_formatted = ref if ref.startswith("<") else f"<{ref}>"
                formatted_refs.append(ref_formatted)
            headers.append(f"References: {' '.join(formatted_refs)}")

        # Ensure content has no leading/trailing whitespace
        content = content.strip()

        # Combine headers and content with proper separators
        message = "\n".join(headers) + "\n\n" + content + "\n"

        # Validate format
        try:
            # Test that we can parse it back
            test_headers, test_body = self._markdown_to_email(message)
            if not test_headers or not test_body:
                raise ValueError("Failed to validate message format")
        except Exception as e:
            raise ValueError(f"Invalid message format: {e}") from e

        # Save to drafts
        filename = self._format_filename(message_id)
        draft_path = self.email_dir / "drafts" / filename
        write_private_text(draft_path, message)

        return message_id

    def send(self, message_id: str, force: bool = False) -> None:
        """Send email (move from drafts to sent and deliver).

        Holds a per-target file lock across the duplicate re-check, the msmtp
        delivery, and the move to sent/. Replies lock on their In-Reply-To, so
        concurrent sessions sending the same draft -- or two different replies
        to the same inbox message -- deliver at most once: the second sender
        waits, then sees the draft already sent or the original already
        completed.

        Args:
            message_id: ID of message to send
            force: Send a reply even if the original is already marked
                replied/no-reply-needed. Never re-sends an already-sent draft.
        """
        filename = self._format_filename(message_id)
        draft_path = self.email_dir / "drafts" / filename
        sent_path = self.email_dir / "sent" / filename
        if not draft_path.exists() and not sent_path.exists():
            raise ValueError(f"Draft not found: {message_id}")

        def lock_path(key: str) -> Path:
            digest = hashlib.sha256(key.encode()).hexdigest()[:16]
            return self.email_dir / ".send-locks" / f"{digest}.lock"

        # Lock the draft first and read In-Reply-To under that lock: a key read
        # before locking can go stale if the draft is edited meanwhile, letting
        # two senders of one draft take different reply locks. Order is always
        # draft -> reply, so the nesting cannot deadlock.
        # The draft-lock holder may wait out the reply lock before it sends, so a
        # second sender of this draft has to be able to wait for both.
        with FileLock(lock_path(f"draft:{filename}"), timeout=2 * SEND_LOCK_TIMEOUT):
            if sent_path.exists():
                raise ValueError(f"Already sent: {message_id}")
            if not draft_path.exists():
                raise ValueError(f"Draft not found: {message_id}")
            # Draft editors do not take the send lock. Use this same snapshot
            # for the lock key, delivery, sent archive, and reply bookkeeping.
            content = draft_path.read_text(encoding="utf-8")
            headers, _ = self._markdown_to_email(content)
            in_reply_to = headers.get("In-Reply-To", "").strip()
            if not in_reply_to:
                self._send_unlocked(message_id, content)
                return
            with FileLock(lock_path(f"reply:{in_reply_to.strip('<>')}"), timeout=SEND_LOCK_TIMEOUT):
                if not force and self._is_completed(in_reply_to):
                    raise ValueError(
                        f"Original message {in_reply_to} is already replied to or marked "
                        "no-reply-needed; refusing duplicate reply (use force to override)"
                    )
                self._send_unlocked(message_id, content)

    def _guard_email_outbound(self, text: str) -> None:
        """Apply existing secret policy without exposing scanner exception payloads."""
        try:
            allowed = guard_outbound(text, "email", self.workspace)
        except Exception:
            raise ValueError("Outbound secret scan unavailable; refusing delivery") from None
        if not allowed:
            raise ValueError("Outbound redact gate blocked a secret")

    def _send_unlocked(self, message_id: str, content: str) -> None:
        """Deliver the checked snapshot; callers must hold the send locks."""
        filename = self._format_filename(message_id)
        draft_path = self.email_dir / "drafts" / filename
        sent_path = self.email_dir / "sent" / filename

        if not draft_path.exists():
            raise ValueError(f"Draft not found: {message_id}")

        self._guard_email_outbound(content)

        # Actually send via msmtp first
        try:
            # Extract headers and body for sending
            headers, body = self._markdown_to_email(content)
            recipient = headers.get("To", "")
            sender = headers.get("From") or self.own_email

            if not recipient:
                raise ValueError("No recipient found in email headers")

            env_allowlist_at_send = os.getenv("EMAIL_SEND_ALLOWLIST", "")
            if not self._is_allowlisted_recipient(recipient, env_allowlist=env_allowlist_at_send):
                raise ValueError(
                    f"Recipient '{recipient}' is not in the send allowlist. "
                    "Set EMAIL_SEND_ALLOWLIST=* to allow all, or provide a "
                    "comma-separated list of allowed addresses."
                )

            # Validate msmtp is available before trying to send
            if not self._validate_msmtp_config():
                raise MsmtpUnavailableError(
                    "msmtp is not installed or does not run. gptmail sends mail through it: "
                    "install msmtp and set up an account in ~/.msmtprc."
                )

            # Detect if body is already HTML (e.g. from a script that
            # generates HTML directly). If so, send as simple text/html
            # without multipart/alternative or Content-Transfer-Encoding.
            # multipart/alternative messages are silently dropped by some
            # spam filters (e.g. Gandi), while simple text/html passes.
            # This matches what works with raw msmtp and avoids garbling
            # HTML through markdown.markdown().
            body_is_html = _is_html(body)

            # Build common header values
            from_header = headers.get("From") or sender
            from_name, from_email = parseaddr(from_header)
            if from_name:
                if from_name.isascii():
                    from_value = f'"{from_name}" <{from_email}>'
                else:
                    encoded_name = Header(from_name, "utf-8").encode()
                    from_value = f"{encoded_name} <{from_email}>"
            else:
                from_value = from_email

            # Build an RFC 5322-valid To header. A raw "Name <addr>" with a
            # non-ASCII display name (e.g. "Recipient Name <recipient@example.com>")
            # gets serialized as a single encoded phrase with no parseable
            # addr-spec → accepted by the envelope but undeliverable. Split and
            # re-encode so only the name is RFC2047-encoded and <addr> survives.
            to_value = _format_address_header(recipient)

            subject = headers.get("Subject", "")
            date_value = headers.get("Date", format_datetime(datetime.now(timezone.utc)))
            message_id = headers.get("Message-ID", "")

            if body_is_html:
                # Build a simple text/html message with raw UTF-8 body.
                # No multipart, no Content-Transfer-Encoding header.
                # This is the format that reliably passes spam filters.
                # Headers must still be 7-bit: RFC 2047-encode a non-ASCII
                # Subject like the multipart path does, folding with CRLF to
                # match the header block below.
                if subject.isascii():
                    subject_value = subject
                else:
                    subject_value = Header(subject, "utf-8").encode(linesep="\r\n")
                header_lines = [
                    "MIME-Version: 1.0",
                    f"From: {from_value}",
                    f"To: {to_value}",
                    f"Date: {date_value}",
                    f"Subject: {subject_value}",
                    f"Message-ID: {message_id}",
                    "Content-Type: text/html; charset=utf-8",
                ]
                if headers.get("In-Reply-To"):
                    header_lines.append(f"In-Reply-To: {headers['In-Reply-To']}")
                if headers.get("References"):
                    header_lines.append(f"References: {headers['References']}")

                raw_message = "\r\n".join(header_lines) + "\r\n\r\n" + body
                mime_bytes = raw_message.encode("utf-8")
            else:
                # Markdown body — create multipart/alternative with both
                # plain text and HTML versions.
                msg = MIMEMultipart("alternative")
                msg["From"] = from_value
                msg["To"] = to_value
                if subject.isascii():
                    msg["Subject"] = subject
                else:
                    msg["Subject"] = Header(subject, "utf-8").encode()
                msg["Date"] = date_value
                msg["Message-ID"] = message_id
                if headers.get("In-Reply-To"):
                    msg["In-Reply-To"] = headers["In-Reply-To"]
                if headers.get("References"):
                    msg["References"] = headers["References"]

                plain_text = body
                html_body = markdown.markdown(
                    widen_nested_lists(fix_list_spacing(body)),
                    extensions=["extra", "codehilite", "sane_lists"],
                    # guess_lang triggers pygments' guess_lexer on every
                    # untagged code block, which raises KeyError on a broken
                    # lexer-cache entry (pygments 2.20.0: 'Debian Sources
                    # file') and fails the whole send. Language guessing is
                    # worthless for email anyway.
                    extension_configs={"codehilite": {"guess_lang": False}},
                )
                # Use quoted-printable instead of base64 to reduce spam
                # score. MIMEText._charset accepts Charset objects at
                # runtime despite type stubs declaring str | None.
                msg.attach(
                    MIMEText(plain_text, "plain", _charset=_utf8_qp)  # type: ignore[arg-type]
                )
                msg.attach(
                    MIMEText(html_body, "html", _charset=_utf8_qp)  # type: ignore[arg-type]
                )
                mime_bytes = msg.as_string().encode("utf-8")

            # Scan what the recipient receives, not only the Markdown source:
            # header unfolding, RFC2047 and MIME transfer decoding can reconstruct
            # literals that were not contiguous in the draft. This also includes
            # default headers and the rendered HTML alternative.
            final_message = message_from_bytes(mime_bytes, policy=default)
            # Structured header objects can discard wire-visible comments (Date
            # in particular). Decode raw values too, before that information is lost.
            # Only the header blocks are scanned verbatim: body parts are scanned
            # below as their decoded payloads, and their quoted-printable form turns
            # "key — x" into "key =E2=80=94 x", a false secret assignment.
            outbound_parts = [re.split(r"\r?\n\r?\n", mime_bytes.decode("utf-8"), maxsplit=1)[0]]
            for part in final_message.walk():
                if part is not final_message:
                    outbound_parts.extend(f"{name}: {value}" for name, value in part.raw_items())
                outbound_parts.extend(
                    text for text in (part.preamble, part.epilogue) if isinstance(text, str)
                )
            for _, value in final_message.raw_items():
                unfolded = re.sub(r"\r?\n[ \t]+", " ", value)
                outbound_parts.append(unfolded)
                try:
                    fragments = decode_header(unfolded)
                except HeaderParseError:
                    # A malformed word must not hide valid encoded words next to
                    # it, or make a previously deliverable raw header unsendable.
                    fragments = []
                    for word in re.split(r"(=\?[^?\s]+\?[bBqQ]\?[^?]*\?=)", unfolded):
                        try:
                            fragments.extend(decode_header(word))
                        except HeaderParseError:
                            fragments.append((word, None))
                decoded_parts = []
                for fragment, charset in fragments:
                    if isinstance(fragment, bytes):
                        try:
                            fragment = fragment.decode(charset or "ascii", errors="replace")
                        except (LookupError, UnicodeError):
                            # Unknown labels must not prevent scanning other words
                            # or hide ASCII/UTF-8 literals in this decoded payload.
                            fragment = fragment.decode("utf-8", errors="replace")
                    decoded_parts.append(fragment)
                outbound_parts.append("".join(decoded_parts))
            outbound_parts.extend(str(value) for _, value in final_message.items())
            for part in final_message.walk():
                if part.get_content_maintype() == "text":
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        text = payload.decode(part.get_content_charset() or "utf-8")
                        outbound_parts.append(text)
                        if part.get_content_type() == "text/html":
                            outbound_parts.append(html.unescape(text))
                            collector = _HTMLTextCollector()
                            collector.feed(text)
                            collector.close()
                            outbound_parts.append("".join(collector.parts))
            self._guard_email_outbound("\n".join(outbound_parts))

            # Get appropriate msmtp account
            # Extract just email address from "Name <email>" format
            _, sender_email = parseaddr(sender)
            account = self._get_msmtp_account_for_address(sender_email or sender)

            # Deliver every mailbox validated above, not parseaddr's first
            # mailbox on older Python or an unparsed fallback on newer Python.
            recipient_emails = [addr for _, addr in getaddresses([recipient])]
            msmtp_cmd = ["msmtp"]
            if account:
                msmtp_cmd.extend(["-a", account])
            # "--" ends option parsing: the recipient is never an msmtp option.
            msmtp_cmd.extend(["--", *recipient_emails])

            # Check rate limit before sending
            if not self.rate_limiter.can_proceed():
                wait_time = self.rate_limiter.time_until_ready()
                print(f"Rate limit reached. Waiting {wait_time:.1f}s...")
                if not self.rate_limiter.wait_if_needed(max_wait=60):
                    raise RuntimeError("Rate limit timeout - could not send within 60s")

            # Stage the sent/ copy before delivery: publishing it afterwards is a
            # bare rename that needs neither the draft file nor new disk space.
            staged_path = sent_path.with_name(f".{uuid.uuid4().hex}.tmp")
            try:
                write_private_text(staged_path, content)
                # Send via msmtp
                subprocess.run(
                    msmtp_cmd,
                    input=mime_bytes,
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
                print(f"Email delivered via SMTP to {recipient} (from {sender}) as HTML")
                # sent/ gets exactly what was delivered, even if the draft was
                # edited, replaced or archived while msmtp ran.
                staged_path.replace(sent_path)
            finally:
                staged_path.unlink(missing_ok=True)
        except subprocess.CalledProcessError as e:
            error_msg = e.stderr.decode() if e.stderr else str(e)
            print(f"Failed to send {message_id}: {error_msg}")
            raise
        except subprocess.TimeoutExpired:
            print(f"Timeout sending {message_id}: SMTP server took too long to respond")
            raise
        except Exception as e:
            print(f"Error sending {message_id}: {e}")
            raise

        # The sent/ copy is published, so drop the draft, unless it was edited
        # while sending: that edit was never delivered. archive() takes no send
        # lock and may already have moved the draft.
        #
        # Move the file out of the way before comparing it. Reading the draft
        # and then unlinking it leaves a window in which an editor's save is
        # deleted unseen; a rename is atomic, so a concurrent write either lands
        # before the move (the moved copy then differs and is put back) or after
        # it (the editor creates a fresh drafts/ file). Only a write through a
        # descriptor opened before the move can still slip past the comparison.
        pending_path = draft_path.with_name(f".{uuid.uuid4().hex}.draft.tmp")
        try:
            draft_path.replace(pending_path)
        except FileNotFoundError:
            # archive() or another sender already moved it. A delivered message
            # that the user archived is left in both sent/ and archive/: the
            # archive copy is their own move, and deleting it would discard it.
            pass
        except OSError as e:
            # Delivery already succeeded; preserve reply bookkeeping.
            logger.warning("Failed to remove sent draft %s: %s", draft_path, e)
        else:
            try:
                pending_content: str | None = pending_path.read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError as e:
                pending_content = None
                logger.warning("Failed to re-read draft %s: %s", draft_path, e)
            if pending_content == content:
                try:
                    pending_path.unlink()
                except OSError as e:
                    # Delivery already succeeded; preserve reply bookkeeping.
                    logger.warning("Failed to remove sent draft %s: %s", draft_path, e)
            else:
                logger.warning(
                    "Draft %s changed during delivery; the delivered copy is in sent/",
                    draft_path,
                )
                # Restoring the edit to drafts/<filename> would strand it: send()
                # refuses any message id already in sent/. Publish it as a new
                # draft with its own Message-ID so it can actually be sent.
                preserved = (
                    self._preserve_edited_draft(pending_content)
                    if pending_content is not None
                    else None
                )
                if preserved is not None:
                    logger.warning("Unsent edit saved as draft %s", preserved.stem)
                    try:
                        pending_path.unlink()
                    except OSError as e:
                        logger.warning("Failed to remove moved draft %s: %s", pending_path, e)
                elif draft_path.exists():
                    # The editor already created a new drafts/ file; restoring
                    # would overwrite that newer save. Keep both.
                    logger.warning("Edited draft also at %s; kept both", pending_path)
                else:
                    try:
                        pending_path.replace(draft_path)
                    except OSError as e:
                        logger.warning(
                            "Failed to restore edited draft %s; it is at %s: %s",
                            draft_path,
                            pending_path,
                            e,
                        )
        # Append send audit metadata so allowlist bypasses leave a forensic trace.
        # Records the allowlist state at send time — "wildcard" if EMAIL_SEND_ALLOWLIST=*,
        # the entry count if explicit, or "default" if env var was unset.
        if env_allowlist_at_send == "*":
            allowlist_summary = "wildcard"
        elif env_allowlist_at_send:
            _entries = [e.strip() for e in env_allowlist_at_send.split(",") if e.strip()]
            allowlist_summary = str(len(_entries))
        else:
            allowlist_summary = "default"
        _sent_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        audit_line = f"\n<!-- send-audit: allowlist={allowlist_summary} sent_at={_sent_at} -->\n"
        try:
            # Do not recreate a metadata-only file if archive() moved the message.
            with open(sent_path, "r+", encoding="utf-8") as _af:
                _af.seek(0, os.SEEK_END)
                _af.write(audit_line)
        except OSError as e:
            # Delivery already succeeded; preserve reply bookkeeping even if auditing fails.
            logger.warning("Failed to write send-audit for %s: %s", sent_path, e)
        # Bind provenance to the final stored body, including the audit trailer.
        self._record_local_send(sent_path)

        # If this is a reply, mark the original message as replied to
        headers, _ = self._markdown_to_email(content)
        in_reply_to = headers.get("In-Reply-To")
        if in_reply_to:
            try:
                self._mark_replied(in_reply_to, message_id)
                print(f"Marked original message {in_reply_to} as replied to by {message_id}")
            except Exception as e:
                print(f"Warning: Failed to mark original message as replied: {e}")

        print(f"Message {message_id} sent successfully and archived")

    def receive(self, message_data: str) -> str:
        """Process received email to inbox.

        Args:
            message_data: Full email message content

        Returns:
            Message ID of received message
        """
        # Extract message ID from headers
        match = re.search(r"Message-ID: (<[^>]+>)", message_data)
        if not match:
            raise ValueError("Message-ID header missing")
        message_id = match.group(1)

        # Save markdown version to inbox. Refuse a Message-ID that already
        # names a stored message: overwriting it (or shadowing a sent/archived
        # copy) would substitute attacker-chosen content into the thread.
        filename = self._format_filename(message_id)
        with self._message_store_lock():
            existing = self._message_folder_of(filename)
            if existing is not None:
                # Delivery retries are idempotent, without rewriting or
                # resurrecting a message already moved out of inbox. Different
                # content is refused.
                stored = (self.email_dir / existing / filename).read_bytes()
                if stored == message_data.encode("utf-8"):
                    return message_id
                raise ValueError(f"Message {message_id} already exists in {existing}")
            write_private_text(self.email_dir / "inbox" / filename, message_data)

        return message_id

    def archive(self, message_id: str) -> None:
        """Move message to archive.

        Args:
            message_id: ID of message to archive
        """
        filename = self._format_filename(message_id)

        # Check inbox, sent, and drafts folders
        source_paths = [
            self.email_dir / "inbox" / filename,
            self.email_dir / "sent" / filename,
            self.email_dir / "drafts" / filename,
        ]

        with self._message_store_lock():
            for source_path in source_paths:
                if source_path.exists():
                    archive_path = self.email_dir / "archive" / filename
                    if archive_path.exists():
                        archived = archive_path.read_bytes()
                        source = source_path.read_bytes()
                        archived_text = archived.decode("utf-8", errors="surrogateescape")
                        source_text = source.decode("utf-8", errors="surrogateescape")
                        if archived == source or _same_stored_message(source_text, archived_text):
                            # All Mail and Inbox can hold the same stored message;
                            # the archived copy has everything the source has.
                            source_path.unlink()
                            print(f"Message {message_id} archived (copy already present)")
                            return
                        if not _same_stored_message(archived_text, source_text):
                            # rename() would silently replace the archived original.
                            raise ValueError(
                                f"Message {message_id} already exists in archive; "
                                "refusing to overwrite"
                            )
                        # The source only adds headers the archived copy predates,
                        # so replacing it loses nothing and keeps the verdicts.
                    source_path.replace(archive_path)
                    print(f"Message {message_id} archived")
                    return

        raise ValueError(f"Message not found: {message_id}")

    def _record_local_send(self, sent_path: Path) -> None:
        """Record a sent file's filename and body digest.

        This is the only authoritative local-send provenance: folder names and
        From headers can also be produced by receive(), archive() of received
        mail, or maildir sync, and must never grant audit-stripping rights.
        The digest binds the grant to this exact body, so a different message
        that reuses the filename (e.g. a Message-ID collision or spoofed echo)
        is never granted audit-stripping.
        """
        try:
            _, body = self._markdown_to_email(sent_path.read_text(encoding="utf-8"))
            filename = sent_path.name
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            record = self.email_dir / _LOCAL_SENT_RECORD
            record.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            with os.fdopen(open_private(record, flags), "a", encoding="utf-8") as f:
                f.write(f"{filename} {digest}\n")
        except Exception as e:
            # The send itself already succeeded; a failed provenance record only
            # means this message will not be audit-stripped during dedup.
            logger.warning(f"Failed to record local send for {sent_path.name}: {e}")

    def _load_local_sends(self) -> Dict[str, str]:
        """Load filenames and body digests recorded by _record_local_send."""
        record = self.email_dir / _LOCAL_SENT_RECORD
        try:
            entries: Dict[str, str] = {}
            for line in record.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2:
                    entries[parts[0]] = parts[1]
            return entries
        except FileNotFoundError:
            return {}

    @staticmethod
    def _matches_local_send(recorded_digest: str | None, body: str) -> bool:
        """Whether a digest recorded by _record_local_send belongs to this body.

        Old senders recorded before appending the trailer. Accept that exact
        pre-audit digest too, never a normalized body or prefix. Both formats
        still bind the filename to the complete message body.
        """
        return recorded_digest is not None and recorded_digest in (
            hashlib.sha256(body.encode("utf-8")).hexdigest(),
            hashlib.sha256(_strip_send_audit(body).encode("utf-8")).hexdigest(),
        )

    def is_sent_mail(self, message_id: str) -> bool:
        """Whether we sent this mail: it is in ``sent``, or was archived after we sent it.

        Never decided by From or the send-audit trailer, which a received mail can forge.
        """
        folder = self._find_message_folder(message_id)
        if folder != "archive":
            return folder == "sent"
        filename = self._format_filename(message_id)
        _, body = self._markdown_to_email(self.read_message(message_id))
        return self._matches_local_send(self._load_local_sends().get(filename), body)

    def list_messages(self, folder: str = "inbox") -> list[tuple[str, str, datetime]]:
        """List messages in specified folder.

        Args:
            folder: Folder to list (inbox, sent, archive, drafts)

        Returns:
            List of (message_id, subject, date) tuples
        """
        folder_path = self.email_dir / folder
        if not folder_path.exists():
            raise ValueError(f"Invalid folder: {folder}")

        messages = []
        for file_path in folder_path.glob("*.md"):
            content = file_path.read_text(encoding="utf-8")

            # Read the header block only: a "Subject:" or "Date:" line in the
            # body is not this message's header.
            try:
                headers, _body = self._markdown_to_email(content)
            except ValueError:
                continue
            message_id = (headers.get("Message-ID") or headers.get("Message-Id") or "").strip()
            if not message_id:
                continue

            # A missing Subject or Date must not hide the message. An empty
            # subject is listed as ""; a missing or unparseable Date sorts first.
            subject = (headers.get("Subject") or "").strip()
            # Parse date, looks like: Fri, 07 Feb 2025 16:14:03 -0800
            date = self._parse_email_date((headers.get("Date") or "").strip())
            if date.tzinfo is None:
                # "-0000" parses naive; keep the sort key comparable.
                date = date.replace(tzinfo=timezone.utc)
            messages.append((message_id, subject, date))

        return sorted(messages, key=lambda m: m[2])  # Sort by date

    def read_message(self, message_id: str, include_thread: bool = False) -> str:
        """Read message content.

        Args:
            message_id: ID of message to read
            include_thread: If True, include full conversation thread

        Returns:
            Full message content, optionally with thread context
        """
        filename = self._format_filename(message_id)

        # Check all folders - all received emails are now in inbox
        folders = ["inbox", "sent", "archive", "drafts"]
        message_content = None
        for folder in folders:
            path = self.email_dir / folder / filename
            if path.exists():
                message_content = path.read_text(encoding="utf-8")
                break

        if not message_content:
            raise ValueError(f"Message not found: {message_id}")

        if not include_thread:
            return message_content

        # Build and display the full thread
        return self._format_thread_display(message_id)

    def get_thread_messages(self, message_id: str) -> list[dict]:
        """Get all messages in the same thread as the given message.

        Args:
            message_id: Any message ID in the thread

        Returns:
            List of message dicts with id, headers, body, timestamp, and folder
        """
        # Find the root of the thread by following In-Reply-To chains backward
        thread_root = self._find_thread_root(message_id)

        # Collect all messages in the thread
        thread_messages: list[dict] = []
        self._collect_thread_messages(thread_root, thread_messages, set())

        # Sort by timestamp
        thread_messages.sort(key=lambda m: m["timestamp"])

        return thread_messages

    def _find_thread_root(self, message_id: str) -> str:
        """Find the root message of a thread by following In-Reply-To chains."""
        current_id = message_id
        last_valid_id = message_id  # Keep track of last valid message
        seen_ids = set()

        while current_id and current_id not in seen_ids:
            seen_ids.add(current_id)

            try:
                content = self.read_message(current_id)
                headers, _ = self._markdown_to_email(content)

                # Update last valid ID since we successfully read this message
                last_valid_id = current_id

                # If there's an In-Reply-To, follow it backward
                in_reply_to = headers.get("In-Reply-To")
                if in_reply_to:
                    # Clean up the message ID format
                    in_reply_to = in_reply_to.strip().strip("<>")
                    if not in_reply_to.startswith("<"):
                        in_reply_to = f"<{in_reply_to}>"
                    current_id = in_reply_to
                else:
                    # No parent found, this is the root
                    break

            except ValueError:
                # Message not found, return last valid message we found
                break

        return last_valid_id

    def _collect_thread_messages(
        self,
        message_id: str,
        collected: list[dict],
        seen: set[str],
        parent_timestamp: datetime | None = None,
    ) -> None:
        """Recursively collect all messages in a thread.

        A reply whose Date is unparseable inherits its parent's timestamp, so the
        stable sort in ``get_thread_messages`` keeps it after the message it
        answers instead of ranking it before it as the oldest mail.
        """
        if message_id in seen:
            return

        seen.add(message_id)

        try:
            content = self.read_message(message_id)
            headers, body = self._markdown_to_email(content)

            # Parse timestamp for sorting
            timestamp = self._parse_email_date(headers.get("Date", ""))
            # year 1 is the unparseable-date sentinel
            if timestamp.year == 1 and parent_timestamp is not None:
                timestamp = parent_timestamp

            # Find which folder this message is in
            folder = self._find_message_folder(message_id)

            message_info = {
                "id": message_id,
                "headers": headers,
                "body": body,
                "timestamp": timestamp,
                "folder": folder,
                "content": content,
            }
            collected.append(message_info)

            # Find all replies to this message
            replies = self._find_replies_to(message_id)
            for reply_id in replies:
                self._collect_thread_messages(reply_id, collected, seen, timestamp)

        except ValueError:
            # Message not found, skip
            pass

    def _find_replies_to(self, message_id: str) -> list[str]:
        """Find all messages that reply to the given message ID."""
        replies = []

        # Search all folders for messages with In-Reply-To pointing to message_id
        folders = ["inbox", "sent", "archive", "drafts"]
        for folder in folders:
            folder_path = self.email_dir / folder
            if not folder_path.exists():
                continue

            for email_file in folder_path.glob("*.md"):
                try:
                    content = email_file.read_text(encoding="utf-8")
                    headers, _ = self._markdown_to_email(content)

                    in_reply_to = headers.get("In-Reply-To", "").strip().strip("<>")
                    clean_message_id = message_id.strip("<>")

                    if in_reply_to == clean_message_id:
                        reply_id = headers.get("Message-ID", "")
                        if reply_id:
                            replies.append(reply_id)

                except Exception:
                    logger.warning(f"Error processing {email_file} for replies")
                    continue

        return replies

    def _find_message_folder(self, message_id: str) -> str:
        """Find which folder a message is stored in."""
        filename = self._format_filename(message_id)
        folders = ["inbox", "sent", "archive", "drafts"]

        for folder in folders:
            path = self.email_dir / folder / filename
            if path.exists():
                return folder

        return "unknown"

    def _parse_email_date(self, date_str: str) -> datetime:
        """Parse email date string to datetime object.

        A missing or unparseable date is ``datetime.min`` (UTC), so it ranks as
        the oldest mail rather than as arriving now.
        """
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        if not date_str:
            return oldest

        try:
            parsed = parsedate_to_datetime(date_str)
        except Exception:
            return oldest
        # A zone-less or "-0000" Date parses naive; RFC 5322 reads -0000 as
        # UTC, and every caller compares against aware datetimes.
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _format_thread_display(self, message_id: str) -> str:
        """Format a complete thread for display."""
        thread_messages = self.get_thread_messages(message_id)

        if not thread_messages:
            return self.read_message(message_id)

        output = []
        output.append("=" * 80)
        output.append(f"CONVERSATION THREAD ({len(thread_messages)} messages)")
        output.append("=" * 80)
        output.append("")

        for i, msg in enumerate(thread_messages):
            # Header for each message
            headers = msg["headers"]
            is_current = msg["id"] == message_id

            marker = ">>> CURRENT MESSAGE <<<" if is_current else ""
            output.append(f"[{i + 1}/{len(thread_messages)}] {marker}")
            output.append(f"From: {headers.get('From', 'Unknown')}")
            output.append(f"To: {headers.get('To', 'Unknown')}")
            output.append(f"Date: {headers.get('Date', 'Unknown')}")
            output.append(f"Subject: {headers.get('Subject', 'No Subject')}")
            output.append(f"Folder: {msg['folder']}")
            output.append("-" * 60)

            # Message body
            body = msg["body"].strip()
            if body:
                output.append(body)
            else:
                output.append("(Empty message)")

            output.append("")
            output.append("=" * 60)
            output.append("")

        return "\n".join(output)

    def _markdown_to_email(self, content: str) -> tuple[dict[str, str], str]:
        """Convert markdown format to email headers and body.

        Args:
            content: Full markdown message content

        Returns:
            Tuple of (headers dict, body string)

        Raises:
            ValueError: If message format is invalid
        """
        if not content or not content.strip():
            raise ValueError("Empty message")

        # Split headers and body
        parts = content.split("\n\n", 1)
        if len(parts) != 2:
            print(f"Warning: Message missing body separator, content: {content[:100]}...")
            # Try to handle messages with just headers
            if "\n" in content:
                return self._parse_headers(content), ""
            raise ValueError("Invalid message format")

        headers_text, body = parts
        return self._parse_headers(headers_text), body

    def _parse_headers(self, headers_text: str) -> dict[str, str]:
        """Parse email headers from text.

        Args:
            headers_text: Raw header text

        Returns:
            Dict of parsed headers. Repeated recipient headers are joined with
            ", ", and every recipient header gets its canonical spelling.
        """
        headers: dict[str, str] = {}
        for key, value in self._header_fields(headers_text):
            if recipient_key := _CANONICAL_RECIPIENT_HEADER.get(key.lower()):
                headers[recipient_key] = ", ".join(
                    v for v in (headers.get(recipient_key), value) if v
                )
                continue
            # The receiving MTA prepends its verdict. A later, sender-added
            # duplicate must not override it.
            if key != "Authentication-Results" or key not in headers:
                headers[key] = value
        return headers

    def _header_fields(self, headers_text: str) -> list[tuple[str, str]]:
        """Parse unfolded ``(name, value)`` pairs in order, keeping duplicates.

        ``Authentication-Results`` is returned with canonical casing.
        """
        fields: list[tuple[str, str]] = []
        current_key = None
        current_value: list[str] = []

        for line in headers_text.split("\n"):
            if not line:
                continue

            # Handle header continuation
            if line[0].isspace():
                if current_key:
                    current_value.append(line.strip())
                continue

            # Save previous header if any. Empty current_value is a valid
            # empty-value header (e.g. "X-GitHub-Labels:") and must be stored.
            if current_key:
                fields.append((current_key, " ".join(current_value)))
                current_value = []

            # Parse new header — partition on ":" handles both "Key: value" and
            # "Key:" (empty value, e.g. X-GitHub-Labels: from GitHub notifications).
            # Do not seed current_value with "" — a folded continuation would
            # then join as " <continued>" and leak a leading space into callers
            # that do not strip (e.g. _send_unlocked Message-ID/References).
            if ":" in line:
                current_key, _, value = line.partition(":")
                if current_key.lower() == "authentication-results":
                    current_key = "Authentication-Results"
                current_value = [value.lstrip()] if value.strip() else []
            else:
                print(f"Warning: Invalid header line: {line}", file=sys.stderr)
                current_key = None

        # Save last header (including empty-value)
        if current_key:
            fields.append((current_key, " ".join(current_value)))

        return fields

    def _validate_msmtp_config(self) -> bool:
        """Check if msmtp is properly configured and available.

        Returns:
            True if msmtp is available and configured, False otherwise
        """
        try:
            # Check if msmtp is installed
            subprocess.run(["msmtp", "--version"], capture_output=True, check=True, timeout=10)
            return True
        except (
            subprocess.CalledProcessError,
            FileNotFoundError,
            subprocess.TimeoutExpired,
        ):
            return False

    def _get_msmtp_account_for_address(self, from_address: str) -> str | None:
        """Get the appropriate msmtp account for a given from address.

        Args:
            from_address: The sender email address

        Returns:
            The msmtp account name to use, or None for default account
        """
        # For now, use simple domain-based mapping
        # This could be enhanced to read msmtp config file
        if "gmail.com" in from_address:
            return "gmail"
        return None  # Use default account

    def _build_message_index(self, folder: str) -> Dict[str, list[Dict]]:
        """Build an index of existing messages for fast duplicate detection.

        This eliminates the O(n²) problem by reading all existing messages once
        and building an in-memory index for O(1) lookups.

        Args:
            folder: The folder to index (inbox or sent)

        Returns:
            Dict mapping message keys to the metadata of every message filed
            under that key. A key can hold several messages: every reply in a
            thread shares the primary key, and dedup has to see all of them.
        """
        index: Dict[str, list[Dict]] = {}
        folder_path = self.email_dir / folder
        locally_sent = self._load_local_sends()

        for existing_file in folder_path.glob("*.md"):
            try:
                content = existing_file.read_text(encoding="utf-8")
                headers, existing_body = self._markdown_to_email(content)

                # Extract key metadata for comparison
                in_reply_to = headers.get("In-Reply-To", "").strip().strip("<>")
                references = headers.get("References", "").strip()
                subject = headers.get("Subject", "").strip()
                to_addr = headers.get("To", "").strip()
                from_addr = headers.get("From", "").strip()
                date_str = headers.get("Date", "").strip()

                # Missing/invalid dates cannot establish a dedup time window.
                msg_date = _dedup_date(date_str)

                # Only bodies recorded as locally sent can carry our send-audit
                # trailer; folder and From headers do not establish provenance.
                is_recorded_local_send = self._matches_local_send(
                    locally_sent.get(existing_file.name), existing_body
                )
                body_snippet = (
                    _body_dedup_snippet(existing_body, local_sent=is_recorded_local_send)
                    if existing_body
                    else ""
                )
                # Raw (unstripped) stored snippet: local data, so it is trusted.
                # Comparing the incoming raw snippet against it lets an incoming
                # echo of a locally-sent message (trailer included) still match.
                body_snippet_raw = _body_dedup_snippet(existing_body) if existing_body else ""

                # Create composite key from strong identifiers
                # Use In-Reply-To + Subject as primary key (most reliable for matching)
                key = f"{in_reply_to}|{subject}|{to_addr}"

                # Store metadata for comparison. Several files can share a
                # key (all replies in one thread do), so keep every one of
                # them instead of letting the last file win.
                entry = {
                    "in_reply_to": in_reply_to,
                    "references": references,
                    "subject": subject,
                    "to": to_addr,
                    "from": from_addr,
                    "date": msg_date,
                    "body_snippet": body_snippet,
                    "body_snippet_raw": body_snippet_raw,
                    "mime_digest": headers.get("X-Gptmail-Mime-Digest", ""),
                    "file": existing_file,
                }
                index.setdefault(key, []).append(entry)

                # Also index by subject+from for inbox messages
                if folder == "inbox":
                    alt_key = f"{subject}|{from_addr}"
                    if alt_key != key:
                        index.setdefault(alt_key, []).append(entry)

            except Exception as e:
                logger.debug(f"Error indexing {existing_file}: {e}")
                continue

        logger.debug(f"Built message index for {folder}: {len(index)} entries")
        return index

    def _get_message_key(self, email_msg: EmailMessage, folder: str) -> Tuple[str, str | None]:
        """Get indexing keys for a message.

        Args:
            email_msg: The message to get keys for
            folder: The folder context (inbox or sent)

        Returns:
            Tuple of (primary_key, alt_key)
        """
        in_reply_to = email_msg.get("In-Reply-To", "").strip().strip("<>")
        subject = email_msg.get("Subject", "").strip()
        to_addr = _joined_to(email_msg)
        from_addr = email_msg.get("From", "").strip()

        primary_key = f"{in_reply_to}|{subject}|{to_addr}"
        alt_key = f"{subject}|{from_addr}" if folder == "inbox" else None
        return primary_key, alt_key

    def _is_duplicate_message(self, email_msg: EmailMessage, folder: str) -> bool:
        """Check if a message is a duplicate based on content/metadata.

        This prevents duplicates when Gmail assigns a different Message-ID to sent emails.

        Args:
            email_msg: The email message to check
            folder: The folder to check in (inbox or sent)

        Returns:
            True if a duplicate is found, False otherwise
        """
        # Build index if not already built (happens once per sync)
        if not hasattr(self, "_message_index_cache"):
            self._message_index_cache = {}

        if folder not in self._message_index_cache:
            self._message_index_cache[folder] = self._build_message_index(folder)

        index = self._message_index_cache[folder]

        # Extract key metadata for comparison
        in_reply_to = email_msg.get("In-Reply-To", "").strip().strip("<>")
        references = email_msg.get("References", "").strip()
        subject = email_msg.get("Subject", "").strip()
        to_addr = _joined_to(email_msg)
        from_addr = email_msg.get("From", "").strip()
        date_str = email_msg.get("Date", "").strip()

        # Parse date for comparison (allow 2 minute window for clock differences).
        msg_date = _dedup_date(date_str)

        # Get message body for content comparison
        # Same extraction as the stored body, so a resynced copy compares equal.
        body = _stored_body(email_msg)

        # Fingerprint the whole body for comparison (ignore whitespace differences)
        body_snippets = {_body_dedup_snippet(body) if body else ""}
        if email_msg.is_multipart():
            # Older versions stored the same mail without lines for left-out parts.
            older = _stored_body(email_msg, include_notes=False)
            body_snippets.add(_body_dedup_snippet(older) if older else "")

        # Check index for potential duplicates using keys
        primary_key, alt_key = self._get_message_key(email_msg, folder)

        candidates: list[Dict] = []
        seen_files = set()
        for candidate_key in (primary_key, alt_key):
            if not candidate_key:
                continue
            for entry in index.get(candidate_key, []):
                if entry["file"] not in seen_files:
                    seen_files.add(entry["file"])
                    candidates.append(entry)

        digest = mime_digest(email_msg)
        # Check each candidate for actual duplicate
        for existing in candidates:
            # Body-only comparison cannot distinguish different attachments.
            # A sent copy stored without a digest is our own Markdown send; the
            # Sent copy the server returns is multipart/alternative, so that
            # echo is compared on its text alone. Anything that carries more
            # (an attachment) is not that echo: an attachment-only mail must
            # not be dropped because a plain mail with the same envelope and
            # an empty body was stored first (gptme/gptme-contrib#4401).
            if (
                folder != "sent"
                or existing.get("mime_digest")
                or (digest and carries_more_than_text(email_msg))
            ):
                if (digest or existing.get("mime_digest")) and digest != existing.get(
                    "mime_digest"
                ):
                    continue
            # Compare key fields
            matches = []

            # For sent emails, In-Reply-To and References are strong indicators
            if in_reply_to and existing["in_reply_to"] == in_reply_to:
                matches.append("in_reply_to")

            if references and existing["references"] == references:
                matches.append("references")

            # Subject match (exact)
            if subject and existing["subject"] == subject:
                matches.append("subject")

            # To/From match (normalize by removing quotes and extra whitespace)
            def normalize_addr(addr):
                """Normalize email address by removing quotes and extra whitespace."""
                return addr.strip().strip('"').strip()

            if to_addr and normalize_addr(existing["to"]) == normalize_addr(to_addr):
                matches.append("to")

            # Compare the address, not the header text: a re-synced copy may
            # format the display name differently.
            if from_addr and (
                normalize_addr(existing["from"]) == normalize_addr(from_addr)
                or _bare_address(existing["from"]) == (_bare_address(from_addr) or None)
            ):
                matches.append("from")

            # Date match (within 2 minutes)
            time_diff = None
            if msg_date and existing["date"]:
                time_diff = abs((msg_date - existing["date"]).total_seconds())
                if time_diff < 120:  # 2 minutes
                    matches.append("date")

            # Body content match (whole body, whitespace-normalized)
            same_body = body_snippets & {existing["body_snippet"], existing["body_snippet_raw"]}
            if existing["body_snippet"] and any(same_body):
                matches.append("body")

            # Consider it a duplicate if we have strong matches
            # For sent emails: In-Reply-To + Subject + To + Date, with the same body
            # For inbox emails: need stricter matching including body
            if folder == "sent":
                # A different body is a different message ("CORRECTION: ..."
                # a minute later), not a copy (gptme/gptme-contrib#3092). The
                # Sent copy of a local send still matches: its body is the
                # stored one, minus the recorded send-audit trailer.
                if not same_body:
                    continue
                # Strong match: In-Reply-To + Date + (Subject or Body)
                if (
                    "in_reply_to" in matches
                    and "date" in matches
                    and ("subject" in matches or "body" in matches)
                ):
                    return True
                # Alternative: Subject + To + Date (for emails without In-Reply-To)
                if "subject" in matches and "to" in matches and "date" in matches:
                    return True
            else:  # inbox
                # Same thread and text from a *different* sender is a separate
                # reply ("Sounds good!" from two people), not a copy. The same
                # text from the same sender long after the stored copy is a
                # new message too, so bound the window when both dates parse.
                if (
                    "in_reply_to" in matches
                    and "body" in matches
                    and "from" in matches
                    and (time_diff is None or time_diff <= _SAME_THREAD_DUP_WINDOW_S)
                ):
                    return True
                if (
                    "subject" in matches
                    and "from" in matches
                    and "body" in matches
                    and "date" in matches
                ):
                    return True

        return False

    def _get_sync_state_path(self, folder: str) -> Path:
        """Get path to sync state file for a folder."""
        return self.email_dir / f".sync_state_{folder}.json"

    def _load_sync_state(self, folder: str) -> set[str]:
        """Load set of already-processed maildir filenames.

        A state file that cannot be parsed, or has the wrong shape, counts as
        empty: the next save replaces it.
        """
        state_path = self._get_sync_state_path(folder)
        if state_path.exists():
            import json

            try:
                data = json.loads(state_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                # ValueError covers JSONDecodeError and UnicodeDecodeError.
                return set()
            entries = data.get("processed_files", []) if isinstance(data, dict) else None
            if isinstance(entries, list) and all(isinstance(e, str) for e in entries):
                return set(entries)
            print(f"Warning: Ignoring malformed sync state: {state_path}")
        return set()

    def _prune_sync_state(
        self, folder: str, processed_files: set[str], maildir_folder: Path
    ) -> set[str]:
        """Prune stale entries from sync state.

        Removes entries for maildir files that no longer exist, preventing
        unbounded state growth. Returns the pruned set.

        A maildir that cannot be listed, or lists as empty, is more likely
        unmounted or not populated yet than emptied. Pruning then would forget
        every message and re-import archived mail when the maildir returns.
        """
        if not processed_files:
            return processed_files

        # Build set of currently existing maildir filenames (normalized)
        existing_maildir_files: set[str] = set()
        try:
            for subdir in ["cur", "new"]:
                # iterdir() raises on a missing or unreadable directory, where
                # glob() can report it as empty.
                for msg_path in (maildir_folder / subdir).iterdir():
                    if msg_path.name != ".gitkeep":
                        # Normalize filename by stripping flags
                        normalized = msg_path.name.split(":")[0]
                        existing_maildir_files.add(normalized)
        except OSError as e:
            print(f"Warning: Keeping sync state, cannot list maildir: {e}")
            return processed_files
        if not existing_maildir_files:
            return processed_files

        # Remove entries that no longer exist
        stale_entries = processed_files - existing_maildir_files
        if stale_entries:
            pruned = processed_files - stale_entries
            print(
                f"Pruned {len(stale_entries)} stale entries from sync state "
                "(files no longer in maildir)"
            )
            return pruned
        return processed_files

    def _save_sync_state(self, folder: str, processed_files: set[str]) -> None:
        """Atomically save the processed maildir filenames."""
        import json

        state_path = self._get_sync_state_path(folder)
        temp_path = state_path.with_name(f".{state_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with os.fdopen(open_private(temp_path), "w") as f:
                json.dump({"processed_files": sorted(processed_files)}, f)
            os.replace(temp_path, state_path)
        except OSError as e:
            temp_path.unlink(missing_ok=True)
            print(f"Warning: Could not save sync state: {e}")

    def sync_from_maildir(self, folder: str) -> None:
        """Sync messages while serializing each folder's state transaction."""
        lock_path = self.locks_dir / f"sync_state_{folder}.lock"
        with FileLock(lock_path):
            self._sync_from_maildir_locked(folder)

    def _sync_from_maildir_locked(self, folder: str) -> None:
        """Sync messages from external maildir to markdown format.

        This imports emails from the external maildir (e.g., Gmail via mbsync)
        into the workspace storage as markdown files.

        Optimized for incremental sync: tracks which maildir files have been
        processed to avoid re-reading unchanged files on subsequent syncs.
        For large mailboxes (10k+ emails), this reduces sync time from 60-90s
        to under 5s when no new mail.

        Args:
            folder: Folder to sync - supports "inbox" and "sent" (configure via MAILDIR_INBOX/MAILDIR_SENT env vars)
        """

        # Choose appropriate external maildir from folder mappings
        if folder not in self.external_maildir_folders:
            available = ", ".join(sorted(self.external_maildir_folders.keys()))
            raise ValueError(
                f"Unknown folder '{folder}'. Available folders: {available}. "
                f"Add MAILDIR_{folder.upper()} environment variable to configure."
            )
        maildir_folder = self.external_maildir_folders[folder]

        if not maildir_folder.exists():
            print(f"Warning: Maildir folder does not exist: {maildir_folder}")
            return

        success = 0
        failed = 0
        skipped = 0
        already_processed = 0

        # OPTIMIZATION 1: Load sync state to skip already-processed files
        processed_files = self._load_sync_state(folder)
        initial_processed_count = len(processed_files)

        # OPTIMIZATION 2: Pre-load existing markdown filenames into a set
        # This avoids N filesystem existence checks (O(1) set lookup instead)
        save_dir = self.email_dir / folder
        save_dir.mkdir(parents=True, exist_ok=True)
        existing_files = {f.name for f in save_dir.glob("*.md")}

        # Process messages in both cur/ (read) and new/ (unread) directories
        for subdir in ["cur", "new"]:
            subdir_path = maildir_folder / subdir
            if not subdir_path.exists():
                continue

            for msg_path in subdir_path.glob("*"):
                if msg_path.name == ".gitkeep":
                    continue

                # OPTIMIZATION 1: Skip already-processed maildir files entirely
                # This avoids reading/parsing 11k files on subsequent syncs
                # Normalize filename by stripping flags (files move from new/ to cur/ with flags like :2,S)
                maildir_filename = msg_path.name.split(":")[0]
                if maildir_filename in processed_files:
                    already_processed += 1
                    continue

                try:
                    # Parse flags from filename (only relevant for cur/)
                    flags = ""
                    if subdir == "cur" and ":" in msg_path.name:
                        _, flags = msg_path.name.split(":", 1)

                    # Read message with proper policy
                    msg_bytes = msg_path.read_bytes()
                    email_msg = message_from_bytes(msg_bytes, policy=IMPORT_POLICY)

                    # Get Message-ID
                    raw_message_id = email_msg["Message-ID"]
                    message_id = _single_line_header(raw_message_id) if raw_message_id else ""
                    if not message_id:
                        # Common from devices, scripts and web forms.
                        message_id = generated_message_id(email_msg, msg_bytes)
                        del email_msg["Message-ID"]
                        email_msg["Message-ID"] = message_id

                    # Check if we already have this message in any folder
                    filename = self._format_filename(message_id)
                    filename = filename.replace("/", "_")

                    # OPTIMIZATION 2: Use pre-loaded set instead of filesystem check
                    md_path = save_dir / filename

                    if filename in existing_files:
                        skipped += 1
                        # Mark as processed so we don't re-check next time
                        processed_files.add(maildir_filename)
                        continue

                    # Check for duplicates by content/metadata (prevents Gmail Message-ID reassignment duplicates)
                    if self._is_duplicate_message(email_msg, folder):
                        skipped += 1
                        # Mark as processed to avoid re-checking on next sync
                        processed_files.add(maildir_filename)
                        print(
                            f"Skipping duplicate message (different Message-ID): {message_id[:50]}..."
                        )
                        continue

                    # Ensure the directory exists
                    save_dir.mkdir(parents=True, exist_ok=True)

                    md_path = save_dir / filename
                    with self._message_store_lock():
                        # Checked here, not from the preload: receive() or another
                        # folder's sync may have stored this filename since.
                        if md_path.exists():
                            skipped += 1
                            processed_files.add(maildir_filename)
                            continue
                        content = self._stored_form_for_filing(filename, email_msg)
                        if self._conflicts_with_stored(filename, content):
                            skipped += 1
                            processed_files.add(maildir_filename)
                            print(f"Skipping conflicting Message-ID: {message_id[:50]}...")
                            continue

                        write_private_text(md_path, content)
                    success += 1

                    # Track successful sync for incremental optimization
                    processed_files.add(maildir_filename)
                    existing_files.add(filename)

                    # Store flags for future use
                    if flags:
                        print(f"Found flags for {message_id}: {flags}")

                    # For sent emails, extract In-Reply-To to mark original as replied
                    if folder == "sent" and "In-Reply-To" in email_msg:
                        raw_in_reply_to = email_msg["In-Reply-To"]
                        in_reply_to = (
                            _single_line_header(raw_in_reply_to) if raw_in_reply_to else ""
                        )
                        if in_reply_to:
                            self._mark_replied(in_reply_to, message_id)
                            print(f"Marked {in_reply_to} as replied by {message_id}")

                except OSError as e:
                    print(f"Error processing {msg_path}: {e}")
                    failed += 1
                    # An overlong Message-ID cannot become a valid filename on
                    # retry. Other I/O failures (including permissions) may be
                    # repaired without changing the message.
                    if e.errno == errno.ENAMETOOLONG:
                        processed_files.add(maildir_filename)
                    continue
                except Exception as e:
                    print(f"Error processing {msg_path}: {e}")
                    failed += 1
                    # Still mark as processed to avoid re-trying on next sync
                    processed_files.add(maildir_filename)
                    continue

        # Prune stale entries and save sync state for incremental optimization
        processed_files = self._prune_sync_state(folder, processed_files, maildir_folder)
        if len(processed_files) != initial_processed_count:
            self._save_sync_state(folder, processed_files)

        # Report results with optimization stats
        if already_processed > 0:
            print(
                f"Synced {folder}: {success} new, {failed} failed, {skipped} skipped (already exist), "
                f"{already_processed} skipped (previously synced)"
            )
        else:
            print(
                f"Synced {folder}: {success} succeeded, {failed} failed, {skipped} skipped (already exist)"
            )

    def export_to_maildir(self, folder: str, dest_maildir: Path) -> dict[str, int | str]:
        """Export messages from markdown format to maildir.

        This exports emails from the workspace storage as markdown files
        to a maildir directory that can be read by mail clients like neomutt.

        Args:
            folder: Folder to export - supports "inbox", "sent", "drafts", "archive"
            dest_maildir: Path to destination maildir directory

        Returns:
            dict: Statistics with 'success', 'failed', 'skipped' counts
        """
        import socket
        import time

        # Map folder to source directory
        folder_map = {
            "inbox": self.email_dir / "inbox",
            "sent": self.email_dir / "sent",
            "drafts": self.email_dir / "drafts",
            "archive": self.email_dir / "archive",
        }

        if folder not in folder_map:
            raise ValueError(f"Unknown folder: {folder}. Supported: {list(folder_map.keys())}")

        source_dir = folder_map[folder]

        if not source_dir.exists():
            return {
                "success": 0,
                "failed": 0,
                "skipped": 0,
                "error": f"Source folder does not exist: {source_dir}",
            }

        # Create maildir structure
        for subdir in ["cur", "new", "tmp"]:
            (dest_maildir / subdir).mkdir(parents=True, exist_ok=True)

        success = 0
        failed = 0
        skipped = 0

        hostname = socket.gethostname()

        locally_sent = self._load_local_sends()
        # Export each markdown file to maildir format
        for md_file in source_dir.glob("*.md"):
            try:
                # Read markdown content
                content = md_file.read_text(encoding="utf-8")

                # Generate unique maildir filename
                # Format: <timestamp>.<unique>.<hostname>:2,<flags>
                # :2,S means Seen (read) flag
                timestamp = int(time.time() * 1000)  # milliseconds for uniqueness
                unique_id = md_file.stem
                filename = f"{timestamp}.{unique_id}.{hostname}:2,S"

                # Write to maildir cur/ directory (for read messages)
                dest_file = dest_maildir / "cur" / filename
                _, body = self._markdown_to_email(content)
                markdown_body = folder == "drafts" or self._matches_local_send(
                    locally_sent.get(md_file.name), body
                )
                write_private_text(dest_file, as_mime(content, markdown_body=markdown_body))

                success += 1

            except Exception as e:
                print(f"Failed to export {md_file.name}: {e}")
                failed += 1
                continue

        print(f"Exported {folder}: {success} succeeded, {failed} failed, {skipped} skipped")

        return {
            "success": success,
            "failed": failed,
            "skipped": skipped,
        }

    def import_from_maildir(self, source_maildir: Path, folder: str) -> dict[str, int | str]:
        """Import messages from maildir format to markdown.

        This imports emails from a maildir directory (as used by mail clients)
        to the workspace storage as markdown files.

        Args:
            source_maildir: Path to source maildir directory
            folder: Destination folder - supports "inbox", "sent", "drafts", "archive"

        Returns:
            dict: Statistics with 'success', 'failed', 'skipped' counts
        """
        # Map folder to destination directory
        folder_map = {
            "inbox": self.email_dir / "inbox",
            "sent": self.email_dir / "sent",
            "drafts": self.email_dir / "drafts",
            "archive": self.email_dir / "archive",
        }

        if folder not in folder_map:
            raise ValueError(f"Unknown folder: {folder}. Supported: {list(folder_map.keys())}")

        dest_dir = folder_map[folder]
        dest_dir.mkdir(parents=True, exist_ok=True)

        success = 0
        failed = 0
        skipped = 0

        # Import from both cur/ (read) and new/ (unread) directories
        for subdir in ["cur", "new"]:
            maildir_subdir = source_maildir / subdir

            if not maildir_subdir.exists():
                continue

            # Process each maildir file
            for maildir_file in maildir_subdir.iterdir():
                if not maildir_file.is_file():
                    continue

                try:
                    raw = maildir_file.read_bytes()
                    email_msg = message_from_bytes(raw, policy=IMPORT_POLICY)
                    if not email_msg.keys():
                        print(f"Invalid format (no mail headers): {maildir_file.name}")
                        failed += 1
                        continue
                    message_id = _single_line_header(email_msg["Message-ID"] or "")
                    if not message_id:
                        message_id = generated_message_id(email_msg, raw)
                        del email_msg["Message-ID"]
                        email_msg["Message-ID"] = message_id
                    content = _stored_form(email_msg)

                    # Generate filename from message ID
                    filename = self._format_filename(message_id)
                    dest_file = dest_dir / filename

                    with self._message_store_lock():
                        content = self._exported_original(
                            filename, content
                        ) or self._stored_form_for_filing(filename, email_msg)
                        # Skip if already exists, or if it would shadow a
                        # different message held in another folder.
                        if dest_file.exists() or self._conflicts_with_stored(filename, content):
                            skipped += 1
                            continue

                        # Write to markdown storage
                        write_private_text(dest_file, content)
                    success += 1

                except Exception as e:
                    print(f"Failed to import {maildir_file.name}: {e}")
                    failed += 1
                    continue

        print(f"Imported {folder}: {success} succeeded, {failed} failed, {skipped} skipped")

        return {
            "success": success,
            "failed": failed,
            "skipped": skipped,
        }
