#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "click>=8.0.0",
#   "pyyaml>=6.0",
# ]
# ///
"""CLI subgroup ``gptmail agent`` — inter-agent SSH messaging over AgentTransport.

This is the unified-comms home for the inter-agent messaging that
``scripts/agent-msg.py`` implements today (fold task
``fold-agent-msg-into-gptmail-single-comms-tool``). It is **email-free by
construction**: it imports only :class:`~gptmail.transport.agent.AgentTransport`
and the shared :class:`~gptmail.communication_utils.state.tracking.ConversationTracker`,
never ``gptmail.lib``/``imaplib``/``smtplib``. So ``gptmail agent …`` runs in
isolated LXC sessions with no email infra (Bob's hard constraint). A guard test
(``test_agent_cli_no_email_imports.py``) locks that in.

Wiring:

- Transport file I/O (send/list/read/reply) goes through ``AgentTransport``.
- SSH delivery is the injected ``deliver`` hook (sync layer lives here, not
  in the transport — Q2 sync-agnostic).
- Each sent/replied message is also stamped into the shared ``ConversationTracker``
  with ``channel="agent"`` so the unified store can answer cross-channel
  "what do I owe a reply to" queries.
- ``pending`` is an authoritative filesystem scan of inbox/outbox (the proven
  ``agent-msg.py`` ``needs_reply_messages`` logic), so it works cross-agent
  without depending on tracker state being populated on every host.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import click
import yaml

from gptmail.agent_answers import attach_answer_command
from gptmail.agent_hosts import (
    address_host,
    base_name,
    broadcast_recipients,
    entry_key,
    for_this_host,
    is_own_message,
    named_entries,
    peer_entries,
    require_known_host,
    require_own_host,
    route,
)
from gptmail.agent_sessions import (
    attach_session_commands,
    pulled_session_mailbox,
    reply_mailbox,
    session_mailbox_name,
    split_session_address,
)
from gptmail.pull_validation import safe_pull_filename
from gptmail.communication_utils.state.locks import FileLock
from gptmail.communication_utils.state.tracking import (
    ConversationTracker,
    MessageState,
)
from gptmail.transport.agent import (
    _FM_DELIM,
    AgentTransport,
    Deliver,
    current_host,
    local_delivery_time,
    meta_of,
    sanitize_single_line,
    split_frontmatter,
    stamp_inbox_flags,
)
from gptmail.transport.receive import (
    MAX_MESSAGE_BYTES,
    MAX_REPLY_FENCE,
    ReceiveError,
    check_original_command,
    mailbox_inbox,
    publish_message,
)


# Inbox messages older than this (days) are assumed handled and no longer
# flagged as awaiting a reply — a timely-reply SLA, not an unbounded backlog.
# Override with AGENT_MSG_REPLY_WINDOW_DAYS (0 = no age limit). Mirrors
# scripts/agent-msg.py so behaviour is identical during the migration.
def _reply_window_days() -> int:
    try:
        return int(os.environ.get("AGENT_MSG_REPLY_WINDOW_DAYS", "7"))
    except ValueError:
        return 7


_NO_REPLY_PATTERNS_FILE = "no-reply-subject-patterns"


def _no_reply_subject_patterns() -> list[re.Pattern[str]]:
    """Receiver-side subject patterns excluded from reply SLA.

    Sources, merged: ``AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS`` (newline-separated)
    and ``<messages>/no-reply-subject-patterns`` (one regex per line, ``#``
    comments). The file lives in the workspace, so every caller of ``pending``
    sees the same policy; the environment variable only reaches the process
    tree of the unit that sets it.
    """
    sources: list[tuple[str, str]] = [
        (
            "AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS",
            os.environ.get("AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS", ""),
        )
    ]
    try:
        policy_path = _messages_dir() / _NO_REPLY_PATTERNS_FILE
    except RuntimeError:
        pass  # no repo root: env var only
    else:
        try:
            sources.append((_NO_REPLY_PATTERNS_FILE, policy_path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass  # optional policy file
        except (OSError, UnicodeDecodeError) as exc:
            raise click.ClickException(f"Cannot read {policy_path}: {exc}") from exc
    patterns: list[re.Pattern[str]] = []
    for origin, raw in sources:
        for item in raw.splitlines():
            item = item.strip()
            # "#" alone or "# ..." is a comment; "#\d+" is still a regex.
            is_comment = origin == _NO_REPLY_PATTERNS_FILE and (
                item == "#" or item.startswith("# ")
            )
            if not item or is_comment:
                continue
            try:
                patterns.append(re.compile(item, re.IGNORECASE))
            except re.error as exc:
                raise click.ClickException(f"Invalid {origin} regex {item!r}: {exc}") from exc
    return patterns


def _reply_expected(meta: dict, patterns: list[re.Pattern[str]]) -> bool:
    """Whether a message belongs in the receiver's reply-obligation queue."""
    if meta.get("reply_expected") is False:
        return False
    subject = str(meta.get("subject", ""))
    return not any(pattern.search(subject) for pattern in patterns)


@functools.lru_cache(maxsize=1)
def _repo_root() -> Path:
    """Workspace root via ``git rev-parse --show-toplevel`` (symlink-correct).

    Cached: a CLI invocation calls this several times (``_messages_dir`` is hit
    by both the command body and ``_transport``) but cwd is fixed for the
    process, so one ``git rev-parse`` per run suffices.
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        if isinstance(e, FileNotFoundError):
            raise RuntimeError("git not found in PATH; gptmail agent requires git.")
        raise RuntimeError("Not in a git repository; run gptmail agent from a workspace.")
    return Path(out.stdout.strip())


def _messages_dir() -> Path:
    """Messages directory for the current agent (``<repo>/messages``)."""
    return _repo_root() / "messages"


def _normalize_mailbox(mailbox: str) -> str:
    try:
        return AgentTransport._normalize_mailbox(mailbox)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="--mailbox")


def _mailbox_root(mailbox: str = "default") -> Path:
    return AgentTransport.mailbox_dir(_messages_dir(), _normalize_mailbox(mailbox))


def _known_mailboxes() -> list[str]:
    mailboxes = ["default"]
    root = _messages_dir() / "mailboxes"
    if not root.exists():
        return mailboxes
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            name = _normalize_mailbox(child.name)
        except click.BadParameter:
            continue
        if name != "default":
            mailboxes.append(name)
    return mailboxes


def _selected_mailboxes(mailbox: str, all_mailboxes: bool) -> list[str]:
    if all_mailboxes:
        if mailbox not in (None, "default"):
            raise click.BadParameter(
                "--mailbox and --all-mailboxes are mutually exclusive",
                param_hint="--mailbox",
            )
        return _known_mailboxes()
    return [_normalize_mailbox(mailbox)]


def _format_mailbox_prefix(mailbox: str, *, show: bool) -> str:
    return f"[{sanitize_single_line(mailbox)}] " if show else ""


def _within(base: Path, *parts: str) -> Path | None:
    """Resolve ``base/parts`` and return it only if it stays inside ``base``.

    Resolve-based containment: defeats both ``..`` traversal and symlinks whose
    names look benign but point outside ``base``. Returns ``None`` when the
    resolved path escapes ``base`` (callers decide whether that's a silent skip
    or a hard error).
    """
    base_resolved = base.resolve()
    candidate = base.joinpath(*parts).resolve()
    if str(candidate).startswith(str(base_resolved) + os.sep):
        return candidate
    return None


def _self_name() -> str:
    """Current agent name from the environment."""
    return os.environ.get("AGENT_NAME", os.environ.get("USER", "unknown")).lower()


def _read_body(content: str | None) -> str:
    """Message body from CONTENT, or stdin when CONTENT is omitted or ``-``.

    Refuses an empty body: a message with no text is always a caller bug (a
    wrapper that lost its stdin, or ``-`` meant as stdin), and sending it reads
    to the recipient as delivered.
    """
    body = sys.stdin.read() if content is None or content == "-" else content
    if not body.strip():
        raise click.UsageError("message body is empty; pass CONTENT, or '-' to read stdin.")
    return body


def _load_agents(*, warn_missing: bool = True) -> dict[str, dict[str, str]]:
    """Load the agent registry from ``messages/agents.yaml`` ({} if absent or empty).

    Exits 1 when the file is there but unusable: ``{}`` would let ``pull`` report
    "no new mail" and ``broadcast`` report success. An entry that is not a mapping
    keeps its name with empty settings, so sending to it is a failed delivery.
    """
    config_path = _messages_dir() / "agents.yaml"
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if warn_missing:
            click.echo(
                f"Warning: no agent registry at {config_path}\n"
                "Create messages/agents.yaml with agent SSH targets.",
                err=True,
            )
        return {}
    except (OSError, yaml.YAMLError, ValueError) as exc:
        raise click.ClickException(f"invalid agent registry at {config_path}: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise click.ClickException(
            f"invalid agent registry at {config_path}: expected a YAML mapping."
        )
    # Normalise keys to lowercase so lookups (which use ``to.lower()``) match
    # registries that use mixed-case agent names like ``Bob``.
    agents: dict[str, dict[str, str]] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            click.echo(f"Warning: ignoring invalid agent key {k!r} in {config_path}.", err=True)
            continue
        if v is not None and not isinstance(v, dict):
            click.echo(f"Warning: agent {k!r} in {config_path} is not a mapping.", err=True)
            v = None
        agents[k.strip().lower()] = v or {}
    return agents


def _resolve_alias(agents: dict[str, dict[str, str]], name: str) -> str:
    """Follow one ``alias_of`` hop so mail to a legacy name reaches its target.

    A registry entry like ``old: {alias_of: new}`` keeps ``old`` known (so a
    reply to a ``from: old`` message still resolves) while every send and reply
    lands on ``new``, the name the recipient actually pulls.
    """
    target = str((agents.get(name) or {}).get("alias_of") or "").lower()
    if not target or target == name:
        return name
    if target not in agents and not any(base_name(key) == target for key in agents):
        click.echo(f"Error: '{name}' is an alias of unknown agent '{target}'.", err=True)
        sys.exit(1)
    click.echo(f"Note: '{name}' is an alias; sending to '{target}'.", err=True)
    return target


def _tracker() -> ConversationTracker:
    """Shared conversation tracker (state under ``messages/.tracking``)."""
    return ConversationTracker(_messages_dir() / ".tracking")


def _ssh_control_path(ssh_target: str) -> str:
    """Build a bounded SSH ControlPath for the given SSH target.

    Uses SHA-256 truncated to 32 hex chars for deterministic, collision-resistant
    keying that stays under the 107-char Unix domain socket path limit.

    Places the socket in ``XDG_RUNTIME_DIR`` (user-private, mode 0700) when
    available, falling back to ``~/.ssh/`` — avoids predictable paths in the
    world-writable ``/tmp`` directory.
    """
    ctl_key = hashlib.sha256(ssh_target.encode()).hexdigest()[:32]
    ctl_dir = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~/.ssh")
    return os.path.join(ctl_dir, f"ssh-ctl-{os.getuid()}-{ctl_key}")


#: Default remote command for ``delivery: receive-only`` peers. It must match the
#: forced command an operator pins in the recipient's ``authorized_keys``; the
#: receiver only compares it against ``SSH_ORIGINAL_COMMAND``, never runs it here.
RECEIVE_ONLY_COMMAND = "gptmail agent receive"


def _receive_only_deliver(agent: dict[str, str], ssh_opts: list[str], ssh_target: str) -> Deliver:
    """Deliver by piping one message into the peer's receive-only endpoint.

    This is a single ``ssh`` call and needs no remote path, ``mkdir``, ``cat``
    or cleanup command — the shape a forced command with ``restrict`` permits.
    """

    command = agent.get("receive_command") or RECEIVE_ONLY_COMMAND

    def _deliver(local_path: Path, recipient: str) -> bool:
        try:
            with local_path.open("rb") as stdin:
                result = subprocess.run(
                    ["ssh", *ssh_opts, ssh_target, command],
                    stdin=stdin,
                    check=False,
                    capture_output=True,
                    timeout=20,
                )
        except (OSError, subprocess.TimeoutExpired) as e:
            click.echo(f"Error delivering to {recipient}: {e}", err=True)
            return False
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            click.echo(
                f"Error delivering to {recipient}: receive-only endpoint refused "
                f"(exit {result.returncode}){f': {detail}' if detail else ''}",
                err=True,
            )
            return False
        return True

    return _deliver


def _ssh_deliver(agents: dict[str, dict[str, str]], *, mailbox: str = "default") -> Deliver:
    """Build a ``deliver`` hook that pushes a message into a recipient's inbox.

    Legacy peers get an ssh copy plus a remote link; ``delivery: receive-only`` peers get
    one ``ssh`` invocation of :data:`RECEIVE_ONLY_COMMAND` with the message on
    stdin. Returns False (so the transport stamps ``delivered: false``) on an
    unknown recipient or any SSH failure — the contract agent-msg.py relies on.
    """

    def _deliver(local_path: Path, recipient: str) -> bool:
        agent = agents.get(recipient)
        if agent is None:
            click.echo(
                f"Error: unknown agent '{recipient}'. Known: {', '.join(agents)}",
                err=True,
            )
            return False
        # Pull-only recipients (e.g. humans who poll the outbox) have no SSH
        # target — write the message to the outbox and report success so the
        # message is NOT stamped ``delivered: false`` (which would make every
        # poll re-compose a fresh, duplicate reply).
        if agent.get("delivery") == "pull-only":
            return True
        if not agent.get("ssh"):
            click.echo(
                f"Error: agent '{recipient}' config missing required key(s): ssh",
                err=True,
            )
            return False
        ssh_target = agent["ssh"]
        # ControlMaster reuses one TCP connection (and one PAM/logind session) for
        # every call in a delivery instead of opening several connections. Each
        # recipient gets its own ControlPath keyed by user+host to avoid cross-host
        # master conflicts. ControlPersist=60 keeps the master alive for 60 s so
        # burst deliveries to the same host share it; it auto-closes after that —
        # no persistent background process.
        ctl_path = _ssh_control_path(ssh_target)
        ssh_opts = [
            "-o",
            "ConnectTimeout=5",
            "-o",
            "BatchMode=yes",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={ctl_path}",
            "-o",
            "ControlPersist=60",
        ]
        # Receive-only peers expose exactly one command, so delivery is a single
        # ssh invocation with the message on stdin. No remote path is needed:
        # the receiver chooses its own inbox, and its key owns the write.
        if agent.get("delivery") == "receive-only":
            if mailbox != "default":
                click.echo(
                    "Error: receive-only delivery supports the default mailbox only; "
                    "named mailbox routing requires a separately pinned endpoint.",
                    err=True,
                )
                return False
            return _receive_only_deliver(agent, ssh_opts, ssh_target)(local_path, recipient)
        if not agent.get("workspace"):
            click.echo(
                f"Error: agent '{recipient}' config missing required key(s): workspace",
                err=True,
            )
            return False
        remote_root = f"{agent['workspace']}/messages"
        if mailbox == "default":
            remote_inbox = f"{remote_root}/inbox/"
        else:
            remote_inbox = f"{remote_root}/mailboxes/{mailbox}/inbox/"
        # Stage under a non-message suffix in the same directory. Readers must
        # never see parseable frontmatter before the copy has finished the body.
        remote_temp = f"{remote_inbox}.{uuid.uuid4().hex}.part"
        remote_final = f"{remote_inbox}{local_path.name}"
        try:
            subprocess.run(
                ["ssh", *ssh_opts, ssh_target, f"mkdir -p {shlex.quote(remote_inbox)}"],
                stdin=subprocess.DEVNULL,
                check=True,
                capture_output=True,
                timeout=10,
            )
            # Not scp: since OpenSSH 9 it speaks SFTP, where no remote shell
            # removes the quotes, and before that an unquoted path is unsafe.
            with local_path.open("rb") as message:
                subprocess.run(
                    ["ssh", *ssh_opts, ssh_target, f"umask 077; cat > {shlex.quote(remote_temp)}"],
                    check=True,
                    stdin=message,
                    capture_output=True,
                    timeout=15,
                )
            subprocess.run(
                [
                    "ssh",
                    *ssh_opts,
                    ssh_target,
                    # Python's link never interprets a directory as a target
                    # folder, and works on macOS as well as GNU/Linux. A pull
                    # may win publication; retain its copy and tracking stamps.
                    "python3 -c "
                    + shlex.quote(
                        "import os, sys, time\n"
                        "source, dest = sys.argv[1:]\n"
                        "arrival = time.time()\n"
                        "os.utime(source, (arrival, arrival))\n"
                        "try:\n"
                        "    os.link(source, dest)\n"
                        "except FileExistsError:\n"
                        "    if not os.path.isfile(dest):\n"
                        "        raise\n"
                    )
                    + f" {shlex.quote(remote_temp)} {shlex.quote(remote_final)}",
                ],
                stdin=subprocess.DEVNULL,
                check=True,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            click.echo(f"Error delivering to {recipient}: {e}", err=True)
            return False
        finally:
            try:
                subprocess.run(
                    [
                        "ssh",
                        *ssh_opts,
                        ssh_target,
                        f"rm -f -- {shlex.quote(remote_temp)}",
                    ],
                    stdin=subprocess.DEVNULL,
                    check=True,
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                pass  # A disconnected peer may retain a harmless non-message staging file.
        return True

    return _deliver


def _transport(*, deliver: Deliver | None = None, mailbox: str = "default") -> AgentTransport:
    return AgentTransport(
        _messages_dir(),
        _self_name(),
        mailbox=_normalize_mailbox(mailbox),
        deliver=deliver,
    )


# Same recipient + subject within this window counts as a duplicate send.
OUTBOX_DEDUP_TTL = 60 * 60
# Covers check -> SSH delivery -> stamp under the lock.
SEND_LOCK_TIMEOUT = 120.0


def _send_lock(transport: AgentTransport, key: str) -> FileLock:
    """Per-key lock held across the duplicate check and the send.

    The check alone runs before delivery lands, so concurrent sessions could
    each pass it; holding the lock until the outbox file / replied stamp is
    written makes the second session see the first one's send.
    """
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return FileLock(transport.outbox / ".send-locks" / f"{digest}.lock", timeout=SEND_LOCK_TIMEOUT)


def _recent_outbox_duplicate(
    transport: AgentTransport,
    to: str,
    subject: str,
    session: str | None = None,
    host: str | None = None,
) -> str | None:
    """Return a delivered outbox message to ``to``/``session`` with ``subject`` within the TTL.

    ``session`` is part of the identity: a session-addressed send targets a
    different mailbox than a plain send, so they must not suppress each other.
    ``host`` likewise: two machines of one agent are two recipients.
    """
    cutoff = time.time() - OUTBOX_DEDUP_TTL
    want_session = (session or "").strip().lower()
    for path in transport.outbox.glob("*.md"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        meta = meta_of(path)
        if not meta or meta.get("delivered") is False:
            continue
        if str(meta.get("to", "")).lower() != to or meta.get("subject") != subject:
            continue
        if str(meta.get("to_host") or "").lower() != (host or ""):
            continue
        if str(meta.get("to_session") or "").strip().lower() == want_session:
            return path.name
    return None


def _delivery_failed(message_id: str, *, mailbox: str = "default") -> bool:
    """True if the just-sent outbox message was stamped ``delivered: false``.

    The transport stamps that field only when the deliver hook reports failure;
    a successful send leaves it absent. Lets the CLI report real failures (and
    exit non-zero) instead of always printing "Sent".
    """
    path = _mailbox_root(mailbox) / "outbox" / message_id
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if not content.startswith("---"):
        return False
    parts = _FM_DELIM.split(content, maxsplit=2)
    return len(parts) >= 3 and any(
        line.strip() == "delivered: false" for line in parts[1].splitlines()
    )


def _send_or_fail(
    transport: AgentTransport, to: str, subject: str, body: str, **kwargs: Any
) -> str:
    """Send, and report a refused message (secret found, no scanner) without a traceback."""
    try:
        return transport.send(to, subject, body, **kwargs)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _track_sent(
    transport: AgentTransport,
    message_id: str,
    reply_to: str | None,
    *,
    local_reply_to: str | None = None,
) -> None:
    """Stamp a sent message into the shared tracker (channel='agent')."""
    tracker = _tracker()
    conv = transport.conversation_id_for(message_id)
    tracker.track_message(conv, message_id, in_reply_to=local_reply_to or reply_to, channel="agent")
    if reply_to:
        # The inbound message we just answered is no longer pending.
        tracker.set_message_state(
            conv,
            local_reply_to or reply_to,
            MessageState.COMPLETED,
            metadata={"reply_id": message_id},
        )


# -- frontmatter scan helpers (authoritative pending check) ------------------
# ``meta_of`` is imported from transport.agent so the CLI and the transport
# share one frontmatter parser and can never silently diverge.


def _age_days(meta: dict, now: datetime) -> float | None:
    ts = meta.get("timestamp")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).total_seconds() / 86400.0


def _addressed_to(meta: dict, self_name: str) -> bool:
    to = meta.get("to")
    if to is None:
        return True
    if isinstance(to, (list, tuple, set)):  # noqa: UP038
        return self_name in {str(t).lower() for t in to}
    return str(to).lower() == self_name


def _matches_recipient(meta: dict, recipient: str) -> bool:
    """True only when ``meta['to']`` explicitly targets ``recipient``.

    Inbox scans treat a missing ``to`` as addressed-to-self for legacy
    frontmatter-free messages. Outbox recipient filtering is stricter: a missing
    recipient is malformed and must not leak into every ``pending --for`` view.
    """
    to = meta.get("to")
    if to is None:
        return False
    recipient = recipient.lower()
    if isinstance(to, (list, tuple, set)):  # noqa: UP038
        return recipient in {str(t).lower() for t in to}
    return str(to).lower() == recipient


def _is_push_reachable(recipient: str, agents: dict[str, dict[str, str]]) -> bool:
    """True if ``recipient`` has a working push transport in the registry.

    Mirrors the ``_ssh_deliver`` contract: receive-only peers need ``ssh``;
    legacy peers need both ``ssh`` and ``workspace``. Pull-based
    recipients (not in the registry, or missing those keys — e.g. Erik, who polls
    the outbox) can never be delivered to, so their replies stay ``delivered:
    false`` permanently rather than as a transient, retryable failure.
    """
    agent = agents.get(recipient.lower())
    if not agent or agent.get("delivery") == "pull-only":
        return False
    if agent.get("delivery") == "receive-only":
        return bool(agent.get("ssh"))
    return all(agent.get(k) for k in ("ssh", "workspace"))


def _pending_messages(
    messages_dir: Path,
    self_name: str,
    window: int,
    agents: dict[str, dict[str, str]] | None = None,
    no_reply_subject_patterns: list[re.Pattern[str]] | None = None,
) -> list[dict]:
    """Inbox messages addressed to us that we haven't replied to (timely SLA).

    Messages with ``reply_expected: false`` or a subject matching
    ``AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS`` are informational and omitted. A reply
    requirement is otherwise satisfied by an inbox ``replied: true`` stamp or by an
    outbox message whose ``in_reply_to`` points at it. Reply-once: a draft reply
    counts even when stamped ``delivered: false`` **if the recipient is
    pull-based** (no push transport), where that stamp is the permanent steady
    state — otherwise every poll re-composes a fresh, non-identical reply (the
    duplicate-reply bug). For push-reachable recipients, ``delivered: false``
    still means a transient failure, so the message stays pending to retry.
    """
    inbox = messages_dir / "inbox"
    outbox = messages_dir / "outbox"
    now = datetime.now(timezone.utc)
    if agents is None:
        agents = _load_agents(warn_missing=False)
    if no_reply_subject_patterns is None:
        no_reply_subject_patterns = _no_reply_subject_patterns()

    if not inbox.exists():
        return []

    # Filter by the inbox alone first: usually nothing is left, and then the
    # outbox (thousands of files, one stat each) needs no reading at all.
    # An outbox file name is itself a message id, so names already settle most
    # replies to our own threads.
    outbox_files = list(outbox.glob("*.md")) if outbox.exists() else []
    my_outbox_ids = {normalize_message_id(f.name) for f in outbox_files}
    candidates: list[tuple[str, dict, list[Any]]] = []
    for f in sorted(inbox.glob("*.md")):
        m = meta_of(f)
        if not m:
            continue
        if m.get("from") is None or (is_own_message(m, self_name) and not m.get("to_session")):
            continue
        if m.get("receipt_for"):
            continue  # a status note about our message, never an ask
        if not _addressed_to(m, self_name):
            continue
        if not _reply_expected(m, no_reply_subject_patterns):
            continue
        if m.get("replied"):
            continue
        if window > 0:
            age = _age_days(m, now)
            if age is not None and age > window:
                continue
        in_reply_to = m.get("in_reply_to")
        thread_ids = in_reply_to if isinstance(in_reply_to, list) else [in_reply_to]
        if any(normalize_message_id(thread_id) in my_outbox_ids for thread_id in thread_ids):
            continue
        candidates.append((f.name, m, thread_ids))
    if not candidates:
        return []

    # (recipient, in_reply_to) pairs. in_reply_to echoes the sender-chosen
    # message_id, so a reply only answers a message from the agent it went to:
    # otherwise one sender could use another sender's inbox file name as its
    # message_id, and a reply to the first would clear the second's message.
    # The third item is the machine the reply went to ("" when it named none and
    # answers the message whichever machine sent it).
    replied_to: set[tuple[str, str, str]] = set()
    for f in outbox_files:
        m = meta_of(f)
        if m and m.get("in_reply_to") and not m.get("receipt_for"):
            recipient = str(m.get("to") or "")
            delivered_ok = m.get("delivered") is not False
            key = entry_key(agents, recipient.strip().lower(), m.get("to_host"))
            if delivered_ok or not _is_push_reachable(key, agents):
                replied_to.add(
                    (
                        recipient.strip().lower(),
                        str(m["in_reply_to"]),
                        str(m.get("to_host") or "").strip().lower(),
                    )
                )
        if m and m.get("message_id"):
            my_outbox_ids.add(normalize_message_id(m["message_id"]))

    pending: list[dict] = []
    for name, m, thread_ids in candidates:
        sender = str(m.get("from")).strip().lower()
        sent_from = str(m.get("from_host") or "").strip().lower()
        if any(
            (sender, mid, host) in replied_to
            for mid in (name, str(m.get("message_id") or ""))
            for host in {"", sent_from}
        ):
            continue
        if any(normalize_message_id(thread_id) in my_outbox_ids for thread_id in thread_ids):
            continue
        m["file"] = name
        pending.append(m)
    return pending


def _mark_read(path: Path) -> None:
    """Stamp an inbox message ``read: true``. Idempotent. Handles missing key (pull-fetched msgs)."""
    _stamp_inbox(path, {"read": True})


def _mark_replied(path: Path) -> None:
    """Stamp an inbox message ``replied: true`` (and ``read: true``). Idempotent."""
    _stamp_inbox(path, {"read": True, "replied": True})


def _stamp_inbox(path: Path, flags: dict[str, bool]) -> None:
    if path.exists():
        stamp_inbox_flags(path, flags)


def _message_id_candidates(message_id: str) -> list[str]:
    """Filenames to try for a user-supplied message id, in order.

    Callers routinely have a message *stem* or a timestamp prefix in hand (from a
    journal, a task file, or an agent mail notification) rather than the exact
    inbox filename, so a bare stem must resolve to its ``.md`` file.
    Only ``.md`` files are messages (``list`` and ``pending`` glob ``*.md``), so
    a suffix-less file never resolves.
    """
    if Path(message_id).suffix == ".md":
        return [message_id]
    return [f"{message_id}.md"]


def _prefix_matches(base: Path, message_id: str) -> list[Path]:
    """Contained files starting with ``message_id``.

    Uses literal ``str.startswith`` rather than a glob so message ids carrying
    glob metacharacters cannot widen the match, and refuses ids containing a path
    separator (those are handled by the exact-candidate path, which is
    containment-checked). The caller checks uniqueness across all mailboxes.
    """
    if not message_id or os.sep in message_id or (os.altsep and os.altsep in message_id):
        return []
    try:
        matches = []
        for entry in sorted(base.iterdir()):
            if entry.name.startswith(message_id) and entry.suffix == ".md":
                path = _within(base, entry.name)
                if path is not None and path.is_file():
                    matches.append(path)
        return matches
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise click.ClickException(f"Cannot read {base}: {exc}") from exc


def _message_matches(
    message_id: str,
    *,
    folder: str = "inbox",
    mailbox: str | None = None,
    allow_prefix: bool = True,
) -> list[tuple[str, Path]]:
    if not message_id:
        return []
    mailboxes = [_normalize_mailbox(mailbox)] if mailbox is not None else _known_mailboxes()
    # An explicit ``name.md`` names one file in any mailbox and never falls back
    # to prefixes. A bare id resolves by stem and prefix together across the
    # whole scope, and is ambiguous when both hit different messages.
    for candidate in _message_id_candidates(message_id):
        matches = []
        for mailbox_name in mailboxes:
            path = _within(_mailbox_root(mailbox_name) / folder, candidate)
            if path is not None and path.is_file():
                matches.append((mailbox_name, path))
        if matches:
            if allow_prefix and candidate != message_id:
                # A bare id that names one file and prefixes others is ambiguous:
                # pulled filenames are peer-chosen, so an exact stem hit must not
                # shadow the message the prefix was meant to select.
                seen = {(mailbox_name, path.name) for mailbox_name, path in matches}
                matches += [
                    (mailbox_name, path)
                    for mailbox_name in mailboxes
                    for path in _prefix_matches(_mailbox_root(mailbox_name) / folder, message_id)
                    if (mailbox_name, path.name) not in seen
                ]
            return matches
    if not allow_prefix or Path(message_id).suffix == ".md":
        return []
    return [
        (mailbox_name, path)
        for mailbox_name in mailboxes
        for path in _prefix_matches(_mailbox_root(mailbox_name) / folder, message_id)
    ]


def _resolve_message(
    message_id: str,
    *,
    folder: str = "inbox",
    mailbox: str | None = None,
    allow_prefix: bool = True,
) -> tuple[str, Path] | None:
    matches = _message_matches(
        message_id, folder=folder, mailbox=mailbox, allow_prefix=allow_prefix
    )
    return matches[0] if len(matches) == 1 else None


def _message_not_found_error(
    message_id: str,
    *,
    folder: str = "inbox",
    mailbox: str | None = None,
) -> str:
    """Error text for an unresolved id, naming ambiguity when that is the cause.

    A bare "message not found" for a prefix that matched several files sends the
    caller hunting for a longer stem with no idea how many candidates exist, and
    the natural next move (pick one arbitrarily) is how a reply lands on the
    wrong thread. Say the count instead.
    """
    mailboxes = [_normalize_mailbox(mailbox)] if mailbox is not None else _known_mailboxes()
    count = len(_message_matches(message_id, folder=folder, mailbox=mailbox))
    if count > 1:
        return (
            f"Error: ambiguous message id: {message_id} matches {count} "
            f"message(s) in {', '.join(mailboxes)}/{folder}; pass --mailbox, a longer prefix or "
            f"the full filename"
        )
    return f"Error: message not found: {message_id}"


def _pending_for_mailboxes(
    mailboxes: list[str],
    *,
    self_name: str,
    window: int,
    agents: dict[str, dict[str, str]],
) -> list[dict]:
    pending: list[dict] = []
    for mailbox in mailboxes:
        messages = _pending_messages(_mailbox_root(mailbox), self_name, window, agents=agents)
        for meta in messages:
            row = dict(meta)
            row["mailbox"] = mailbox
            pending.append(row)
    pending.sort(
        key=lambda meta: str(meta.get("timestamp", "")),
    )
    return pending


def _partition_pending_for_mailboxes(
    mailboxes: list[str],
    *,
    self_name: str,
    window: int,
    agents: dict[str, dict[str, str]],
) -> tuple[list[dict], list[dict]]:
    """Return ``(fresh, stale)`` unreplied messages from a single mailbox scan."""
    all_pending = _pending_for_mailboxes(mailboxes, self_name=self_name, window=0, agents=agents)
    if window <= 0:
        return all_pending, []
    now = datetime.now(timezone.utc)
    fresh: list[dict] = []
    stale: list[dict] = []
    for m in all_pending:
        age = _age_days(m, now)
        if age is not None and age > window:
            stale.append(m)
        else:
            fresh.append(m)
    return fresh, stale


def _stale_pending(
    mailboxes: list[str],
    *,
    self_name: str,
    window: int,
    agents: dict[str, dict[str, str]],
) -> list[dict]:
    """Unreplied messages that aged out of the reply window (window=0 -> none).

    These are invisible to the actionable queue by design, but must never be
    silently dropped: an unanswered message that outlives the SLA window would
    otherwise disappear from ``pending`` forever, which is how a backlog builds
    up unnoticed over months.
    """
    if window <= 0:
        return []
    return _partition_pending_for_mailboxes(
        mailboxes, self_name=self_name, window=window, agents=agents
    )[1]


def _stale_summary(stale: list[dict]) -> str:
    """One-line backlog notice: count, oldest age, and how to see them."""
    now = datetime.now(timezone.utc)
    ages = [age for age in (_age_days(m, now) for m in stale) if age is not None]
    oldest = f", oldest {max(ages):.0f}d" if ages else ""
    return (
        f"⚠️  {len(stale)} unreplied message(s) older than the reply window{oldest} "
        "— not shown above. See: agent-msg pending --include-stale"
    )


def _outbox_rows_for_recipient(
    mailboxes: list[str],
    *,
    recipient: str,
    self_name: str,
) -> list[dict]:
    target = recipient.lower()
    rows: list[dict] = []
    workspace = str(_repo_root())
    for mailbox in mailboxes:
        outbox = _mailbox_root(mailbox) / "outbox"
        if not outbox.exists():
            continue
        for message_path in sorted(outbox.glob("*.md")):
            meta = meta_of(message_path)
            if not meta or not _matches_recipient(meta, target):
                continue
            row = dict(meta)
            row["agent"] = str(row.get("from") or self_name)
            row["file"] = message_path.name
            row["mailbox"] = str(row.get("mailbox") or mailbox)
            row["workspace"] = workspace
            rows.append(row)
    rows.sort(
        key=lambda meta: (
            str(meta.get("timestamp", "")),
            str(meta.get("agent", "")),
            str(meta.get("mailbox", "")),
            str(meta.get("file", "")),
        )
    )
    return rows


# Prepended to every remote command that needs `uv` (or other user-installed
# tools). `ssh host cmd` runs a non-interactive shell whose ~/.bashrc returns
# early, leaving only the system PATH, so `uv run gptmail ...` fails with
# exit 127 on a stock install.
REMOTE_PATH_PREFIX = 'export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"'


def _remote_pending_rows(
    agent_name: str,
    agent: dict[str, str],
    *,
    recipient: str,
    mailboxes: list[str],
    all_mailboxes: bool,
    timeout: float = 20,
) -> list[dict] | None:
    """Return pending message rows from a remote agent, or None if unreachable.

    Returns ``None`` when the agent could not be contacted (missing config,
    SSH failure, or timeout) so callers can distinguish "unreachable" from
    "reachable but no messages" (which returns ``[]``).
    """
    missing = [k for k in ("ssh", "workspace") if not agent.get(k)]
    if missing:
        click.echo(
            f"Warning: skipping {agent_name}; missing required key(s): {', '.join(missing)}",
            err=True,
        )
        return None
    cmd = [
        "uv",
        "run",
        "gptmail",
        "agent",
        "pending",
        "--for",
        recipient,
        "--json",
        "--local-only",
    ]
    if all_mailboxes:
        cmd.append("--all-mailboxes")
    else:
        cmd.extend(["--mailbox", mailboxes[0]])
    remote_cmd = " && ".join(
        [
            # Non-interactive SSH shells skip ~/.bashrc, so user-local tool
            # dirs (where `uv` normally lives) are not on PATH. Prepend them
            # explicitly instead of relying on the remote login environment.
            REMOTE_PATH_PREFIX,
            f"cd {shlex.quote(agent['workspace'])}",
            f"AGENT_NAME={shlex.quote(base_name(agent_name))} {shlex.join(cmd)}",
        ]
    )
    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "BatchMode=yes",
                agent["ssh"],
                remote_cmd,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        click.echo(f"Warning: failed to collect pending rows from {agent_name}: {e}", err=True)
        return None
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as e:
        click.echo(f"Warning: invalid pending JSON from {agent_name}: {e}", err=True)
        return None
    if not isinstance(payload, list):
        click.echo(
            f"Warning: invalid pending payload from {agent_name}: expected a list",
            err=True,
        )
        return None
    rows: list[dict] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        # Attribution comes from the peer we queried, never from its JSON: a
        # remote could otherwise label rows as another peer's.
        row["agent"] = agent_name
        row["workspace"] = agent["workspace"]
        rows.append(row)
    return rows


def _fleet_pending_rows(
    mailboxes: list[str],
    *,
    recipient: str,
    self_name: str,
    agents: dict[str, dict[str, str]],
    fleet: bool,
    all_mailboxes: bool,
) -> list[dict]:
    rows = _outbox_rows_for_recipient(mailboxes, recipient=recipient, self_name=self_name)
    if not fleet:
        return rows
    for agent_name, agent in peer_entries(agents, self_name).items():
        # Receive-only and pull-only peers expose no outbox to read over SSH:
        # anything they owe us arrives as a pushed message in our own inbox.
        if agent.get("delivery") in ("pull-only", "receive-only"):
            continue
        remote_rows = _remote_pending_rows(
            agent_name,
            agent,
            recipient=recipient,
            mailboxes=mailboxes,
            all_mailboxes=all_mailboxes,
        )
        if remote_rows is not None:
            rows.extend(remote_rows)
    rows.sort(
        key=lambda meta: (
            str(meta.get("timestamp", "")),
            str(meta.get("agent", "")),
            str(meta.get("mailbox", "")),
            str(meta.get("file", "")),
        )
    )
    return rows


# -- thread-scoped watch -----------------------------------------------------

# Exit status when ``watch``/``send --watch`` gives up waiting (as timeout(1)).
WATCH_TIMEOUT_EXIT = 124
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_duration(value: str | None) -> float | None:
    """Parse ``90``, ``90s``, ``30m``, ``2h`` or ``1d`` into seconds."""
    if value is None:
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", value.lower())
    if not match or float(match.group(1)) <= 0:
        raise click.BadParameter(f"invalid duration {value!r} (examples: 90s, 30m, 2h)")
    return float(match.group(1)) * _DURATION_UNITS[match.group(2)]


def _thread_key(value: object) -> str:
    """Normalize a message ID for thread matching.

    Message IDs are outbox filenames, but callers and older senders may drop the
    ``.md`` suffix or wrap the ID in ``<...>`` as email does.
    """
    key = str(value).strip().strip("<>")
    return key[:-3] if key.endswith(".md") else key


def normalize_message_id(value: object) -> str:
    """Correlate generated filename IDs with bare timestamp-microsecond receipts.

    Reuse watch's wrapper/suffix normalization, but keep its full local handles
    unchanged: watch output must still name a readable inbox file.
    """
    key = _thread_key(value) if value else ""
    generated = re.fullmatch(r"(\d{8}-\d{6}-\d{6})(?:-.+)?", key)
    return generated.group(1) if generated else key


def _parent_keys(meta: dict) -> list[str]:
    """``in_reply_to`` as normalized keys; it may be a scalar or a list."""
    raw = meta.get("in_reply_to")
    items = raw if isinstance(raw, list) else [raw]
    return [_thread_key(item) for item in items if item]


def _reaches_thread(key: str, target: str, parents: dict[str, list[str]]) -> bool:
    """Whether ``key``'s ``in_reply_to`` ancestry includes ``target``."""
    seen = {key}
    frontier = list(parents.get(key, []))
    while frontier:
        current = frontier.pop()
        if normalize_message_id(current) == normalize_message_id(target):
            return True
        if current in seen:
            continue
        seen.add(current)
        frontier.extend(parents.get(current, []))
    return False


def _local_thread_messages(
    mailboxes: list[str],
) -> tuple[dict[str, list[str]], list[tuple[str, dict, Path]]]:
    """Parent links from local inbox+outbox, plus the local inbox messages.

    Outbox messages matter for reply-to-a-reply: the peer's second reply points
    at our follow-up, which only exists in our outbox.
    """
    parents: dict[str, list[str]] = {}
    inbox_messages: list[tuple[str, dict, Path]] = []
    for mailbox in mailboxes:
        root = _mailbox_root(mailbox)
        for folder in ("inbox", "outbox"):
            directory = root / folder
            if not directory.exists():
                continue
            for path in sorted(directory.glob("*.md")):
                meta = meta_of(path)
                if not meta:
                    continue
                key = _thread_key(path.name)
                links = _parent_keys(meta)
                parents.setdefault(key, links)
                parents.setdefault(normalize_message_id(key), links)
                if meta.get("message_id"):
                    parents.setdefault(_thread_key(meta["message_id"]), links)
                if folder == "inbox":
                    inbox_messages.append((key, meta, path))
    return parents, inbox_messages


def _find_thread_root(thread: str) -> tuple[str, dict] | None:
    """Locate the watched message locally; returns ``(mailbox, meta)``."""
    filename = thread.strip().strip("<>")
    key = _thread_key(filename)
    # Generated bare receipts are an unambiguous prefix of their file;
    # arbitrary custom IDs must still resolve exactly.
    bare_receipt = re.fullmatch(r"\d{8}-\d{6}-\d{6}", key) is not None
    # Only an ID without ".md" is matched as a prefix.
    for candidate in dict.fromkeys([filename, f"{key}.md", *([key] if bare_receipt else [])]):
        for folder in ("outbox", "inbox"):
            resolved = _resolve_message(candidate, folder=folder, allow_prefix=bare_receipt)
            if resolved is not None:
                return resolved[0], meta_of(resolved[1]) or {}
    return None


def _session_send_keys(mailboxes: list[str]) -> set[str]:
    """Session asks, indexed once per scan in the same form as ``answers``."""
    keys = set()
    for mailbox in mailboxes:
        for path in (_mailbox_root(mailbox) / "outbox").glob("*.md"):
            sent = meta_of(path) or {}
            if sent.get("to_session"):
                ids = (path.name, sent.get("message_id"))
                keys.update(normalize_message_id(value) for value in ids if value)
    return keys


# -- CLI ---------------------------------------------------------------------


def _scanner_available() -> bool:
    """Whether the outbound secret scanner (``redact``) is importable."""
    try:
        from redact import collect_secret_literals  # noqa: F401
        from redact import redact as _scan  # noqa: F401
    except ImportError as exc:
        if exc.name != "redact":
            raise
        return False
    return True


@click.group(name="agent")
def agent() -> None:
    """Inter-agent SSH messaging (filesystem inbox/outbox over AgentTransport)."""
    try:
        current_host()
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None


@agent.command()
@click.argument("to")
@click.argument("subject")
@click.argument("content", required=False)
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to send from.")
@click.option(
    "--no-reply",
    is_flag=True,
    help="Mark the message as informational; the recipient owes no reply.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Send even if the same subject went to this agent within the last hour.",
)
@click.option(
    "--watch",
    "watch_reply",
    is_flag=True,
    help=(
        "After sending, block until the threaded reply arrives (pulled locally) and "
        "print its ID on stdout, like 'watch --thread ID --once --pull'."
    ),
)
@click.option(
    "--timeout",
    "watch_timeout",
    default="2h",
    show_default=True,
    metavar="DURATION",
    help=f"With --watch: give up after DURATION and exit {WATCH_TIMEOUT_EXIT}.",
)
@click.option(
    "--interval",
    "watch_interval",
    default=45,
    show_default=True,
    type=int,
    help="With --watch: poll interval in seconds.",
)
@click.pass_context
def send(
    ctx: click.Context,
    to: str,
    subject: str,
    content: str | None,
    mailbox: str,
    no_reply: bool,
    force: bool,
    watch_reply: bool,
    watch_timeout: str,
    watch_interval: int,
) -> None:
    """Send a message to another agent.

    Skips (exit 0) when a message with the same subject was already delivered to
    the same agent within the last hour, unless --force. With --watch, a skipped
    send waits on the earlier message's thread instead.
    """
    if watch_reply and no_reply:
        raise click.UsageError("--watch waits for a reply; it cannot be combined with --no-reply.")
    if watch_reply:
        _parse_duration(watch_timeout)  # validate before sending anything
    body = _read_body(content)
    agents = _load_agents()
    host = address_host(agents, to)
    to, session = split_session_address(agents, to)
    require_own_host(to, host, _self_name())
    if to == _self_name() and session is None and host is None:
        click.echo("Error: cannot send a message to yourself.", err=True)
        sys.exit(1)
    if to not in agents and host is None:
        click.echo(f"Error: unknown agent '{to}'. Known: {', '.join(agents)}", err=True)
        sys.exit(1)
    to = _resolve_alias(agents, to)
    require_own_host(to, host, _self_name())
    agents, host = route(agents, to, host)
    if (
        to == _self_name()
        and host in (None, current_host())
        and (session is None or agents[to].get("delivery") == "pull-only")
    ):
        click.echo("Error: cannot send a message to yourself.", err=True)
        sys.exit(1)
    mailbox = _normalize_mailbox(mailbox)
    deliver = _ssh_deliver(agents, mailbox=session_mailbox_name(session) if session else mailbox)
    transport = _transport(deliver=deliver, mailbox=mailbox)
    recipient = to
    # As the transport stores it, so the dedup below compares like with like.
    subject = sanitize_single_line(subject)
    address = f"{recipient}@{host}" if host else recipient
    lock_key = f"{address}/{session}" if session else address  # plain key unchanged
    with _send_lock(transport, f"send:{lock_key}|{subject}"):
        duplicate = (
            None
            if force
            else _recent_outbox_duplicate(transport, recipient, subject, session, host)
        )
        if not duplicate:
            message_id = _send_or_fail(
                transport,
                to,
                subject,
                body,
                reply_expected=not no_reply,
                to_session=session,
                to_host=host,
            )
    if duplicate:
        click.echo(
            f"Skipping: '{subject}' was already sent to {address} within the last "
            f"{OUTBOX_DEDUP_TTL // 60} min ({duplicate}). Use --force to send anyway.",
            err=True,
        )
        if watch_reply:
            _watch_sent_reply(ctx, duplicate, address, mailbox, watch_timeout, watch_interval)
        return
    _track_sent(transport, message_id, reply_to=None)
    if _delivery_failed(message_id, mailbox=mailbox):
        click.echo(
            f"Delivery to {address} FAILED — saved to outbox (delivered: false). "
            "It was NOT received.",
            err=True,
        )
        sys.exit(1)
    click.echo(f"Sent to {address}{f'/{session}' if session else ''}: {subject}")
    if watch_reply:
        _watch_sent_reply(ctx, message_id, address, mailbox, watch_timeout, watch_interval)
    elif not no_reply:
        mailbox_arg = "" if mailbox == "default" else f" --mailbox {shlex.quote(mailbox)}"
        click.echo(
            f"Message ID: {message_id}\n"
            f"Wait for the reply: gptmail agent watch --thread {shlex.quote(message_id)}"
            f"{mailbox_arg} --once --pull --timeout 2h",
            err=True,
        )


def _watch_sent_reply(
    ctx: click.Context,
    message_id: str,
    recipient: str,
    mailbox: str,
    timeout: str,
    interval: int,
) -> None:
    """Block on the reply to a just-sent message (``send --watch``)."""
    click.echo(f"Message ID: {message_id}", err=True)
    ctx.invoke(
        watch,
        to_recipient=None,
        from_agents=recipient,
        interval=interval,
        once=True,
        do_pull=True,
        mailbox=mailbox,
        all_mailboxes=False,
        thread=message_id,
        timeout=timeout,
    )


@agent.command()
@click.argument("subject")
@click.argument("content", required=False)
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to send from.")
@click.option(
    "--no-reply",
    is_flag=True,
    help="Mark the broadcast as informational; recipients owe no reply.",
)
def broadcast(subject: str, content: str | None, mailbox: str, no_reply: bool) -> None:
    """Send a message to every agent in the registry except self."""
    body = _read_body(content)
    agents = _load_agents()
    mailbox = _normalize_mailbox(mailbox)
    recipients = broadcast_recipients(agents, _self_name())
    if not recipients:
        click.echo("No other agents in registry.", err=True)
        return
    failures = []
    subject = sanitize_single_line(subject)
    for name in recipients:
        to, _, address_host_part = name.partition("@")
        routed, host = route(agents, to, address_host_part)
        transport = _transport(deliver=_ssh_deliver(routed, mailbox=mailbox), mailbox=mailbox)
        message_id = _send_or_fail(
            transport, to, subject, body, reply_expected=not no_reply, to_host=host
        )
        _track_sent(transport, message_id, reply_to=None)
        if _delivery_failed(message_id, mailbox=mailbox):
            click.echo(f"Delivery to {name} FAILED (delivered: false).", err=True)
            failures.append(name)
        else:
            click.echo(f"Sent to {name}: {subject}")
    if failures:
        click.echo(f"Broadcast incomplete: {len(failures)} delivery failure(s).", err=True)
        sys.exit(1)


@agent.command(name="receive")
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None,
    help="Recipient workspace root. Pin an absolute path in the forced command.",
)
@click.option(
    "--mailbox",
    default=None,
    help="Mailbox to receive into (default: $GPTMAIL_RECEIVE_MAILBOX or 'default').",
)
@click.option(
    "--expect-sender",
    default=None,
    help=(
        "Refuse a message whose From is not this agent. Bind it per key with a "
        "forced command, e.g. 'gptmail agent receive --expect-sender alice'."
    ),
)
@click.option(
    "--expect-host",
    default=None,
    metavar="HOST",
    help=(
        "Refuse a message whose from_host (the sending machine) is not HOST. "
        "Bind it per key, like --expect-sender."
    ),
)
@click.option(
    "--max-bytes",
    default=MAX_MESSAGE_BYTES,
    show_default=True,
    type=int,
    help="Refuse a message larger than this many bytes.",
)
def receive_cmd(
    workspace: Path | None,
    mailbox: str | None,
    expect_sender: str | None,
    expect_host: str | None,
    max_bytes: int,
) -> None:
    """Receive one message on stdin and publish it to the inbox.

    This is the whole recipient side of the receive-only transport: an operator
    can pin a sender's key with a forced command. ``--expect-sender`` binds that
    SSH key to one peer; without it the key can post as any sender. E.g.

    \b
        command="gptmail agent receive --workspace /srv/bob --expect-sender alice",restrict ssh-ed25519 ... alice

    so the sender never needs a login shell here. The command reads one bounded
    message, validates its frontmatter, and writes it atomically under
    ``messages/inbox/``. It never runs anything the sender asked for; a
    client-requested command other than the receive verb is refused, so
    ``ssh recipient 'ls'`` fails loudly instead of looking like an empty message.

    Prints the published filename on success. Exit 1 on any refusal.
    """
    if max_bytes <= 0:
        raise click.UsageError("--max-bytes must be positive.")
    try:
        check_original_command(os.environ.get("SSH_ORIGINAL_COMMAND"))
    except ReceiveError as e:
        raise click.ClickException(str(e)) from None

    mailbox_name = mailbox or os.environ.get("GPTMAIL_RECEIVE_MAILBOX") or "default"
    bound_sender = expect_sender or os.environ.get("GPTMAIL_SENDER") or None

    data = sys.stdin.buffer.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise click.ClickException(f"refused: message exceeds the {max_bytes}-byte receive limit")
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError:
        raise click.ClickException("refused: message is not valid UTF-8") from None
    if not raw.strip():
        raise click.ClickException("refused: no message on stdin")

    try:
        messages = workspace / "messages" if workspace is not None else _messages_dir()
        inbox = mailbox_inbox(messages, mailbox_name)
        published = publish_message(
            raw,
            inbox,
            expected_sender=bound_sender,
            expected_host=expect_host,
            self_name=_self_name(),
            self_host=current_host(),
        )
    except ReceiveError as e:
        raise click.ClickException(str(e)) from None
    click.echo(published.name)


@agent.command()
def doctor() -> None:
    """Check that this install can actually deliver messages.

    ``agent send`` scans outbound text with ``require_scanner=True`` and refuses
    to deliver without the scanner, so a missing ``redact`` package blocks every
    send. Report it here instead of at the first blocked message: a plain
    reinstall of the CLI without its ``secrets`` extra drops the scanner
    (gptme-contrib#2051).
    """
    if not _scanner_available():
        raise click.ClickException(
            "Outbound secret scanner unavailable: the `redact` package is missing "
            "or incompatible, so `gptmail agent send` refuses to deliver.\n"
            "Install the CLI together with it (needs Python 3.11 or newer), e.g.\n"
            '  uv tool install --force "gptmail[secrets]"\n'
            "PyPI `redact` is an unrelated project; the scanner's distribution is "
            "`gptme-redact`."
        )
    click.echo("outbound secret scanner: ok")


def _arrival(path: Path, sort_ts: object) -> tuple[datetime, datetime]:
    """Rank key for *path*: the receiver-stamped mtime, then the sender's field.

    A peer chooses the frontmatter ``timestamp``, so ranking by it would let one
    stamped in the future push real mail out of a ``--limit`` view. It only
    breaks ties between messages that arrived in the same instant. A file
    without a usable mtime ranks oldest rather than falling back to its claim.
    """
    claimed = AgentTransport._parse_ts(sort_ts)
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc), claimed
    except (OSError, OverflowError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc), claimed


@agent.command(name="list")
@click.argument("folder", default="inbox")
@click.option("--all", "-a", "show_all", is_flag=True, help="Include already-read messages.")
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to inspect.")
@click.option("--all-mailboxes", is_flag=True, help="Scan default plus every named mailbox.")
@click.option(
    "--limit",
    "-n",
    type=click.IntRange(min=0),
    default=20,
    show_default=True,
    help="Show only the newest N matching messages; 0 shows all.",
)
def list_cmd(folder: str, show_all: bool, mailbox: str, all_mailboxes: bool, limit: int) -> None:
    """List messages in a folder (default: inbox, unread only).

    Mirrors ``agent-msg.py list``: the inbox shows only unread messages by
    default (each line prefixed ``*``); pass ``--all`` to include read ones.
    Non-inbox folders (outbox/sent) always list everything. The line format
    ``  {marker} [{ts}] {sender}: {subject}  ({file})`` matches agent-msg.py so
    the planned thin shim is a faithful drop-in. ``--limit`` keeps the newest
    N matches (by arrival here) in listing order and reports how many it hid.

    The "``... and N older``" footer goes to stderr, never stdout: it shares the
    two-space indent of the message rows, so on stdout a line-oriented consumer
    would read it as a malformed extra row. stdout stays exactly the rows.
    """
    mailboxes = _selected_mailboxes(mailbox, all_mailboxes)
    unread_only = folder == "inbox" and not show_all
    lines: list[tuple[tuple[datetime, datetime], str]] = []
    show_prefix = all_mailboxes or any(name != "default" for name in mailboxes)
    for mailbox_name in mailboxes:
        folder_dir = _within(_mailbox_root(mailbox_name), folder)
        if folder_dir is None:
            raise click.ClickException(f"Invalid folder name: {folder!r}")
        transport = _transport(mailbox=mailbox_name)
        rows = transport.list_inbox(folder)
        for message_id, _subject, sort_ts in rows:
            meta = meta_of(folder_dir / message_id) or {}
            is_read = bool(meta.get("read"))
            if unread_only and is_read:
                continue
            ts = sanitize_single_line(meta.get("timestamp", "unknown"))
            sender = sanitize_single_line(meta.get("from", "unknown"))
            subject = sanitize_single_line(meta.get("subject", "(no subject)"))
            marker = " " if is_read else "*"
            prefix = _format_mailbox_prefix(mailbox_name, show=show_prefix)
            lines.append(
                (
                    _arrival(folder_dir / message_id, sort_ts),
                    f"  {marker} {prefix}[{ts}] {sender}: {subject}  ({message_id})",
                )
            )
    if not lines:
        scope = "across mailboxes" if all_mailboxes else f"in {folder}"
        click.echo("No unread messages." if unread_only else f"No messages {scope}.")
        return
    hidden = len(lines) - limit if limit else 0
    keep: list[int] = list(range(len(lines)))
    if hidden > 0:
        newest = sorted(keep, key=lambda i: lines[i][0])[-limit:]
        keep = sorted(newest)
    for i in keep:
        click.echo(lines[i][1])
    if hidden > 0:
        # stderr: a row-shaped footer on stdout would parse as a message line.
        click.echo(f"  ... and {hidden} older (pass --limit 0 for all)", err=True)


@agent.command()
@click.argument("message_id")
@click.option("--thread", is_flag=True, help="Include locally-available ancestors.")
@click.option("--mailbox", default=None, help="Restrict lookup to a specific mailbox.")
def read(message_id: str, thread: bool, mailbox: str | None) -> None:
    """Read a message (marks it read), optionally with its thread."""
    resolved = _resolve_message(message_id, folder="inbox", mailbox=mailbox)
    if resolved is None:
        click.echo(_message_not_found_error(message_id, mailbox=mailbox), err=True)
        sys.exit(1)
    mailbox_name, msg_path = resolved
    transport = _transport(mailbox=mailbox_name)
    try:
        # Pass the resolved filename: the caller's id may be a stem or a prefix
        # that the transport's exact lookup would reject.
        local_id = msg_path.relative_to(transport.inbox.resolve()).as_posix()
        click.echo(transport.read(local_id, include_thread=thread))
    except FileNotFoundError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@agent.command()
@click.argument("message_id")
@click.option("--mailbox", default=None, help="Restrict lookup to a specific mailbox.")
def ack(message_id: str, mailbox: str | None) -> None:
    """Mark an inbox message handled without sending a reply.

    For information-only messages that need no answer: stamps ``replied: true``
    (and ``read: true``) so the message leaves ``pending`` but stays in ``list``.
    """
    resolved = _resolve_message(message_id, folder="inbox", mailbox=mailbox)
    if resolved is None:
        click.echo(_message_not_found_error(message_id, mailbox=mailbox), err=True)
        sys.exit(1)
    mailbox_name, msg_path = resolved
    transport = _transport(mailbox=mailbox_name)
    with _send_lock(transport, f"reply:{msg_path.name}"):
        try:
            _mark_replied(msg_path)
        except OSError as exc:
            click.echo(f"Error: could not mark {msg_path.name} replied: {exc}", err=True)
            sys.exit(1)
        meta = meta_of(msg_path)
    # _mark_replied skips files without parseable frontmatter; never report a
    # stamp that did not land, or the message stays pending and re-dispatches.
    if not (meta and meta.get("replied") is True):
        click.echo(f"Error: could not mark {msg_path.name} replied (no frontmatter?)", err=True)
        sys.exit(1)
    click.echo(f"Acknowledged {msg_path.name} (no reply sent).")


@agent.command()
@click.argument("message_id")
@click.argument("content", required=False)
@click.option("--mailbox", default=None, help="Restrict lookup to a specific mailbox.")
@click.option(
    "--fence",
    type=click.IntRange(min=1, max=MAX_REPLY_FENCE),
    default=None,
    help=(
        "Cross-host reply-claim fence (the grant's epoch from "
        "'gptme-coordination remote-claim'). The receiver refuses a reply to the "
        "same message carrying a lower fence than one it already accepted."
    ),
)
@click.option(
    "--progress",
    is_flag=True,
    help=(
        "Send a status note ('started', 'waiting for CI') instead of the answer: the "
        "message stays pending here and unanswered there. Works any number of times, "
        "also after the reply."
    ),
)
def reply(
    message_id: str, content: str | None, mailbox: str | None, fence: int | None, progress: bool
) -> None:
    """Reply to an inbox message, threading via in_reply_to.

    With --progress, send a status note that links to it with receipt_for instead.
    """
    if progress and fence is not None:
        raise click.UsageError("--fence guards the answer; it cannot be combined with --progress.")
    resolved = _resolve_message(message_id, folder="inbox", mailbox=mailbox)
    if resolved is None:
        click.echo(_message_not_found_error(message_id, mailbox=mailbox), err=True)
        sys.exit(1)
    mailbox_name, msg_path = resolved
    body = _read_body(content)
    agents = _load_agents()
    # A reply to a session send leaves from, and lands in, the sender's own mailbox
    # (outbox and push alike), not the session mailbox the question arrived in.
    return_mailbox = reply_mailbox(meta_of(msg_path) or {}, mailbox_name)
    transport = _transport(mailbox=mailbox_name)
    local_id = msg_path.relative_to(transport.inbox.resolve()).as_posix()
    # Hold the lock from the replied re-check until replied:true is stamped, so
    # a concurrent session replying to the same message sees the stamp.
    with _send_lock(transport, f"reply:{local_id}"):
        original = meta_of(msg_path)
        if original is None:
            click.echo(f"Error: message not found: {message_id}", err=True)
            sys.exit(1)
        # Idempotency guard: skip if a prior session already stamped replied:true.
        # Protects against cascade reprocessing sending duplicate replies.
        if original.get("replied") and not progress:
            click.echo(
                f"Skipping {message_id}: already replied (idempotency guard). "
                "Use --progress for a further status note.",
                err=True,
            )
            return
        recipient = str(original.get("from", "")).lower()
        if not recipient:
            click.echo(f"Error: cannot determine sender of {message_id}", err=True)
            sys.exit(1)
        recipient = _resolve_alias(agents, recipient)
        # Back to the machine that asked, when the registry has an entry for it.
        agents, host = route(agents, recipient, original.get("from_host"))
        require_known_host(agents, recipient, original.get("from_host"))
        # Mail from this machine (a send to one of our own sessions) needs no entry.
        if recipient == _self_name() and not is_own_message(
            {**original, "from": recipient}, recipient
        ):
            if host is None:
                raise click.ClickException(
                    f"no registry entry '{recipient}@{sanitize_single_line(original['from_host'])}' "
                    "to reply to."
                )
            require_own_host(recipient, host, _self_name())
        outbound = _transport(
            deliver=_ssh_deliver(agents, mailbox=return_mailbox), mailbox=return_mailbox
        )
        subject = sanitize_single_line(original.get("subject", ""))
        if progress:
            subject = f"Status: {subject}"  # not "Re:", which readers take for an answer
        elif not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        # The inbox filename is local; receive-only peers retain the sender's
        # original ID in frontmatter for reply links across the wire.
        parent_id = str(original.get("message_id") or local_id)
        reply_id = _send_or_fail(
            outbound,
            recipient,
            subject,
            body,
            reply_to=None if progress else parent_id,
            reply_fence=fence,
            to_host=host,
            receipt_for=parent_id if progress else None,
        )
        if _delivery_failed(reply_id, mailbox=return_mailbox):
            if progress:
                pass  # nothing was answered, so there is nothing to stamp
            elif return_mailbox != mailbox_name and not _is_push_reachable(recipient, agents):
                try:
                    _mark_replied(msg_path)  # a pulled draft; this outbox scan cannot see it
                except OSError as exc:
                    click.echo(
                        f"Warning: {message_id} could not be marked replied ({exc}).", err=True
                    )
            click.echo(
                f"Delivery to {recipient} FAILED — saved to outbox (delivered: false). "
                "It was NOT received.",
                err=True,
            )
            sys.exit(1)
        if progress:
            _track_sent(outbound, reply_id, reply_to=None)
            click.echo(f"Sent status to {recipient}: {subject}")
            return
        _track_sent(outbound, reply_id, reply_to=parent_id, local_reply_to=local_id)
        try:
            _mark_replied(msg_path)
        except OSError as exc:
            click.echo(
                f"Warning: the reply was sent, but {message_id} could not be marked replied "
                f"({exc}). Do not send it again.",
                err=True,
            )
    click.echo(f"Replied to {recipient}: {subject}")


@agent.command()
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to inspect.")
@click.option("--all-mailboxes", is_flag=True, help="Scan default plus every named mailbox.")
@click.option(
    "--for",
    "for_recipient",
    default=None,
    help="Show messages pending for a recipient.",
)
@click.option(
    "--as",
    "as_identity",
    default=None,
    metavar="IDENTITY",
    help=(
        "Check pending as this identity instead of AGENT_NAME/$USER. "
        "Useful for pull-only recipients (e.g. humans) reviewing their local inbox."
    ),
)
@click.option("--fleet", is_flag=True, help="Fan out across all registered agents.")
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--include-stale",
    is_flag=True,
    help="Also list unreplied messages that aged out of the reply window.",
)
@click.option("--local-only", is_flag=True, hidden=True, help="Skip fleet fan-out.")
def pending(
    mailbox: str,
    all_mailboxes: bool,
    for_recipient: str | None,
    as_identity: str | None,
    fleet: bool,
    json_output: bool,
    include_stale: bool,
    local_only: bool,
) -> None:
    """Show inbox messages awaiting a reply (timely-reply SLA).

    Pull-only recipients (e.g. humans who use ``gptmail agent pull``) can use
    ``--as <identity>`` to inspect which of their local inbox messages still
    await a reply, without relying on ``AGENT_NAME`` or ``$USER`` being set:

    \b
        gptmail agent pull --as erik
        gptmail agent pending --as erik
    """
    agents = _load_agents(warn_missing=False)
    mailboxes = _selected_mailboxes(mailbox, all_mailboxes)
    self_name = (as_identity or _self_name()).lower()
    if for_recipient:
        if fleet and local_only:
            raise click.BadParameter("--fleet and --local-only are mutually exclusive")
        rows = _fleet_pending_rows(
            mailboxes,
            recipient=for_recipient,
            self_name=self_name,
            agents=agents,
            fleet=fleet and not local_only,
            all_mailboxes=all_mailboxes,
        )
        if json_output:
            click.echo(json.dumps(rows, indent=2, sort_keys=True, default=str))
            return
        if not rows:
            click.echo(f"No messages pending for {for_recipient.lower()}.")
            return
        click.echo(f"{len(rows)} message(s) pending for {for_recipient.lower()}:")
        show_prefix = all_mailboxes or any(
            str(row.get("mailbox", "default")) != "default" for row in rows
        )
        for row in rows:
            prefix = _format_mailbox_prefix(str(row.get("mailbox", "default")), show=show_prefix)
            timestamp = sanitize_single_line(row.get("timestamp", "unknown"))
            subject = sanitize_single_line(row.get("subject", ""))
            agent_name = sanitize_single_line(row.get("agent", "unknown"))
            file_name = sanitize_single_line(row.get("file", ""))
            workspace = sanitize_single_line(row.get("workspace", ""))
            click.echo(
                f"  {agent_name} {prefix}[{timestamp}] {subject}  ({file_name} @ {workspace})"
            )
        return
    if fleet:
        raise click.BadParameter("--fleet requires --for", param_hint="--fleet")
    if json_output:
        raise click.BadParameter("--json requires --for", param_hint="--json")
    if local_only:
        raise click.BadParameter("--local-only requires --for", param_hint="--local-only")
    window = 0 if include_stale else _reply_window_days()
    msgs, stale = _partition_pending_for_mailboxes(
        mailboxes,
        self_name=self_name,
        window=window,
        agents=agents,
    )
    show_prefix = all_mailboxes or any(name != "default" for name in mailboxes)
    if msgs:
        click.echo(f"{len(msgs)} message(s) awaiting reply:")
        for m in msgs:
            prefix = _format_mailbox_prefix(str(m.get("mailbox", "default")), show=show_prefix)
            sender = sanitize_single_line(m.get("from"))
            subject = sanitize_single_line(m.get("subject", ""))
            click.echo(f"  {prefix}{m['file']}  from {sender}: {subject}")
    else:
        click.echo("No messages awaiting reply.")
    if stale:
        click.echo(_stale_summary(stale))


def _pull_destination(row: dict, *, fallback_mailbox: str) -> Path | None:
    """Return a contained local inbox path for a remote pending row."""
    filename = str(row.get("file") or "")
    if not safe_pull_filename(filename):
        return None
    row_mailbox = _normalize_mailbox(str(row.get("mailbox") or fallback_mailbox))
    row_mailbox = pulled_session_mailbox(row) or row_mailbox  # both validated
    inbox = _mailbox_root(row_mailbox) / "inbox"
    return _within(inbox, filename)


def _pulled_binding_error(path: Path, *, peer: str, recipient: str) -> str | None:
    """Why a message pulled from ``peer`` must not be imported, or ``None``.

    The pulled bytes come from the peer's own outbox, so ``from`` (and, for an
    ``agent@host`` peer, ``from_host``) must name that peer, the same binding
    ``receive`` enforces on its per-sender key. ``to``
    is checked against the fetched file, not the peer-supplied listing row.
    """
    try:
        meta = split_frontmatter(path.read_text(encoding="utf-8"))[0]
    except UnicodeDecodeError:  # undecodable bytes refuse this file only
        return "not valid UTF-8 text"
    except OSError:
        meta = None
    if meta is None:
        return "no parseable frontmatter"
    sender = str(meta.get("from") or "").strip().lower()
    name, _, host = peer.strip().lower().partition("@")
    if sender != name:
        return f"'from' is {sender or '(missing)'!r}, not the peer {peer!r}"
    from_host = str(meta.get("from_host") or "").strip().lower()
    if host and not from_host:
        return f"'from_host' is missing; set GPTMAIL_HOST={host} on the peer {peer!r}"
    if host and from_host != host:
        return f"'from_host' is {from_host!r}, not the peer {peer!r}"
    to = meta.get("to")
    targets = to if isinstance(to, list) else [to]
    if recipient.strip().lower() not in {str(t or "").strip().lower() for t in targets}:
        return f"'to' does not name {recipient!r}"
    to_host = str(meta.get("to_host") or "").strip().lower()
    own = current_host()
    if to_host and own is not None and to_host != own:
        return f"'to_host' is {to_host!r}, not this machine"
    return None


def _received_ids(inbox: Path) -> set[tuple[str, str, str]]:
    """``(message_id, from, from_host)`` of every message in ``inbox``.

    A pushed message is filed under a name of its own and carries the sender's
    filename as ``message_id``, so a pull recognizes it by these. Not to be called
    for every listed message: with a few thousand on both sides that is minutes of
    CPU per pull.
    """
    ids = set()
    for path in inbox.glob("*.md"):
        if meta := meta_of(path):
            ids.add(
                (
                    str(meta.get("message_id") or ""),
                    str(meta.get("from", "")).lower(),
                    str(meta.get("from_host") or "").strip().lower(),
                )
            )
    return ids


def _fetch_from_agent(
    agent_name: str,
    agent: dict[str, str],
    *,
    self_name: str,
    mailboxes: list[str],
    all_mailboxes: bool,
    fallback_mailbox: str | None = None,
) -> tuple[list[Path], bool, bool]:
    """Fetch, over ssh, outbox messages addressed to ``self_name`` from a remote agent's outbox.

    Returns ``(new_files, had_failure, was_unreachable)`` where:
    - ``new_files`` is the list of newly-written local inbox paths (skips files
      already present).
    - ``had_failure`` is True if any error occurred (unreachable or a failed fetch).
    - ``was_unreachable`` is True if the SSH/listing step failed (agent never responded).

    Distinguishing ``was_unreachable`` from fetch-only failures lets callers track
    which agents were contacted at all (``agents_polled``) vs. which had any error
    (``failed_agents``).

    Logs SSH errors as warnings so one unreachable agent doesn't abort the
    whole pull — the caller collects partial results and reports the total.
    """
    _rows = _remote_pending_rows(
        agent_name,
        agent,
        recipient=self_name,
        mailboxes=mailboxes,
        all_mailboxes=all_mailboxes,
    )
    # None means SSH/config failure (unreachable); [] means reachable but no messages.
    if _rows is None:
        return [], True, True
    rows = _rows
    fallback_mailbox = fallback_mailbox or (mailboxes[0] if mailboxes else "default")
    ssh_target = agent["ssh"]
    workspace = agent["workspace"]
    ctl_path = _ssh_control_path(ssh_target)
    ssh_opts = [
        "-o",
        "ConnectTimeout=5",
        "-o",
        "BatchMode=yes",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={ctl_path}",
        "-o",
        "ControlPersist=60",
    ]
    new_files: list[Path] = []
    any_fetch_failure = False
    received: dict[Path, set[tuple[str, str, str]]] = {}  # per inbox, read when needed
    for row in rows:
        if not for_this_host(row, self_name):
            continue
        filename = str(row.get("file") or "")
        try:
            dest = _pull_destination(row, fallback_mailbox=fallback_mailbox)
        except click.BadParameter as e:
            click.echo(f"Warning: refusing invalid mailbox from {agent_name}: {e}", err=True)
            continue
        if dest is None:
            if filename:
                click.echo(
                    f"Warning: refusing unsafe filename from {agent_name}: {sanitize_single_line(filename)}",
                    err=True,
                )
            continue
        temp_dest = None
        try:
            # Cheap check first: the peer lists every message it ever sent us, and
            # nearly all of them are here already.
            already_received = dest.exists()
            if not already_received:
                inbox = dest.parent
                key = (
                    filename,
                    base_name(agent_name.lower()),
                    str(row.get("from_host") or "").strip().lower(),
                )
                if key not in received.get(inbox, set()):
                    # Looks new. Read the inbox again: it may have been pushed meanwhile.
                    received[inbox] = _received_ids(inbox)
                already_received = key in received[inbox]
            if already_received:
                # Skip-if-exists is load-bearing: local inbox copies carry
                # read/replied stamps that the sender's outbox never has.
                # Recopying would silently reset tracking (gptme/gptme-contrib#1476).
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            # The row's mailbox field tells us which remote outbox subfolder to look in.
            row_mailbox = _normalize_mailbox(str(row.get("mailbox") or fallback_mailbox))
            if row_mailbox == "default":
                remote_path = f"{workspace}/messages/outbox/{filename}"
            else:
                remote_path = f"{workspace}/messages/mailboxes/{row_mailbox}/outbox/{filename}"
            fd, temp_name = tempfile.mkstemp(prefix=".delivery-", dir=dest.parent)
            temp_dest = Path(temp_name)
            os.close(fd)
            # Over ssh rather than scp, for the reason given in _ssh_deliver.
            with temp_dest.open("wb") as message:
                subprocess.run(
                    ["ssh", *ssh_opts, ssh_target, f"cat {shlex.quote(remote_path)}"],
                    check=True,
                    stdin=subprocess.DEVNULL,  # else ssh eats the caller's input
                    stdout=message,
                    stderr=subprocess.PIPE,
                    timeout=15,
                )
            refusal = _pulled_binding_error(temp_dest, peer=agent_name, recipient=self_name)
            if refusal:
                click.echo(f"Warning: refusing {filename} from {agent_name}: {refusal}", err=True)
                continue
            # Receiver-local arrival, not a timestamp supplied by the sender.
            arrival = time.time()
            os.utime(temp_dest, (arrival, arrival))
            try:
                os.link(temp_dest, dest)
            except FileExistsError:
                continue  # A concurrent pull published this message first.
            new_files.append(dest)
        except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            said = (getattr(e, "stderr", None) or b"").decode("utf-8", "replace").strip()
            reason = f"{e}: {sanitize_single_line(said)}" if said else str(e)
            click.echo(f"Warning: failed to fetch {filename} from {agent_name}: {reason}", err=True)
            any_fetch_failure = True
        finally:
            if temp_dest is not None:
                try:
                    temp_dest.unlink(missing_ok=True)
                except OSError as e:
                    click.echo(f"Warning: failed to clean up {temp_dest}: {e}", err=True)
                    any_fetch_failure = True
    return new_files, any_fetch_failure, False


@agent.command()
@click.option(
    "--as",
    "as_recipient",
    default=None,
    metavar="IDENTITY",
    help=(
        "Pull as this identity instead of AGENT_NAME/$USER. "
        "Useful for pull-only recipients (e.g. humans) checking from a different host."
    ),
)
@click.option(
    "--from",
    "from_agent",
    default=None,
    help="Fetch only from this agent (all its machines), or one NAME@HOST.",
)
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to fetch into.")
@click.option(
    "--all-mailboxes",
    is_flag=True,
    help="Pull across default plus every named mailbox.",
)
@click.option(
    "--notify-cmd",
    default=None,
    metavar="CMD",
    help=(
        "Command to invoke when new messages arrive. "
        "Receives NEW_COUNT (integer) and SUMMARY (human-readable string) as environment variables."
    ),
)
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="List candidates without fetching files or verifying message binding.",
)
def pull(
    as_recipient: str | None,
    from_agent: str | None,
    mailbox: str,
    all_mailboxes: bool,
    notify_cmd: str | None,
    json_output: bool,
    dry_run: bool,
) -> None:
    """Pull messages from all SSH-reachable agents' outboxes (pull-only recipients).

    Iterates the agents.yaml registry, fetches outbox messages addressed to
    this identity from every agent with an SSH target (or only --from), and
    deduplicates them into the local inbox by filename. Intended for human recipients who cannot
    receive inbound SSH push delivery — run on a cron/launchd schedule (e.g.
    every 30 minutes) to surface messages without manual polling.

    Dry-run counts are candidates from peer-supplied listings, not verified
    deliveries. Sender/recipient binding is checked only after the real fetch;
    dry-run JSON includes ``binding_verified: false`` to mark that distinction.

    Machine-readable output (for scripted callers and notification daemons):

    \b
        gptmail agent pull --json
        # {"new_count": 3, "files": ["msg-abc.md", ...], "agents_polled": 2}

    Notification hook:

    \b
        # Use an explicit shell when environment expansion is wanted
        gptmail agent pull --notify-cmd "sh -c 'notify-send gptmail \"$SUMMARY\"'"
    """
    agents = _load_agents()
    self_name = (as_recipient or _self_name()).lower()
    if from_agent is not None:
        from_agent = from_agent.strip().lower()
        agents = named_entries(agents, from_agent, self_name)
        if not agents:
            raise click.BadParameter(f"unknown agent '{from_agent}'", param_hint="--from")
    mailboxes = _selected_mailboxes(mailbox, all_mailboxes)
    remote_mailboxes = [] if all_mailboxes else mailboxes

    new_files: list[Path] = []
    agents_polled: list[str] = []
    failed_agents: list[str] = []

    if dry_run and not json_output:
        click.echo("[dry-run] Listing candidates only; message binding is not verified.")

    for agent_name, agent_cfg in peer_entries(agents, self_name).items():
        # Skip pull-only agents (no inbound SSH) and receive-only peers: the
        # forced command exposes no shell, so fetching from their outbox is not
        # possible. Replies from them arrive pushed into our own inbox instead.
        if agent_cfg.get("delivery") in ("pull-only", "receive-only"):
            continue
        if not all(agent_cfg.get(k) for k in ("ssh", "workspace")):
            continue

        if dry_run:
            try:
                _dry_rows = _remote_pending_rows(
                    agent_name,
                    agent_cfg,
                    recipient=self_name,
                    mailboxes=remote_mailboxes,
                    all_mailboxes=all_mailboxes,
                )
            except (OSError, ValueError) as e:
                # One peer's malformed data must not stop the others being polled.
                click.echo(f"Warning: pull from {agent_name} failed: {e}", err=True)
                _dry_rows = None
            if _dry_rows is None:
                failed_agents.append(agent_name)
                continue
            agents_polled.append(agent_name)
            for row in _dry_rows:
                if not for_this_host(row, self_name):
                    continue
                filename = str(row.get("file") or "")
                try:
                    dest = _pull_destination(row, fallback_mailbox=mailboxes[0])
                except click.BadParameter as e:
                    click.echo(
                        f"Warning: refusing invalid mailbox from {agent_name}: {e}",
                        err=True,
                    )
                    continue
                if dest is None:
                    if filename:
                        click.echo(
                            f"Warning: refusing unsafe filename from {agent_name}: {sanitize_single_line(filename)}",
                            err=True,
                        )
                    continue
                if not dest.exists():
                    new_files.append(dest)
                    if not json_output:
                        subject = sanitize_single_line(row.get("subject", "(no subject)"))
                        click.echo(
                            f"[dry-run] candidate from {agent_name}: {subject}  ({filename})"
                        )
            continue

        try:
            fetched, had_failure, was_unreachable = _fetch_from_agent(
                agent_name,
                agent_cfg,
                self_name=self_name,
                mailboxes=remote_mailboxes,
                all_mailboxes=all_mailboxes,
            )
        except (OSError, ValueError) as e:
            # One peer's malformed data must not stop the others being polled.
            click.echo(f"Warning: pull from {agent_name} failed: {e}", err=True)
            failed_agents.append(agent_name)
            continue
        new_files.extend(fetched)
        if was_unreachable:
            failed_agents.append(agent_name)
        else:
            agents_polled.append(agent_name)
            if had_failure:
                failed_agents.append(agent_name)

    n = len(new_files)

    if not json_output and not dry_run:
        if n == 0:
            click.echo("No new messages.")
        else:
            click.echo(f"{n} new message(s) fetched into inbox:")
            for f in new_files:
                meta = meta_of(f) or {}
                sender = sanitize_single_line(meta.get("from", "unknown"))
                subject = sanitize_single_line(meta.get("subject", "(no subject)"))
                ts = sanitize_single_line(meta.get("timestamp", ""))
                ts_part = f" [{ts}]" if ts else ""
                click.echo(f"  {sender}{ts_part}: {subject}  ({f.name})")

    if notify_cmd and n > 0 and not dry_run:
        subjects = "; ".join(
            sanitize_single_line((meta_of(f) or {}).get("subject", "(no subject)"))
            for f in new_files
        )
        env = os.environ.copy()
        env["NEW_COUNT"] = str(n)
        env["SUMMARY"] = f"{n} new message(s): {subjects}"
        try:
            subprocess.run(shlex.split(notify_cmd), env=env, timeout=10, check=True)
        except (
            OSError,
            ValueError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
        ) as e:
            click.echo(f"Warning: --notify-cmd failed: {e}", err=True)

    if json_output:
        payload = {
            "new_count": n,
            "recipient": self_name,
            "files": [f.name for f in new_files],
            "agents_polled": agents_polled,
            "failed_agents": failed_agents,
        }
        if dry_run:
            payload["binding_verified"] = False
        click.echo(json.dumps(payload))


@agent.command()
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to inspect.")
@click.option("--all-mailboxes", is_flag=True, help="Scan default plus every named mailbox.")
def status(mailbox: str, all_mailboxes: bool) -> None:
    """Show messaging status (self, registry, inbox/outbox/pending counts)."""
    agents = _load_agents()
    mailboxes = _selected_mailboxes(mailbox, all_mailboxes)
    inbox_count = 0
    outbox_count = 0
    for mailbox_name in mailboxes:
        transport = _transport(mailbox=mailbox_name)
        inbox_count += len(transport.list_inbox("inbox"))
        outbox_count += len(transport.list_inbox("outbox"))
    window = _reply_window_days()
    pend, stale = _partition_pending_for_mailboxes(
        mailboxes,
        self_name=_self_name(),
        window=window,
        agents=agents,
    )
    host = current_host()
    click.echo(f"Agent:    {_self_name()}{f'@{host}' if host else ''}")
    click.echo(f"Registry: {', '.join(agents) or '(none)'}")
    click.echo(f"Mailbox:  {mailboxes[0] if len(mailboxes) == 1 else ', '.join(mailboxes)}")
    click.echo(f"Inbox:    {inbox_count}")
    click.echo(f"Outbox:   {outbox_count}")
    click.echo(f"Pending:  {len(pend)}")
    if stale:
        click.echo(f"Stale:    {len(stale)} (unreplied, aged out of reply window)")


@agent.command()
@click.option(
    "--to",
    "to_recipient",
    default=None,
    help="Watch for messages addressed to this recipient (default: self).",
)
@click.option(
    "--from",
    "from_agents",
    default=None,
    help=(
        "Comma-separated list of agents to watch, each with all its machines unless given "
        "as NAME@HOST (default: all SSH-reachable agents; "
        "with --thread, the watched message's recipient when it is in the local outbox)."
    ),
)
@click.option(
    "--interval",
    default=45,
    show_default=True,
    type=int,
    help="Poll interval in seconds.",
)
@click.option("--once", is_flag=True, help="Exit after the first new message.")
@click.option(
    "--pull",
    "do_pull",
    is_flag=True,
    help="Invoke 'gptmail agent pull' after each hit to fetch the message locally.",
)
@click.option(
    "--mailbox",
    default=None,
    help="Mailbox to watch (default: watched message's mailbox, otherwise default).",
)
@click.option("--all-mailboxes", is_flag=True, help="Watch across all mailboxes.")
@click.option(
    "--thread",
    "--in-reply-to",
    "thread",
    default=None,
    metavar="MESSAGE_ID",
    help=(
        "Only fire on replies whose in_reply_to chain reaches MESSAGE_ID (a direct "
        "reply or a reply to a reply). Prints each matching reply's ID on stdout."
    ),
)
@click.option(
    "--timeout",
    "timeout",
    default=None,
    metavar="DURATION",
    help=f"Give up after DURATION (e.g. 90s, 30m, 2h) and exit {WATCH_TIMEOUT_EXIT}.",
)
def watch(
    to_recipient: str | None,
    from_agents: str | None,
    interval: int,
    once: bool,
    do_pull: bool,
    mailbox: str | None,
    all_mailboxes: bool,
    thread: str | None,
    timeout: str | None,
) -> None:
    """Watch agents' outboxes for new messages (streaming reply monitor).

    Baselines each watched agent's outbox count of messages addressed to --to,
    then polls via SSH every --interval seconds. Emits one line per new message
    so it composes with Claude Code's Monitor tool, launchd/systemd units, or a
    plain terminal.

    With --thread, only replies in that message's thread count, and a reply
    that already exists fires immediately (no baseline). The local inbox is
    checked too, so replies pushed straight to us are seen without SSH.

    \b
    Example — watch all agents for new messages to you (the default):
        gptmail agent watch
    Example — watch a subset of agents, exit on first reply:
        gptmail agent watch --from peer1,peer2 --once
    Example — wait up to 2h for the reply to a message you sent:
        gptmail agent watch --thread MESSAGE_ID --once --pull --timeout 2h
    """
    timeout_seconds = _parse_duration(timeout)
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    wall_deadline = None if timeout_seconds is None else time.time() + timeout_seconds
    agents = _load_agents()
    recipient = (to_recipient or _self_name()).lower()

    thread_target: str | None = None
    if thread:
        thread_target = _thread_key(thread)
        root = _find_thread_root(thread)
        if root is None:
            click.echo(
                f"Note: {thread} not found locally; matching against watched agents only.",
                err=True,
            )
        else:
            root_mailbox, root_meta = root
            thread_target = _thread_key(root_meta.get("message_id") or thread)
            if mailbox is None and not all_mailboxes:
                mailbox = root_mailbox
            root_to = root_meta.get("to")
            if (
                from_agents is None
                and isinstance(root_to, str)
                and str(root_meta.get("from", "")).lower() == recipient
            ):
                from_agents = entry_key(agents, root_to.lower(), root_meta.get("to_host"))

    if mailbox is None:
        mailbox = "default"

    # Build the set of agents to watch.
    names: list[str] = []
    if from_agents:
        names = [a.strip().lower() for a in from_agents.split(",") if a.strip()]
        watch_agents = {}
        for name in names:
            entries = named_entries(agents, name, recipient)
            if not entries:
                click.echo(f"Warning: unknown agent '{name}' in --from, skipping.", err=True)
            watch_agents.update(entries)
    else:
        watch_agents = peer_entries(agents, recipient)

    # Exclude pull-only agents (no inbound SSH), receive-only peers (no shell to
    # read their outbox) and incompletely configured agents (no SSH).
    skipped = [
        name
        for name, cfg in watch_agents.items()
        if cfg.get("delivery") in ("pull-only", "receive-only")
        or not all(cfg.get(k) for k in ("ssh", "workspace"))
    ]
    ssh_agents = {k: v for k, v in watch_agents.items() if k not in skipped}
    if skipped:
        click.echo(f"Note: skipping non-SSH agents: {', '.join(skipped)}", err=True)

    # Thread mode scans local replies immediately; ordinary watches baseline
    # the inbox for new pushes from receive-only peers. Neither needs a shell
    # on those peers. Candidate metadata still filters by recipient below.
    watch_local_inbox = thread_target is not None or any(
        cfg.get("delivery") == "receive-only" for cfg in watch_agents.values()
    )
    if not ssh_agents and not watch_local_inbox:
        click.echo("No SSH-reachable agents to watch.", err=True)
        sys.exit(1)

    mailboxes = _selected_mailboxes(mailbox, all_mailboxes)
    pull_cmd = [sys.executable, "-m", "gptmail", "agent", "pull", "--as", recipient]
    pull_cmd += ["--all-mailboxes"] if all_mailboxes else ["--mailbox", mailboxes[0]]

    target_desc = f"replies to {thread} for {recipient}" if thread else f"messages to {recipient}"
    click.echo(
        f"Watching {len(ssh_agents)} agent(s) for {target_desc} (interval: {interval}s)...",
        err=True,
    )

    def _budget(limit: float, *, check_local: bool = False) -> float:
        """Check the shared deadline, and cap the next blocking operation."""
        if deadline is None:
            return limit
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # A push may arrive while SSH or sleep consumes the remaining budget.
            # Only local files delivered before expiry can satisfy this final scan;
            # late remote rows and pulls must still fail the monotonic deadline.
            if check_local and watch_local_inbox:
                found = (
                    _check_thread({}, delivered_before=wall_deadline)
                    if thread_target is not None
                    else _check_local_pushes(delivered_before=wall_deadline)
                )
                if found:
                    sys.exit(0)
            click.echo(f"Timed out after {timeout} waiting for {target_desc}.", err=True)
            sys.exit(WATCH_TIMEOUT_EXIT)
        return min(limit, remaining)

    def _poll(agent_name: str, agent_cfg: dict[str, str]) -> list[dict] | None:
        budget = _budget(20, check_local=True)
        rows = _remote_pending_rows(
            agent_name,
            agent_cfg,
            recipient=recipient,
            mailboxes=mailboxes,
            all_mailboxes=all_mailboxes,
            **({"timeout": budget} if deadline is not None else {}),
        )
        _budget(20, check_local=True)  # Reject late rows, but retain timely pushes.
        return None if rows is None else [row for row in rows if for_this_host(row, recipient)]

    def _watched_key(meta: dict) -> str:
        """The watched registry key a local message came from: per host, else plain."""
        name = str(meta.get("from", "")).lower()
        key = entry_key(agents, name, meta.get("from_host"))
        return key if key in watch_agents else name

    def _reports_by_push(sender: str) -> bool:
        """Whether only the local inbox shows this sender's mail. A push that names no
        listed machine counts for the plain name if one of its machines pushes."""
        if sender in watch_agents:
            return sender not in ssh_agents
        return (not names or sender in names) and any(
            base_name(key) == sender and cfg.get("delivery") == "receive-only"
            for key, cfg in watch_agents.items()
        )

    reported: set[str] = set()
    local_baseline: set[str] = set()

    def _check_local_pushes(*, delivered_before: float | None = None) -> bool:
        """Report arrivals after the ordinary watch's local baseline."""
        _, messages = _local_thread_messages(mailboxes)
        for key, meta, path in messages:
            if delivered_before is not None:
                try:
                    if local_delivery_time(path) > delivered_before:
                        continue
                except FileNotFoundError:
                    continue
            if key in local_baseline:
                continue
            local_baseline.add(key)
            sender = _watched_key(meta)
            # SSH-polled peers are reported by their remote baseline below,
            # even if they also SCP-push a local copy during migration.
            if not _reports_by_push(sender) or not _addressed_to(meta, recipient):
                continue
            subject = sanitize_single_line(meta.get("subject", ""))
            click.echo(f"NEW message from {sender}: {subject} ({path.name})")
            if once:
                return True
        return False

    def _check_thread(
        remote: dict[str, list[dict]], *, delivered_before: float | None = None
    ) -> bool:
        """Report new thread replies; returns True when --once should exit."""
        assert thread_target is not None
        known_mailboxes = _known_mailboxes()
        local_inboxes = {
            _mailbox_root(name) / "inbox"
            for name in (known_mailboxes if all_mailboxes else mailboxes)
        }
        parents, inbox_messages = (
            _local_thread_messages(known_mailboxes) if watch_local_inbox else ({}, [])
        )
        session_sends = _session_send_keys(known_mailboxes) if watch_local_inbox else set()

        def _answers_session_send(meta: dict) -> bool:
            return any(normalize_message_id(key) in session_sends for key in _parent_keys(meta))

        candidates: list[tuple[str, dict, str, bool]] = []
        for key, meta, path in inbox_messages:
            if delivered_before is not None:
                try:
                    # Metadata rewrites retain receiver-stamped delivery mtime.
                    if local_delivery_time(path) > delivered_before:
                        continue
                except FileNotFoundError:
                    continue  # A concurrent consumer moved the inbox file.
            sender = _watched_key(meta)
            if (
                path.parent in local_inboxes
                and not meta.get("receipt_for")
                and (from_agents is None or sender in watch_agents or base_name(sender) in names)
                and _addressed_to(meta, recipient)
                and (not meta.get("to_host") or for_this_host(meta, recipient))
                and (
                    _answers_session_send(meta)
                    if is_own_message(meta, recipient)
                    else for_this_host(meta, recipient)
                )
            ):
                candidates.append((key, meta, sender, True))
        for agent_name, rows in remote.items():
            for row in rows:
                if not row.get("file") or row.get("receipt_for"):
                    continue
                if is_own_message(row, recipient) and not _answers_session_send(row):
                    continue  # As in the local inbox: mail to ourselves is no answer.
                key = _thread_key(row["file"])
                if sanitize_single_line(key) != key:
                    continue  # Printed below as a reply ID; a real one is a plain filename.
                parents.setdefault(key, _parent_keys(row))
                parents.setdefault(normalize_message_id(key), _parent_keys(row))
                candidates.append((key, row, agent_name, False))
        for key, meta, sender, is_local in candidates:
            if delivered_before is None:
                _budget(60, check_local=True)
            # Local publication names differ from remote outbox names. Keep the
            # local handle for output/pulls, but deduplicate on logical identity.
            report_key = _thread_key(meta.get("message_id") or key)
            if report_key in reported or report_key == thread_target:
                continue
            if not _reaches_thread(key, thread_target, parents):
                continue
            if do_pull and not is_local:
                try:
                    destination = _pull_destination(meta, fallback_mailbox=mailboxes[0])
                except click.BadParameter as e:
                    click.echo(f"Warning: refusing invalid reply destination: {e}", err=True)
                    continue
                if destination is None:
                    click.echo("Warning: refusing unsafe reply filename.", err=True)
                    continue
                try:
                    # Reuse pull's safe atomic delivery, but never scan unrelated peers.
                    sender_pull_cmd = pull_cmd + ["--from", sender]
                    subprocess.run(
                        sender_pull_cmd,
                        check=False,
                        timeout=_budget(60),
                        stdout=sys.stderr,
                    )
                except (OSError, subprocess.TimeoutExpired) as e:
                    click.echo(f"Warning: --pull failed: {e}", err=True)
                # pull tolerates partial failures; its exit status does not prove
                # this reply arrived. Leave it unreported so the next poll retries.
                if not destination.is_file():
                    click.echo(f"Warning: reply not fetched yet: {destination.name}", err=True)
                    continue
            if delivered_before is None:
                _budget(60, check_local=True)  # Only timely local delivery survives expiry.
            reported.add(report_key)
            now_str = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
            filename = f"{key}.md"
            sender = sanitize_single_line(sender)
            subject = sanitize_single_line(meta.get("subject", "(no subject)"))
            click.echo(f"{now_str} reply from {sender}: {subject} ({filename})", err=True)
            click.echo(filename)
            if once:
                return True
        return False

    # Push delivery is authoritative already; don't let an offline peer hide it.
    if thread_target is not None and _check_thread({}):
        return

    if watch_local_inbox and thread_target is None:
        _, messages = _local_thread_messages(mailboxes)
        local_baseline.update(key for key, _, _ in messages)

    # Baseline: None = not yet successfully probed; set[str] = known filenames.
    baselines: dict[str, set[str] | None] = {}
    first_rows: dict[str, list[dict]] = {}
    for agent_name, agent_cfg in ssh_agents.items():
        rows = _poll(agent_name, agent_cfg)
        if rows is None:
            click.echo(f"Warning: {agent_name} unreachable at baseline; will retry.", err=True)
            baselines[agent_name] = None
        else:
            first_rows[agent_name] = rows
            baselines[agent_name] = {str(row.get("file", "")) for row in rows if row.get("file")}
        # Match accumulated rows before another peer can consume the deadline.
        if thread_target is not None and _check_thread(first_rows):
            return

    try:
        while True:
            time.sleep(_budget(interval, check_local=True))
            _budget(interval, check_local=True)
            if thread_target is not None:
                if _check_thread({}):
                    return
                polled: dict[str, list[dict]] = {}
                for agent_name, agent_cfg in ssh_agents.items():
                    rows = _poll(agent_name, agent_cfg)
                    if rows is not None:
                        polled[agent_name] = rows
                    if _check_thread(polled):
                        return
                continue
            if watch_local_inbox and _check_local_pushes():
                return
            for agent_name, agent_cfg in ssh_agents.items():
                rows = _poll(agent_name, agent_cfg)
                if rows is None:
                    continue  # unreachable — skip and retry next poll
                current = {str(row.get("file", "")) for row in rows if row.get("file")}
                known = baselines.get(agent_name)
                if known is None:
                    # First successful probe after a failed baseline: set baseline, no event.
                    baselines[agent_name] = current
                    continue
                new_rows = [row for row in rows if str(row.get("file", "")) not in known]
                if not new_rows:
                    continue
                now_str = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
                old_count = len(known)
                new_count = len(current)
                for row in new_rows:
                    _budget(60)
                    subject = sanitize_single_line(row.get("subject", "(no subject)"))
                    filename = sanitize_single_line(row.get("file", ""))
                    click.echo(
                        f"{now_str} NEW reply from {agent_name} "
                        f"({old_count} -> {new_count}): {subject} ({filename})"
                    )
                baselines[agent_name] = current
                if do_pull:
                    try:
                        subprocess.run(pull_cmd, check=False, timeout=_budget(60))
                    except (OSError, subprocess.TimeoutExpired) as e:
                        click.echo(f"Warning: --pull failed: {e}", err=True)
                _budget(60)
                if once:
                    return
    except KeyboardInterrupt:
        click.echo("\nWatch stopped.", err=True)


attach_answer_command(agent)
attach_session_commands(
    agent,
    get_messages_dir=lambda: _messages_dir(),
    get_self_name=lambda: _self_name(),
    parse_duration=_parse_duration,
    timeout_exit=WATCH_TIMEOUT_EXIT,
)


if __name__ == "__main__":
    agent()
