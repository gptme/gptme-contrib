"""Receive-only inbox publication for forced-command agent mail.

This is the recipient half of a receive-only transport. A peer sends one message
on stdin and the receiver validates it and publishes it under
``messages/inbox/`` — nothing else. Because the whole transport is one command,
an operator can pin a sender's key with a forced command in ``authorized_keys``::

    command="gptmail agent receive --expect-sender alice",restrict ssh-ed25519 AAAA... alice

Always include ``--expect-sender``: without it the sender binding below is not
enforced and the key can post as any peer.

The sender then never needs a login shell on the recipient, and the recipient's
safety tier no longer depends on the least trusted sibling that can message it.

Security properties enforced here (the receiver is the trust boundary):

- **Bounded.** At most :data:`MAX_MESSAGE_BYTES` are read; the receiver never
  buffers an unbounded stream.
- **No client-chosen paths or commands.** The filename is derived from validated
  frontmatter; ``SSH_ORIGINAL_COMMAND`` is only *compared*, never executed.
  Only a receive invocation is accepted, so ``ssh recipient 'ls'`` fails loudly
  instead of feeding ``ls`` to the receiver as an empty message.
- **Validated frontmatter.** ``from``, ``to`` and ``subject`` must be present,
  the sender must be a plain token (no separators), so it cannot shape a path,
  and the subject must be a single line without control characters.
- **Per-key sender binding.** ``expected_sender`` (from a forced command such as
  ``command="gptmail agent receive --expect-sender alice"``, or
  ``GPTMAIL_SENDER`` when ``PermitUserEnvironment`` is enabled) must match the
  message's ``from``. ``expected_host`` (``--expect-host``) does the same for
  ``from_host``, for an agent whose machines each have their own key.
- **Addressed-to-self.** When the recipient knows its own name, a message
  addressed elsewhere is refused rather than silently filed.
- **Atomic, no-clobber publication.** The message is written to a dot-prefixed
  staging file in the inbox and hard-linked into place, so a reader never sees a
  partial file and a concurrent publication cannot overwrite an existing
  message. Arrival time is receiver-stamped (the sender's mtime is discarded).
- **Reply fencing.** A reply may carry ``reply_fence``, the epoch of the
  sender's cross-host ``agent-msg:reply:`` claim (gptme-contrib#2797). Per
  (sender, ``in_reply_to``) the inbox records the highest fence it accepted and
  refuses a lower one, so a holder that slept past its lease cannot deliver
  after the new holder's reply has landed. It cannot stop a late holder that
  delivers *first*; that window belongs to the claim lease. Replies without a
  fence are accepted as before.

Email-stack-free, like the rest of ``gptmail.transport.agent``: no
``imaplib``/``smtplib`` imports, so it runs in an isolated LXC.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import yaml

from gptmail.communication_utils.private_io import ensure_private_dir
from gptmail.transport.agent import _FM_DELIM, HOST_NAME, meta_of, split_frontmatter

#: A single message, not a bulk import. Guards the receiver against a stream.
MAX_MESSAGE_BYTES = 4 * 1024 * 1024

#: Claim epochs are SQLite integers; anything larger is not a real fence.
MAX_REPLY_FENCE = 2**63 - 1

#: Per-inbox ledger of the highest accepted reply fence. Dot-prefixed, so
#: readers that glob ``*.md`` never see it.
REPLY_FENCES_FILE = ".reply-fences.json"

#: Client commands accepted when ``SSH_ORIGINAL_COMMAND`` is set. Under a forced
#: command sshd runs the forced command anyway; this only decides whether the
#: sender's *request* is a receive invocation or an attempt to use us as a shell.
_RECEIVE_PREFIXES = (
    ("gptmail", "agent", "receive"),
    ("uv", "run", "gptmail", "agent", "receive"),
)

#: A sender name becomes part of a filename, so keep it a plain token.
_SENDER_TOKEN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")

#: Line breaks and other control characters. A tab is harmless and stays allowed.
_HEADER_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")

#: Same rule as ``AgentTransport`` uses for mailbox names.
_MAILBOX_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

#: A shell-free word: enough for ``--flag=value``, no metacharacters.
_PLAIN_WORD = re.compile(r"^[-A-Za-z0-9_./@=:]+$")

#: A leading ``NAME=value`` env assignment (e.g. ``AGENT_NAME=bob``).
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=[-A-Za-z0-9_./@:]*$")


class ReceiveError(ValueError):
    """A message or invocation the receive-only endpoint refuses."""


def check_original_command(original: str | None) -> None:
    """Refuse a client-requested command that is not the receive verb.

    ``ssh recipient 'ls'`` under a forced command would otherwise run the
    forced command with ``ls`` in ``SSH_ORIGINAL_COMMAND`` and an empty stdin,
    which reads as a confusing "empty message". Refusing here makes the
    restriction observable instead.
    """
    if not original or not original.strip():
        return
    tokens = original.split()
    # A leading env assignment is how an operator sets AGENT_NAME for the
    # addressee check; it is never executed here, so accept a plain one.
    while tokens and _ENV_ASSIGN.fullmatch(tokens[0]):
        tokens.pop(0)
    # Absolute executable paths are valid requests too. These words are never
    # executed here: sshd already chose the operator's forced command.
    normalized = list(tokens)
    for index in (0, 2):
        if index == 2 and normalized[:2] != ["uv", "run"]:
            continue
        if index < len(normalized) and normalized[index].startswith("/"):
            if not _PLAIN_WORD.fullmatch(normalized[index]):
                break
            normalized[index] = Path(normalized[index]).name
    for prefix in _RECEIVE_PREFIXES:
        if tuple(normalized[: len(prefix)]) == prefix:
            # Arguments are ignored (the forced command decides what runs), but
            # they must stay plain words: no shell metacharacters, so the
            # request cannot look like a compound command.
            if all(_PLAIN_WORD.fullmatch(token) for token in tokens[len(prefix) :]):
                return
    raise ReceiveError(
        "receive-only endpoint: refused command "
        f"{original!r}; only 'gptmail agent receive' is accepted"
    )


def _safe_part(value: object, *, limit: int, fallback: str) -> str:
    """Reduce ``value`` to characters that are safe in a filename component."""
    text = "".join(c if c.isalnum() or c in "-_" else "-" for c in str(value))
    text = text[:limit].strip("-")
    return text or fallback


def message_filename(meta: dict, *, now: datetime | None = None) -> str:
    """A safe inbox filename derived from validated frontmatter.

    The timestamp is generated here rather than taken from the message, so a
    sender cannot choose (or collide on) a name, and arrival order stays
    monotonic in the filename.
    """
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S-%f")
    sender = _safe_part(meta.get("from"), limit=20, fallback="unknown")
    subject = _safe_part(meta.get("subject"), limit=40, fallback="message")
    return f"{stamp}-{sender}-{subject}.md"


def validate_message(
    raw: str,
    *,
    expected_sender: str | None = None,
    expected_host: str | None = None,
    self_name: str | None = None,
    self_host: str | None = None,
) -> dict:
    """Validate one received message and return its frontmatter mapping.

    Raises :class:`ReceiveError` for anything the endpoint should not publish.
    """
    if "\x00" in raw:
        raise ReceiveError("refused: message contains a NUL byte")
    # Readers open stored messages with universal newlines, which turn a CR into
    # a line break. Validate exactly the text they will parse.
    if "\r" in raw:
        raise ReceiveError("refused: message contains a carriage return")
    # Reject aliases before construction, including aliases in optional/unknown
    # fields and YAML merge keys. Otherwise a bounded document can expand during
    # parsing or later when a mailbox consumer stringifies its metadata.
    parts = _FM_DELIM.split(raw, maxsplit=2) if raw.startswith("---") else []
    if len(parts) == 3:
        try:
            if any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(parts[1])):
                raise ReceiveError(
                    "refused: YAML aliases (including aliased collections) are not allowed"
                )
        except yaml.YAMLError as exc:
            raise ReceiveError("refused: message has no valid YAML frontmatter") from exc
    meta, body = split_frontmatter(raw)
    if meta is None:
        raise ReceiveError("refused: message has no valid YAML frontmatter")

    # Never stringify untrusted YAML collections: aliased lists can have an
    # exponentially larger repr than their bounded input document.
    for field in ("from", "to", "subject"):
        value = meta.get(field)
        if value is None:
            raise ReceiveError(f"refused: message has no '{field}' field")
        if not isinstance(value, str):
            raise ReceiveError(f"refused: '{field}' must be a string")
        if field in ("from", "to") and value != value.strip():
            # We publish the original bytes; accept only addresses downstream
            # readers and reply routing will interpret the same way.
            raise ReceiveError(f"refused: '{field}' has surrounding whitespace")
    # Ancestor reads follow one parent ID; do not publish shapes that watches
    # can parse but the ordinary thread reader cannot consume.
    parent = meta.get("in_reply_to")
    if parent is not None and not isinstance(parent, str):
        raise ReceiveError("refused: 'in_reply_to' must be a string")
    for field in ("from_host", "to_host", "receipt_for"):
        if meta.get(field) is not None and not isinstance(meta[field], str):
            raise ReceiveError(f"refused: '{field}' must be a string")
    for field in ("from_host", "to_host"):
        if meta.get(field) and not HOST_NAME.fullmatch(meta[field].lower()):
            raise ReceiveError(f"refused: '{field}' is not a valid host name")
    fence = meta.get("reply_fence")
    if fence is not None:
        # bool is an int subclass; YAML ``true`` is not a fence.
        if isinstance(fence, bool) or not isinstance(fence, int):
            raise ReceiveError("refused: 'reply_fence' must be an integer")
        if not 1 <= fence <= MAX_REPLY_FENCE:
            raise ReceiveError("refused: 'reply_fence' is out of range")
        if not parent:
            raise ReceiveError("refused: 'reply_fence' requires 'in_reply_to'")
    sender = meta["from"].lower()
    recipient = meta["to"].lower()
    subject = meta["subject"].strip()
    if not sender:
        raise ReceiveError("refused: message has no 'from' field")
    if not _SENDER_TOKEN.fullmatch(sender):
        raise ReceiveError(f"refused: invalid sender name {sender!r}")
    if not recipient:
        raise ReceiveError("refused: message has no 'to' field")
    if not subject:
        raise ReceiveError("refused: message has no 'subject' field")
    # Check the value readers will parse; only a block scalar's final newline is
    # tolerated. ``subject`` above lost any line separators at its ends.
    if _HEADER_CONTROL.search(meta["subject"].removesuffix("\n")):
        # Listings print one line per message and scripts parse them.
        raise ReceiveError("refused: 'subject' contains a line break or control character")
    if not body.strip():
        raise ReceiveError("refused: message has an empty body")

    if expected_sender and sender != expected_sender.strip().lower():
        raise ReceiveError(
            f"refused: this key is bound to sender {expected_sender!r}, message claims {sender!r}"
        )
    from_host = (meta.get("from_host") or "").lower()
    if expected_host and from_host != expected_host.strip().lower():
        raise ReceiveError(
            f"refused: this key is bound to host {expected_host!r}, message claims {from_host!r}"
        )
    if self_name and recipient != self_name.strip().lower():
        raise ReceiveError(f"refused: message is addressed to {recipient!r}, not {self_name!r}")
    to_host = (meta.get("to_host") or "").lower()
    if self_host and to_host and to_host != self_host.strip().lower():
        raise ReceiveError(f"refused: message is addressed to host {to_host!r}, not {self_host!r}")
    return meta


def _link_no_clobber(staged: Path, inbox: Path, filename: str, *, limit: int = 100) -> Path:
    """Hard-link ``staged`` into ``inbox`` without ever replacing a message."""
    stem = filename[:-3] if filename.endswith(".md") else filename
    for attempt in range(1, limit + 1):
        name = filename if attempt == 1 else f"{stem}-{attempt}.md"
        destination = inbox / name
        try:
            os.link(staged, destination)
        except FileExistsError:
            continue  # A concurrent or earlier message owns this name.
        except OSError as exc:  # e.g. a directory squatting on the name
            raise ReceiveError(f"refused: cannot publish {name}: {exc}") from exc
        return destination
    raise ReceiveError(f"refused: too many name collisions for {filename!r} in {inbox}")


def publish_message(
    raw: str,
    inbox: Path,
    *,
    expected_sender: str | None = None,
    expected_host: str | None = None,
    self_name: str | None = None,
    self_host: str | None = None,
) -> Path:
    """Validate ``raw`` and publish it into ``inbox`` atomically.

    Returns the published path. Readers glob ``*.md``, so the dot-prefixed
    staging file is invisible until the link makes it a complete message.
    """
    # Match readers' universal-newline handling before both validation and
    # storage. Older senders can still deliver CRLF or lone-CR messages safely.
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    meta = validate_message(
        raw,
        expected_sender=expected_sender,
        expected_host=expected_host,
        self_name=self_name,
        self_host=self_host,
    )
    raw_id = meta.get("message_id")
    logical_id = raw_id if isinstance(raw_id, str) and raw_id else None
    fence = meta.get("reply_fence")
    ensure_private_dir(inbox, tighten_existing=False)
    if logical_id is None and fence is None:
        return _stage_and_link(raw, inbox, meta)
    # The message-id dedupe scan and the link must be one step, like fence
    # admission: two concurrent retries of the same push would otherwise both
    # miss each other in the scan and both publish (the second as ``-2.md``).
    with _inbox_publish_lock(inbox):
        if logical_id is not None:
            existing = _find_delivered(inbox, logical_id, meta["from"], meta.get("from_host"))
            if existing is not None:
                # A legacy pull or previous push already delivered this logical
                # message. Keep its local read/replied stamps; do not republish.
                return existing
        if fence is not None:
            # Admitting fence 2 and linking it must also be one step, or a
            # concurrent fence 1 could be admitted after the ledger moved on
            # yet link into the inbox before fence 2 does.
            _admit_reply_fence(inbox, meta["from"].lower(), meta["in_reply_to"], fence)
        return _stage_and_link(raw, inbox, meta)


def _find_delivered(
    inbox: Path, logical_id: str, sender: str, from_host: object = None
) -> Path | None:
    """Return the inbox file already holding ``logical_id`` from ``sender``.

    The same agent on another machine is another sender: its ``from_host`` has to
    match too, and an absent one only matches an absent one.
    """
    host = str(from_host or "").strip().lower()
    for existing in sorted(inbox.glob("*.md")):
        prior = meta_of(existing) or {}
        prior_sender = prior.get("from")
        if (
            prior.get("message_id", existing.name) == logical_id
            and isinstance(prior_sender, str)
            and prior_sender.lower() == sender.lower()
            and str(prior.get("from_host") or "").strip().lower() == host
        ):
            return existing
    return None


def _stage_and_link(raw: str, inbox: Path, meta: dict) -> Path:
    filename = message_filename(meta)
    fd, staged_name = tempfile.mkstemp(prefix=".receive-", dir=inbox)
    staged = Path(staged_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(raw if raw.endswith("\n") else raw + "\n")
        arrival = time.time()
        os.utime(staged, (arrival, arrival))  # Discard a sender-chosen mtime.
        return _link_no_clobber(staged, inbox, filename)
    finally:
        staged.unlink(missing_ok=True)


@contextlib.contextmanager
def _inbox_publish_lock(inbox: Path) -> Iterator[None]:
    """Serialize dedupe/fence checks and inbox publication for one inbox.

    The lock file keeps its historical reply-fence name so receivers running
    an older gptmail still exclude each other during an upgrade.
    """
    with open(inbox / (REPLY_FENCES_FILE + ".lock"), "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _admit_reply_fence(inbox: Path, sender: str, parent: str, fence: int) -> None:
    """Refuse ``fence`` if a higher one was accepted for this reply, else record it.

    The sender is bound by ``--expect-sender``, so one peer cannot raise the
    fence on another peer's replies. Equal fences pass: the same holder may
    retry or send a follow-up. The caller holds :func:`_inbox_publish_lock`.
    """
    ledger = inbox / REPLY_FENCES_FILE
    key = f"{sender}\n{parent}"
    try:
        fences = json.loads(ledger.read_text(encoding="utf-8"))
    except FileNotFoundError:
        fences = {}
    except (OSError, ValueError) as exc:
        # Fail closed: a lost ledger would re-admit every stale reply.
        raise ReceiveError(f"refused: reply-fence ledger unreadable: {exc}") from exc
    if not isinstance(fences, dict):
        raise ReceiveError("refused: reply-fence ledger is not a mapping")
    accepted = fences.get(key)
    if accepted is not None and (isinstance(accepted, bool) or not isinstance(accepted, int)):
        raise ReceiveError(f"refused: reply-fence ledger entry for {parent!r} is corrupt")
    if accepted is not None and fence < accepted:
        raise ReceiveError(
            f"refused: stale reply fence {fence} for {parent!r}; "
            f"fence {accepted} was already accepted"
        )
    if accepted != fence:
        fences[key] = fence
        fd, staged = tempfile.mkstemp(prefix=".reply-fences-", dir=inbox)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(fences, output, sort_keys=True)
            os.replace(staged, ledger)
        except BaseException:
            Path(staged).unlink(missing_ok=True)
            raise


def mailbox_inbox(messages_dir: Path, mailbox: str) -> Path:
    """Resolve ``messages/`` plus a mailbox name to its inbox directory."""
    name = (mailbox or "default").strip().lower()
    if name == "default":
        return messages_dir / "inbox"
    if not _MAILBOX_NAME.fullmatch(name):
        raise ReceiveError(
            f"refused: invalid mailbox name {mailbox!r}; use lowercase letters, digits, '-' or '_'"
        )
    return messages_dir / "mailboxes" / name / "inbox"
