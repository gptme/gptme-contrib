"""Agent transport: filesystem inter-agent messaging.

Implements the :class:`~gptmail.transport.Transport` seam over a filesystem
``messages/{inbox,outbox}`` layout — the medium ``scripts/agent-msg.py`` uses for
SSH inter-agent messages. This module imports **nothing email-related** (no
``imaplib``/``smtplib``, no ``lib.AgentEmail``, no ``transport.email``), so
inter-agent messaging stays testable in isolated LXC sessions with no email
infra. A guard test (``test_agent_transport_no_email_imports.py``) locks that in.

Two deliberate design choices, both resolved with Bob (see task
``fold-agent-msg-into-gptmail-single-comms-tool``):

- **Sync-agnostic (Q2).** The transport only reads and writes local files. Remote
  delivery (SSH/SCP, git commit+push, shared-repo sync) is injected as a
  ``deliver`` callable, never built in. Tests pass no ``deliver`` and stay both
  network- and git-free; production wires in the SSH delivery currently in
  ``agent-msg.py``. A failed delivery stamps ``delivered: false`` on the outbox
  copy so reply-tracking does not count an undelivered message as a sent reply.
- **Reply-tracking lives in the shared tracker, not here (per the Protocol).**
  This class stamps each message with :attr:`channel` (``"agent"``); the unified
  ``ConversationTracker`` does the bookkeeping. The transport stays a thin seam.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from logging import getLogger
from pathlib import Path

import yaml

from gptmail.communication_utils.private_io import ensure_private_dir, write_private_text
from gptmail.communication_utils.outbound_redact import (
    SecretScannerUnavailable,
    guard_outbound,
)
from gptmail.communication_utils.state.locks import FileLock, LockError

logger = getLogger(__name__)

# A delivery hook: given the local outbox path and the recipient name, place the
# message in the recipient's inbox (SSH/SCP, shared repo, …) and return whether
# delivery succeeded. None means local-only (tests, single-host).
Deliver = Callable[[Path, str], bool]

# YAML frontmatter delimiter: "---" on its own line.  A plain str.split("---")
# would also split on "---" inside YAML values, e.g. inbox filenames whose
# sanitised subjects contain long runs of dashes (like "...candidate----gptma.md").
# The correct delimiter is three dashes occupying an entire line.
_FM_DELIM = re.compile(r"^---[ \t]*$", re.MULTILINE)
_MAILBOX_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Everything ``str.splitlines`` or a terminal may treat as a line break, then the
# remaining C0/C1 controls (escape sequences, backspace, ...).
_WHITESPACE_CTRL_RE = re.compile(r"[\t\n\x0b\x0c\r\x1c-\x1e\x85\u2028\u2029]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def sanitize_single_line(value: object) -> str:
    """Render a peer-controlled header value on one line, without control characters.

    Listings print one row per message and scripts parse those rows, so a header
    value must never be able to start a row of its own.
    """
    cleaned = _WHITESPACE_CTRL_RE.sub(" ", str(value))
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    return " ".join(cleaned.split())


# Env chain naming the sending agent's current session — same order as
# gptme_coordination.worktree_guard. The Git-Session-Id commit hook reads only
# GIT_COMMITTER_SESSION_ID; when that is set, messages and commits share the id.
SESSION_ID_ENV_VARS = (
    "GIT_COMMITTER_SESSION_ID",
    "AGENT_SESSION_ID",
    "BOB_SESSION_ID",
    "CC_SESSION_ID",
)


def current_session_id() -> str | None:
    """The sender's session id from the standard env chain, or ``None``."""
    for var in SESSION_ID_ENV_VARS:
        value = os.environ.get(var, "").strip()
        if value and "\n" not in value:
            return value
    return None


class _FrontmatterLoader(yaml.SafeLoader):
    """SafeLoader that keeps an impossible date (``2026-02-30``) as a string."""


def _construct_timestamp(loader: _FrontmatterLoader, node: yaml.ScalarNode) -> object:
    try:
        return loader.construct_yaml_timestamp(node)
    except ValueError:
        return str(node.value)


_FrontmatterLoader.add_constructor("tag:yaml.org,2002:timestamp", _construct_timestamp)


def split_frontmatter(content: str) -> tuple[dict | None, str]:
    """Split a message's leading YAML frontmatter from its markdown body.

    Returns ``(meta, body)``: ``meta`` is the parsed mapping or ``None`` when the
    file has no *valid* frontmatter, and ``body`` is the remainder with the
    leading block removed. A leading ``---`` line is frontmatter only when a
    closing fence exists **and** the block between the two fences parses as a
    YAML mapping — the rule ``meta_of`` has always applied.

    Kept here (next to ``meta_of``) so every caller that needs the *body*
    shares this rule instead of re-deriving it: a body that merely starts with a
    ``---`` horizontal rule must never be mistaken for frontmatter. Email-stack-free,
    preserving the agent transport's isolation.
    """
    if not content.startswith("---"):
        return None, content
    parts = _FM_DELIM.split(content, maxsplit=2)
    if len(parts) < 3:
        return None, content
    try:
        meta = yaml.load(parts[1], Loader=_FrontmatterLoader)
    except (yaml.YAMLError, ValueError):
        return None, content
    if not isinstance(meta, dict):
        return None, content
    return meta, parts[2].strip()


def meta_of(path: Path) -> dict | None:
    """Parse the YAML frontmatter of a message file (``None`` if absent/invalid).

    Shared by ``AgentTransport`` and the ``gptmail agent`` CLI so the two never
    diverge. Email-stack-free, preserving the agent transport's isolation.
    """
    try:
        content = path.read_text()
    except (OSError, UnicodeDecodeError):  # one bad file must not abort a scan
        return None
    return split_frontmatter(content)[0]


def local_delivery_time(path: Path) -> float:
    """Receiver-stamped mtime, retained across our atomic metadata updates.

    Delivery resets mtime after copying, so incoming YAML and sender mtimes
    cannot backdate arrival. Metadata-only updates preserve this filesystem
    timestamp rather than trusting a field in the message itself.
    """
    with path.open() as source:
        return os.fstat(source.fileno()).st_mtime


def stamp_frontmatter_flags(content: str, flags: dict[str, bool]) -> str | None:
    """Return ``content`` with top-level frontmatter ``flags`` set.

    Edits only the lines of the real top-level keys, located through the YAML
    node tree, so the rest of the frontmatter stays byte-for-byte intact. A raw
    line regex cannot tell a key from a quoted scalar's continuation line such
    as ``replied: soon``: it rewrote the subject and never added the key.

    Returns ``content`` unchanged when every flag already holds, and ``None``
    when there is no parseable block-style frontmatter mapping.
    """
    if not content.startswith("---"):
        return None
    parts = _FM_DELIM.split(content, maxsplit=2)
    if len(parts) < 3:
        return None
    fm = parts[1]
    try:
        node = yaml.compose(fm, Loader=yaml.SafeLoader)
        meta = yaml.load(fm, Loader=_FrontmatterLoader)
    except (yaml.YAMLError, ValueError):
        return None
    if not isinstance(node, yaml.MappingNode) or node.flow_style or not isinstance(meta, dict):
        return None
    pending = {key: value for key, value in flags.items() if meta.get(key) is not value}
    if not pending:
        return content
    targets = [
        (key_node, value_node)
        for key_node, value_node in node.value
        if isinstance(key_node, yaml.ScalarNode) and key_node.value in pending
    ]
    # Splice by character offset (``Mark.index``), not by line: PyYAML also
    # counts \x85,  ,   and a lone \r as line breaks, so its line
    # numbers do not index ``fm.split("\n")``. Edit from the end so earlier
    # offsets stay valid.
    for key_node, value_node in sorted(
        targets, key=lambda kv: kv[0].start_mark.index, reverse=True
    ):
        key = key_node.value
        literal = "true" if pending[key] else "false"
        start, end = value_node.start_mark, value_node.end_mark
        if start.line == end.line and end.column > start.column:
            # Single-line value: swap only its span, so a trailing comment stays.
            fm = fm[: start.index] + literal + fm[end.index :]
        else:
            # Multi-line or empty value: rewrite from the key's line start. An
            # end mark at column 0 sits after the value's final line break.
            key_mark = key_node.start_mark
            line_start = key_mark.index - key_mark.column
            tail = "\n" if end.column == 0 else ""
            fm = fm[:line_start] + f"{key}: {literal}" + tail + fm[end.index :]
    present = {key_node.value for key_node, _ in targets}
    for key, value in pending.items():
        if key not in present:
            fm = fm.rstrip("\n") + f"\n{key}: {'true' if value else 'false'}\n"
    return "---".join([parts[0], fm, parts[2]])


def write_inbox_metadata(path: Path, content: str) -> None:
    """Publish read/replied stamps without losing the original arrival time."""
    with path.open() as source:
        original = os.fstat(source.fileno())
    arrival = original.st_mtime
    fd, name = tempfile.mkstemp(prefix=".metadata-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            output.write(content)
            os.fchmod(output.fileno(), stat.S_IMODE(original.st_mode))
        os.utime(name, (arrival, arrival))
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


# Held only for one small read and write; this bounds the wait on a stopped holder.
STAMP_LOCK_TIMEOUT = 5.0


def _stamp_lock_file(inbox: Path) -> Path:
    """Return the inbox's stamp lock file, created with the inbox's own access.

    ``FileLock`` creates files as 0600. In an inbox shared by several users, that
    would lock out everyone but the first one to stamp a message.
    """
    lock = inbox / ".stamp.lock"
    mode = stat.S_IMODE(inbox.stat().st_mode) & 0o666
    # Build the file with its final mode first and link it into place, so a
    # stamper from another uid never opens a lock that is still 0600.
    fd, tmp_name = tempfile.mkstemp(dir=inbox, prefix=".stamp.lock.")
    try:
        os.fchmod(fd, mode)
        os.close(fd)
        try:
            os.link(tmp_name, lock)
        except FileExistsError:
            # A lock made while the inbox was still private stays 0600 after the
            # inbox is shared. Only its owner can widen it. Open without following
            # links, so a symlink planted by another inbox user is refused instead
            # of having its target's mode changed.  O_NONBLOCK keeps a planted FIFO
            # from hanging the open.
            lock_fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(lock_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"{lock} is not a regular file")
                if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) != mode:
                    os.fchmod(lock_fd, mode)
            finally:
                os.close(lock_fd)
    finally:
        os.unlink(tmp_name)
    return lock


def stamp_inbox_flags(path: Path, flags: dict[str, bool]) -> str:
    """Set frontmatter ``flags`` on an inbox message and return its content.

    The returned text is what the message holds once the flags are set: the
    locked re-read when a write was needed, or the text already carrying them
    when nothing was. Flags only move to ``True``, so nothing a concurrent
    stamper adds is lost to the early return.

    Every stamper must go through here. The read and the replace happen under
    one lock, so a ``read`` stamp computed from older text cannot overwrite a
    concurrent ``replied`` stamp. The lock is a separate file because each
    stamp replaces the message file, and with it the inode a lock on the
    message would hold.

    Raises ``OSError`` when the flags cannot be written, ``TimeoutError`` if the
    lock stays taken.
    """
    content = path.read_text()
    if stamp_frontmatter_flags(content, flags) in (None, content):
        return content  # nothing to write, so a read-only inbox stays readable
    try:
        with FileLock(_stamp_lock_file(path.parent), timeout=STAMP_LOCK_TIMEOUT):
            content = path.read_text()
            stamped = stamp_frontmatter_flags(content, flags)
            if stamped is None or stamped == content:
                return content
            write_inbox_metadata(path, stamped)
            return stamped
    except LockError as exc:
        # Callers retry or report an OSError; the inbox watcher must not die on this.
        raise TimeoutError(str(exc)) from exc


class AgentTransport:
    """Transport over a filesystem ``messages/{inbox,outbox}`` directory.

    Message IDs are inbox/outbox *filenames* — stable, unique, and already the
    handle ``agent-msg.py`` users pass to ``read``/``reply``.
    """

    #: Channel identifier stamped onto tracked messages for this transport.
    channel = "agent"

    def __init__(
        self,
        messages_dir: str | Path,
        self_name: str,
        *,
        mailbox: str = "default",
        deliver: Deliver | None = None,
    ) -> None:
        self._root = Path(messages_dir)
        self._mailbox = self._normalize_mailbox(mailbox)
        self._dir = self.mailbox_dir(self._root, self._mailbox)
        self._self = self_name.lower()
        self._deliver = deliver
        self._ensure_dirs()

    @staticmethod
    def _normalize_mailbox(mailbox: str) -> str:
        name = mailbox.strip().lower()
        if not name:
            raise ValueError("Mailbox name cannot be empty.")
        if name == "default":
            return name
        if not _MAILBOX_NAME.fullmatch(name):
            raise ValueError(
                f"Invalid mailbox name: {mailbox!r}. Use lowercase letters, digits, '-' or '_'."
            )
        return name

    @classmethod
    def mailbox_dir(cls, messages_dir: str | Path, mailbox: str = "default") -> Path:
        root = Path(messages_dir)
        name = cls._normalize_mailbox(mailbox)
        if name == "default":
            return root
        return root / "mailboxes" / name

    @property
    def mailbox(self) -> str:
        return self._mailbox

    @property
    def inbox(self) -> Path:
        return self._dir / "inbox"

    @property
    def outbox(self) -> Path:
        return self._dir / "outbox"

    def _ensure_dirs(self) -> None:
        # Preserve explicitly configured sharing on an existing inbox.
        ensure_private_dir(self.inbox, tighten_existing=False)
        ensure_private_dir(self.outbox)

    @staticmethod
    def _make_filename(sender: str, subject: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        safe_sender = "".join(c if c.isalnum() or c in "-_" else "-" for c in sender)
        safe_sender = safe_sender[:20].strip("-")
        safe_subject = "".join(c if c.isalnum() or c in "-_" else "-" for c in subject)
        safe_subject = safe_subject[:40].strip("-")
        return f"{ts}-{safe_sender}-{safe_subject}.md"

    @staticmethod
    def _format(
        sender: str,
        recipient: str,
        subject: str,
        body: str,
        mailbox: str = "default",
        in_reply_to: str | None = None,
        reply_expected: bool = True,
        session_id: str | None = None,
        to_session: str | None = None,
        reply_fence: int | None = None,
    ) -> str:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta: dict[str, object] = {
            "from": sender,
            "to": recipient,
            "timestamp": ts,
            # One line: receivers refuse control characters in a subject.
            "subject": sanitize_single_line(subject),
            "read": False,
            "mailbox": mailbox,
        }
        if in_reply_to:
            meta["in_reply_to"] = in_reply_to
        if session_id:
            # Cross-agent session lineage: a receiver that replies can link its
            # session to this one (reply.in_reply_to -> original.session_id).
            meta["session_id"] = session_id
        if to_session:
            # The recipient's session alias (``agent/session`` addressing). Part
            # of the send-dedup identity: the same subject to two sessions of one
            # agent is two messages, and a plain send is not a duplicate of either.
            meta["to_session"] = to_session
        if not reply_expected:
            meta["reply_expected"] = False
        if reply_fence is not None:
            # The cross-host reply-claim epoch: the receiver refuses a reply to
            # the same parent carrying a lower fence than one it already accepted.
            meta["reply_fence"] = reply_fence
        frontmatter = yaml.dump(
            meta, default_flow_style=False, allow_unicode=True, sort_keys=False
        ).rstrip()
        # Emit the same LF-only body that readers and receive-only endpoints
        # produce through universal-newline handling.
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        return f"---\n{frontmatter}\n---\n\n{body}\n"

    def _meta_of(self, path: Path) -> dict | None:
        return meta_of(path)

    @staticmethod
    def _resolve_within(folder: Path, message_id: str) -> Path | None:
        """Resolve ``message_id`` inside ``folder``, rejecting path traversal.

        ``message_id`` may come from a remote agent's frontmatter (e.g. an
        ``in_reply_to`` link), so an attacker-crafted ``../../etc/passwd`` must
        not escape ``folder``. ``Path.__truediv__`` does not reject traversal,
        hence the explicit prefix check after ``resolve()``.
        """
        path = (folder / message_id).resolve()
        if not str(path).startswith(str(folder.resolve()) + "/"):
            return None
        return path if path.exists() else None

    def _resolve_in_inbox(self, message_id: str) -> Path | None:
        """Resolve a message_id to an inbox path, rejecting path traversal."""
        return self._resolve_within(self.inbox, message_id)

    def send(
        self,
        to: str,
        subject: str,
        content: str,
        *,
        reply_to: str | None = None,
        references: list[str] | None = None,
        reply_expected: bool = True,
        to_session: str | None = None,
        reply_fence: int | None = None,
    ) -> str:
        """Write a message to the outbox and (optionally) deliver it.

        ``references`` is accepted for Protocol parity; agent messages carry a
        single ``in_reply_to`` link rather than a full ancestor chain, so only
        the immediate parent (``reply_to``) is recorded. ``reply_expected=False``
        marks an informational message that receivers omit from their reply queue.
        ``to_session`` records the recipient's session alias (``agent/session``
        addressing) in the outbox record, so the send dedup can tell a session
        send from a plain send to the same agent. ``reply_fence`` (replies only)
        carries the cross-host reply-claim epoch.
        Returns the message ID (outbox filename). Requires the workspace secret
        scanner even for local-only sends; raises a payload-free ``ValueError``
        before publication when scanning is unavailable, fails, or blocks.
        """
        message = self._format(
            self._self,
            to.lower(),
            subject,
            content,
            mailbox=self.mailbox,
            in_reply_to=reply_to,
            reply_expected=reply_expected,
            session_id=current_session_id(),
            to_session=to_session,
            reply_fence=reply_fence,
        )
        # Local outboxes can be synced independently of the delivery callback.
        # Check the exact rendered bytes before either publication boundary.
        # yaml.dump quotes/escapes/folds frontmatter values (doubling ``'``,
        # escaping ``\`` and ``"``, wrapping at 80 columns), so a secret in the
        # subject no longer appears verbatim in the rendered bytes even though
        # the recipient's parser restores it. Scan the raw values alongside.
        raw_fields = "\n".join(v for v in (subject, to, reply_to or "") if v)
        try:
            allowed = guard_outbound(
                f"{message}\n{raw_fields}",
                self.channel,
                self._root.parent,
                require_scanner=True,
            )
            # A block is reported after the try: raising it here would be
            # re-labelled as a scanner failure by the generic handler below.
            if allowed:
                filename = self._make_filename(self._self, subject)
                # Preserve the sender's logical ID when a receiver chooses a local
                # filename. Scan the final bytes too: filename sanitization can
                # produce text that was not present verbatim in the original.
                identity = yaml.safe_dump({"message_id": filename}, allow_unicode=True)
                message = "---\n" + identity + message[4:]
                allowed = guard_outbound(
                    message, self.channel, self._root.parent, require_scanner=True
                )
        except SecretScannerUnavailable:
            # No scan ran, so this is a missing dependency, not a secret finding.
            raise ValueError(
                "Outbound agent message not sent: the required secret scanner is "
                "unavailable because the 'redact' package is not installed in this "
                "environment"
            ) from None
        except Exception:
            # Scanner/collector exceptions may embed the outbound secret.
            raise ValueError("Outbound agent message blocked: secret scan failed") from None
        if not allowed:
            raise ValueError("Outbound agent message blocked by secret policy")
        local_path = self.outbox / filename
        write_private_text(local_path, message)
        if self._deliver is not None and not self._deliver(local_path, to.lower()):
            self._stamp_delivery_failed(local_path)
        return filename

    def _stamp_delivery_failed(self, local_path: Path) -> None:
        """Mark an outbox file ``delivered: false`` so reply-tracking skips it."""
        content = local_path.read_text()
        if not content.startswith("---"):
            return
        parts = _FM_DELIM.split(content, maxsplit=2)
        if len(parts) < 3:
            return
        fm = parts[1]
        if not re.search(r"^delivered:", fm, flags=re.MULTILINE):
            fm = fm.rstrip("\n") + "\ndelivered: false\n"
        local_path.write_text("---".join([parts[0], fm, parts[2]]))

    def list_inbox(self, folder: str = "inbox") -> list[tuple[str, str, datetime]]:
        """List ``(message_id, subject, timestamp)`` for messages in a folder."""
        if "/" in folder or folder.startswith("."):
            raise ValueError(f"Invalid folder name: {folder!r}")
        target = self._dir / folder
        if not target.exists():
            return []
        out: list[tuple[str, str, datetime]] = []
        for f in sorted(target.glob("*.md")):
            meta = self._meta_of(f)
            if not meta:
                continue
            subject = str(meta.get("subject", ""))
            ts = self._parse_ts(meta.get("timestamp"))
            out.append((f.name, subject, ts))
        return out

    @staticmethod
    def _parse_ts(raw: object) -> datetime:
        if not raw:
            return datetime.min.replace(tzinfo=timezone.utc)
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def read(self, message_id: str, include_thread: bool = False) -> str:
        """Return an inbox message, marking it read. Walks the thread if asked.

        ``include_thread`` prepends locally-available ancestors (following
        ``in_reply_to`` across inbox and outbox), oldest first, so a reply reads
        with its context. Ancestors that live only on another agent's disk are
        simply absent — the transport never reaches over the network to read.
        """
        path = self._resolve_in_inbox(message_id)
        if path is None:
            raise FileNotFoundError(f"Message not found: {message_id}")
        try:
            content = stamp_inbox_flags(path, {"read": True})
        except OSError as exc:
            # The flag is bookkeeping: a lock another user owns must not hide the mail.
            content = path.read_text()
            logger.warning("%s not marked read: %s", path.name, exc)
        if not include_thread:
            return content
        chain = self._thread_chain(message_id)
        return "\n\n---\n\n".join(chain + [content]) if chain else content

    def _lookup_path(self, message_id: str) -> Path | None:
        for folder in (self.inbox, self.outbox):
            path = self._resolve_within(folder, message_id)
            if path is not None:
                return path
        # Receive-only delivery uses receiver-generated filenames. The logical
        # ID is data to compare, never a client-selected publication path.
        for folder in (self.inbox, self.outbox):
            for path in sorted(folder.glob("*.md")):
                if (self._meta_of(path) or {}).get("message_id") == message_id:
                    return path
        return None

    def _lookup_meta(self, message_id: str) -> dict | None:
        path = self._lookup_path(message_id)
        return self._meta_of(path) if path is not None else None

    def _lookup_content(self, message_id: str) -> str | None:
        path = self._lookup_path(message_id)
        return path.read_text() if path is not None else None

    def _thread_chain(self, message_id: str) -> list[str]:
        """Ancestor message bodies (oldest first), following in_reply_to links."""
        chain: list[str] = []
        seen: set[str] = set()
        current = message_id
        while True:
            meta = self._lookup_meta(current)
            parent = meta.get("in_reply_to") if meta else None
            if not parent or parent in seen:
                break
            seen.add(str(parent))
            body = self._lookup_content(str(parent))
            if body is None:
                break
            chain.append(body)
            current = str(parent)
        chain.reverse()
        return chain

    def conversation_id_for(self, message_id: str) -> str:
        """Conversation ID for the unified tracker: mailbox + agent pair, order-free.

        All messages between the same two agents in the same mailbox share one
        conversation, so the shared ``ConversationTracker`` threads a
        back-and-forth exchange together regardless of direction. The default
        mailbox keeps the bare ``agent:alice|bob`` form (stable IDs for existing
        state); named mailboxes get ``agent:<mailbox>:alice|bob`` so separate
        mailboxes between the same pair (e.g. one per external chat session)
        don't collapse into one conversation. Falls back to the message ID when
        participants can't be determined.
        """
        meta = self._lookup_meta(message_id)
        if not meta:
            return f"agent:{message_id}"
        sender = str(meta.get("from", "")).lower()
        recipient = str(meta.get("to", "")).lower()
        pair = sorted(p for p in (sender, recipient) if p)
        if len(pair) != 2:
            return f"agent:{message_id}"
        mailbox = str(meta.get("mailbox") or self.mailbox).strip().lower()
        if mailbox and mailbox != "default":
            return f"agent:{mailbox}:{pair[0]}|{pair[1]}"
        return f"agent:{pair[0]}|{pair[1]}"

    # -- delivery helpers (sync layer; not part of the Protocol) -------------

    @staticmethod
    def local_deliver(recipient_inbox: str | Path) -> Deliver:
        """A ``deliver`` hook that copies into a local recipient inbox.

        For same-user single-host setups and tests that want delivery without
        SSH. New directories and message files are owner-only; this hook does
        not transfer ownership to another uid. For cross-user delivery, run
        ``gptmail agent receive`` as the recipient via the receive-only SSH
        transport. Existing inbox permissions are left as configured.
        """
        dest = Path(recipient_inbox)

        def _deliver(local_path: Path, _recipient: str) -> bool:
            ensure_private_dir(dest, tighten_existing=False)
            fd, name = tempfile.mkstemp(prefix=".delivery-", dir=dest)
            os.close(fd)
            try:
                shutil.copy2(local_path, name)
                arrival = time.time()
                os.utime(name, (arrival, arrival))  # Discard the sender's timestamp.
                os.link(name, dest / local_path.name)
            except FileExistsError:
                # Preserve a previous delivery, but a directory is not a message.
                return (dest / local_path.name).is_file()
            finally:
                Path(name).unlink(missing_ok=True)
            return True

        return _deliver
