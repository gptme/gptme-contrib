"""``gptmail agent sessions`` and ``gptmail agent inbox-watch`` (gptme/gptme-contrib#2796, PR 1).

Host-local only: the registry lives under this agent's ``messages/sessions/``,
and ``inbox-watch`` reads this machine's inbox after a message has arrived by
any transport (push, pull, receive-only). Cross-host addressing and receipts
are later PRs.

Kept out of ``agent_cli`` (already large); commands are attached to the
``agent`` group by :func:`register_commands`. Helpers are imported lazily from
``agent_cli`` to avoid a circular import.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone

import click

from gptmail.sessions import (
    Session,
    SessionError,
    SessionRegistry,
    frame_peer_message,
    normalize_session_name,
    routed_to,
)

SESSION_GONE_EXIT = 3


def _registry() -> SessionRegistry:
    from gptmail import agent_cli

    return SessionRegistry(agent_cli._messages_dir())


def _split_csv(value: str | None) -> list[str]:
    return [v.strip().lower() for v in (value or "").split(",") if v.strip()]


def _session_name(value: str) -> str:
    try:
        return normalize_session_name(value)
    except SessionError as e:
        raise click.BadParameter(str(e), param_hint="NAME")


@click.group(name="sessions", invoke_without_command=True)
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
@click.pass_context
def sessions(ctx: click.Context, json_output: bool) -> None:
    """List live sessions of this agent on this machine (dead pids are pruned).

    \b
    Register from a harness start hook, unregister from its end hook:
        gptmail agent sessions register worker --pid "$PPID" --harness claude-code
        gptmail agent sessions unregister worker --pid "$PPID"
    """
    if ctx.invoked_subcommand is not None:
        return
    live = _registry().live()
    if json_output:
        click.echo(json.dumps([vars(s) for s in live], indent=2))
        return
    if not live:
        click.echo("No live sessions registered.")
        return
    for s in live:
        flags = []
        if s.front_desk:
            flags.append("front-desk")
        if s.allowed_senders:
            flags.append(f"from: {','.join(s.allowed_senders)}")
        if s.refs:
            flags.append(f"refs: {','.join(s.refs)}")
        extra = f" [{'; '.join(flags)}]" if flags else ""
        click.echo(
            f"{s.name}  pid={s.pid} harness={s.harness or '-'} started={s.started} "
            f"cwd={s.cwd or '-'}{extra}"
        )


@sessions.command(name="register")
@click.argument("name")
@click.option(
    "--pid",
    type=int,
    default=None,
    help="Pid whose lifetime bounds the registration (default: this command's parent).",
)
@click.option("--harness", default="", help="Harness name, e.g. claude-code, gptme, codex.")
@click.option("--session-id", default="", help="Harness session id (informational).")
@click.option("--front-desk", is_flag=True, help="Take host-addressed mail with no session.")
@click.option(
    "--allowed-senders",
    default=None,
    help="Comma-separated agents whose mail this session is shown (default: any).",
)
@click.option("--ref", "refs", multiple=True, help="Work ref, e.g. owner/repo#123 (repeatable).")
def register_cmd(
    name: str,
    pid: int | None,
    harness: str,
    session_id: str,
    front_desk: bool,
    allowed_senders: str | None,
    refs: tuple[str, ...],
) -> None:
    """Register NAME as a live session of this agent on this machine."""
    from gptmail import agent_cli

    session = Session(
        name=_session_name(name),
        agent=agent_cli._self_name(),
        pid=pid if pid is not None else os.getppid(),
        harness=harness,
        session_id=session_id,
        cwd=os.getcwd(),
        front_desk=front_desk,
        allowed_senders=_split_csv(allowed_senders),
        refs=list(refs),
    )
    try:
        _registry().register(session)
    except SessionError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    click.echo(f"Registered session {session.name} (pid {session.pid}).")


@sessions.command(name="unregister")
@click.argument("name")
@click.option("--pid", type=int, default=None, help="Only remove if this pid holds the name.")
def unregister_cmd(name: str, pid: int | None) -> None:
    """Remove NAME's registration."""
    removed = _registry().unregister(_session_name(name), pid=pid)
    click.echo(f"Unregistered {name}." if removed else f"No registration for {name} removed.")


def _delivered_after(path, started: str) -> bool:
    from gptmail.transport.agent import local_delivery_time

    try:
        since = datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return local_delivery_time(path) >= since.timestamp()
    except (OSError, ValueError):
        return False


def _scan(
    registry: SessionRegistry,
    session: Session,
    mailboxes: list[str],
    *,
    include_unrouted: bool,
) -> list[tuple[str, dict, object]]:
    """Unseen inbox messages for ``session``; marks skipped senders seen."""
    from gptmail import agent_cli

    seen = registry.seen(session.name)
    self_name = agent_cli._self_name()
    hits: list[tuple[str, dict, object]] = []
    refused: list[str] = []
    for mailbox in mailboxes:
        inbox = agent_cli._mailbox_root(mailbox) / "inbox"
        if not inbox.is_dir():
            continue
        for path in sorted(inbox.glob("*.md")):
            key = f"{mailbox}/{path.name}"
            if key in seen:
                continue
            meta = agent_cli.meta_of(path)
            if not meta or not agent_cli._addressed_to(meta, self_name):
                continue
            if routed_to(meta, session.name):
                pass
            elif (
                include_unrouted
                and not meta.get("to_session")
                and _delivered_after(path, session.started)
            ):
                pass
            else:
                continue
            sender = str(meta.get("from", "")).lower()
            if not session.accepts(sender):
                click.echo(
                    f"Skipped {path.name}: sender {sender or '?'} not in allowed senders "
                    f"for session {session.name}.",
                    err=True,
                )
                refused.append(key)
                continue
            hits.append((key, meta, path))
    registry.mark_seen(session.name, refused)
    return hits


@click.command(name="inbox-watch")
@click.option("--session", "session_name", required=True, help="Registered session name.")
@click.option("--once", is_flag=True, help="Exit after the first batch of new messages.")
@click.option("--interval", default=2.0, show_default=True, type=float, help="Poll seconds.")
@click.option("--mailbox", default="default", show_default=True, help="Mailbox to watch.")
@click.option("--all-mailboxes", is_flag=True, help="Watch every mailbox.")
@click.option(
    "--include-unrouted",
    is_flag=True,
    help="Also surface agent-level mail (no to_session) delivered after the session started.",
)
@click.option(
    "--body", is_flag=True, help="Print each message body, framed as untrusted peer data."
)
@click.option(
    "--timeout",
    default=None,
    metavar="DURATION",
    help="Give up after DURATION (e.g. 90s, 30m) and exit 124.",
)
def inbox_watch(
    session_name: str,
    once: bool,
    interval: float,
    mailbox: str,
    all_mailboxes: bool,
    include_unrouted: bool,
    body: bool,
    timeout: str | None,
) -> None:
    """Wake a session when mail addressed to it lands in this machine's inbox.

    Matches inbox messages stamped ``to_session: NAME`` (``send --to-session``),
    from senders the registration allows. Each message is shown once per
    session (per-session seen markers, independent of the inbox read flag), so
    a session can re-arm ``--once`` without missing or repeating mail. Mail
    routed to NAME before the session registered is shown at the first watch.

    Exit codes: 0 message(s) shown, 124 timeout, 3 the session is no longer
    registered or its pid died (so a background watcher never outlives it).

    \b
    Claude Code: run as a background command and re-arm after each exit:
        gptmail agent inbox-watch --session worker --once --body
    """
    from gptmail import agent_cli
    from gptmail.transport.agent import split_frontmatter

    name = _session_name(session_name)
    registry = _registry()
    mailboxes = agent_cli._selected_mailboxes(mailbox, all_mailboxes)
    timeout_seconds = agent_cli._parse_duration(timeout)
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds

    while True:
        session = registry.get(name)
        if session is None:
            click.echo(f"Session {name} is not registered (or its pid exited).", err=True)
            sys.exit(SESSION_GONE_EXIT)
        hits = _scan(registry, session, mailboxes, include_unrouted=include_unrouted)
        for key, meta, path in hits:
            sender = str(meta.get("from", "?"))
            subject = str(meta.get("subject", "(no subject)"))
            click.echo(f"NEW message for {name} from {sender}: {subject} ({path.name})")
            if body:
                try:
                    text = split_frontmatter(path.read_text())[1]
                except OSError:
                    text = "(unreadable)"
                click.echo(frame_peer_message(meta, text, path.name))
        registry.mark_seen(name, [key for key, _, _ in hits])
        if hits and once:
            return
        sleep = interval
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                click.echo(f"Timed out after {timeout} waiting for mail to {name}.", err=True)
                sys.exit(agent_cli.WATCH_TIMEOUT_EXIT)
            sleep = min(sleep, remaining)
        try:
            time.sleep(sleep)
        except KeyboardInterrupt:
            click.echo("\nWatch stopped.", err=True)
            return


def register_commands(group: click.Group) -> None:
    group.add_command(sessions)
    group.add_command(inbox_watch)
