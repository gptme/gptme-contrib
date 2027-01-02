"""``aw-watcher-agent`` CLI: emit AI-assistant session activity to a local aw-server.

Subcommands:
    ensure-bucket   Create the session bucket if missing.
    emit-start      Record the start of an AI session (zero-duration placeholder).
    emit-end        Replace the placeholder with one event carrying duration + outcome.

Designed to be called from harness lifecycle hooks (e.g. Claude Code
SessionStart/SessionEnd). Failures are non-fatal by default (``--strict`` to opt in)
so a watcher problem never breaks the agent session it observes.
"""

from __future__ import annotations

import argparse
import http.client
import socket
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

from .client import AWClient, AWClientError, AWConnectionError, Event, utc_now_iso
from . import __version__, core


# Errors a watcher run may hit that must not break the observed session.
# ``http.client.HTTPException`` (BadStatusLine, InvalidURL, IncompleteRead) is
# not wrapped by urllib, so it needs naming next to ``OSError``.
_NON_FATAL = (AWClientError, OSError, ValueError, sqlite3.Error, http.client.HTTPException)


def _hostname(explicit: str | None) -> str:
    return explicit or socket.gethostname()


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _add_session_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--harness", help="gptme / claude-code / codex")
    p.add_argument("--model", help="resolved model id, e.g. claude-opus-4-7")
    p.add_argument("--category", help="session category if known")
    p.add_argument("--session-id", dest="session_id", help="harness session hash")
    p.add_argument("--trigger", help="autonomous / interactive / timer")
    p.add_argument("--workspace", help="workspace / agent name")
    p.add_argument("--hostname", help="override hostname (default: socket.gethostname())")
    p.add_argument("--server", default=core_default_server(), help="aw-server base URL")


def core_default_server() -> str:
    from .client import DEFAULT_SERVER

    return DEFAULT_SERVER


def cmd_ensure_bucket(args: argparse.Namespace) -> int:
    client = AWClient(args.server)
    host = _hostname(args.hostname)
    bid = core.bucket_id(host)
    created = client.ensure_bucket(bid, core.BUCKET_TYPE, core.CLIENT_NAME, host)
    print(f"bucket {bid}: {'created' if created else 'already exists'}")
    return 0


def cmd_emit_start(args: argparse.Namespace) -> int:
    client = AWClient(args.server)
    host = _hostname(args.hostname)
    bid = core.bucket_id(host)
    client.ensure_bucket(bid, core.BUCKET_TYPE, core.CLIENT_NAME, host)

    start = utc_now_iso()
    data = core.session_data(vars(args))
    event = Event(timestamp=start, duration=0.0, data=data)
    # Use heartbeat, not POST /events: aw-server's events endpoint returns null,
    # but heartbeat returns the created event (with id) so emit-end can delete
    # this placeholder and leave a single clean block.
    event_id = client.heartbeat(bid, event, pulsetime=0.0)

    sid = args.session_id or start
    core.write_state(sid, {"bucket_id": bid, "event_id": event_id, "start": start, "data": data})
    print(f"session start emitted: {bid} event_id={event_id} session_id={sid}")
    return 0


def cmd_emit_end(args: argparse.Namespace) -> int:
    client = AWClient(args.server)
    host = _hostname(args.hostname)
    bid = core.bucket_id(host)
    client.ensure_bucket(bid, core.BUCKET_TYPE, core.CLIENT_NAME, host)

    sid = args.session_id or ""
    state = core.read_state(sid) if sid else None
    end = utc_now_iso()

    if state and state.get("start"):
        start = state["start"]
        duration = (_parse_iso(end) - _parse_iso(start)).total_seconds()
    else:
        # No recorded start (crash / hook gap): fall back to provided duration.
        # The block ends now, so it starts `duration` seconds earlier.
        duration = float(args.duration or 0.0)
        start = (_parse_iso(end) - timedelta(seconds=max(duration, 0.0))).isoformat()

    # Merge saved start metadata with any fields supplied at emit-end time.
    # CLI args at emit-end take precedence (allows corrections), outcome appended.
    saved_data: dict[str, str] = (state.get("data") or {}) if state else {}
    cli_overrides = core.session_data(vars(args))
    merged = {**saved_data, **cli_overrides}
    if args.outcome:
        merged["outcome"] = str(args.outcome)
    data = merged
    event = Event(timestamp=start, duration=max(duration, 0.0), data=data)
    # pulsetime=0 forces a fresh event (the outcome field differs from any prior
    # block anyway); heartbeat returns the id for logging where POST does not.
    event_id = client.heartbeat(bid, event, pulsetime=0.0)
    # Drop the zero-duration placeholder only once the final event is stored, so
    # a failed final post leaves the session marked. When the data is unchanged
    # the heartbeat merges into the placeholder itself; keep that event.
    placeholder = state.get("event_id") if state else None
    if placeholder is not None and placeholder != event_id:
        placeholder_bucket = state.get("bucket_id", bid) if state else bid
        if not client.delete_event(placeholder_bucket, placeholder):
            print(
                f"warning: failed to delete placeholder event {placeholder} "
                f"from {placeholder_bucket} — timeline may contain duplicate block",
                file=sys.stderr,
            )
    if sid:
        core.clear_state(sid)
    print(
        f"session end emitted: {bid} event_id={event_id} "
        f"duration={duration:.1f}s outcome={args.outcome}"
    )
    return 0


def cmd_emit_activity(args: argparse.Namespace) -> int:
    client = AWClient(args.server)
    host = _hostname(args.hostname)
    bid = core.activity_bucket_id(host)
    client.ensure_bucket(bid, core.ACTIVITY_BUCKET_TYPE, core.CLIENT_NAME, host)

    duration_ms = max(int(args.duration_ms or 0), 0)
    duration_s = duration_ms / 1000.0
    start = datetime.now(timezone.utc) - timedelta(milliseconds=duration_ms)
    event = Event(
        timestamp=start.isoformat(),
        duration=duration_s,
        data=core.activity_data(vars(args)),
    )
    event_id = client.heartbeat(bid, event, pulsetime=float(args.pulsetime))
    print(f"activity emitted: {bid} event_id={event_id} tool={args.tool} duration_ms={duration_ms}")
    return 0


def cmd_tail_codex(args: argparse.Namespace) -> int:
    from pathlib import Path

    from . import tailer

    client = AWClient(args.server)
    host = _hostname(args.hostname)

    bid = core.activity_bucket_id(host)
    sessions = tailer.default_sessions_dir()
    with tailer.scan_lock(sessions) as acquired:
        if not acquired:
            print("another tail-codex is running, skipping this one", file=sys.stderr)
            # The running scan does the work of a second scan, but not of a named file.
            return int(bool(args.file) and args.strict)
        if args.file:
            path = Path(args.file)
            count = tailer.emit_file(client, host, path, pulsetime=args.pulsetime)
            print(f"codex activity emitted: {bid} events={count} file={path.name}")
            return 0
        files = tailer.begin_scan(sessions)
        if not files:
            print("no new Codex rollout transcripts found", file=sys.stderr)
            return 0
        total = 0
        failed: list[Path] = []
        for path in files:
            try:
                total += tailer.emit_file(client, host, path, pulsetime=args.pulsetime)
            except AWConnectionError:
                raise
            except _NON_FATAL as exc:
                failed.append(path)
                print(f"aw-watcher-agent: {path}: {exc}", file=sys.stderr)
        tailer.finish_scan(sessions, failed)
    print(f"codex activity emitted: {bid} events={total} transcripts={len(files)}")
    return int(bool(failed) and args.strict)


def cmd_tail_claude_code(args: argparse.Namespace) -> int:
    from . import cc_tailer

    client = AWClient(args.server)
    host = _hostname(args.hostname)
    if args.file:
        return _tail_claude_code(args, client, host)
    with cc_tailer.scan_lock(client, host) as acquired:
        if not acquired:
            print("another tail-claude-code scan is running, skipping this one", file=sys.stderr)
            return 0
        return _tail_claude_code(args, client, host)


def _tail_claude_code(args: argparse.Namespace, client: AWClient, host: str) -> int:
    from pathlib import Path

    from . import cc_tailer

    # A scanned transcript is named after its session, so its file stem is the
    # owner to filter copied rows by. An explicit --file has no such guarantee:
    # filtering it by name would drop every row of a renamed or copied file.
    explicit = Path(args.file) if args.file else None
    files = [explicit] if explicit else cc_tailer.scan_order(client, host, cc_tailer.transcripts())
    if not files:
        print("no Claude Code transcripts found", file=sys.stderr)
        return 0
    total = 0
    failed = False
    claimed: set[str] | None = None if explicit else set()
    for path in files:
        owner = None if explicit else path.stem
        try:
            total += cc_tailer.emit_file(
                client, host, path, gap_s=args.gap, owner=owner, claimed=claimed
            )
        except AWConnectionError:
            raise
        except _NON_FATAL as exc:
            failed = True
            print(f"aw-watcher-agent: {path}: {exc}", file=sys.stderr)
    print(
        f"claude-code sessions emitted: {core.bucket_id(host)} "
        f"events={total} transcripts={len(files)}"
    )
    return int(failed and args.strict)


def _checked_span(value: float, unit: str) -> None:
    """Reject a span that cannot be subtracted from now (inf, nan, huge)."""
    try:
        datetime.now(timezone.utc) - timedelta(**{unit: max(value, 0)})
    except (OverflowError, ValueError):
        raise argparse.ArgumentTypeError(f"duration out of range: {value!r}") from None


def _duration_seconds(text: str) -> float:
    value = float(text)
    _checked_span(value, "seconds")
    return value


def _duration_ms(text: str) -> int:
    value = int(text)
    _checked_span(value, "milliseconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aw-watcher-agent", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--strict", action="store_true", help="exit non-zero on errors")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ensure = sub.add_parser("ensure-bucket", help="create the session bucket")
    p_ensure.add_argument("--hostname")
    p_ensure.add_argument("--server", default=core_default_server())
    p_ensure.set_defaults(func=cmd_ensure_bucket)

    p_start = sub.add_parser("emit-start", help="record session start")
    _add_session_args(p_start)
    p_start.set_defaults(func=cmd_emit_start)

    p_end = sub.add_parser("emit-end", help="record session end with outcome")
    _add_session_args(p_end)
    p_end.add_argument("--outcome", help="productive / blocked / noop")
    p_end.add_argument(
        "--duration", type=_duration_seconds, help="fallback duration (s) if no start state"
    )
    p_end.set_defaults(func=cmd_emit_end)

    p_activity = sub.add_parser("emit-activity", help="record one tool activity heartbeat")
    _add_session_args(p_activity)
    p_activity.add_argument("--tool", required=True, help="tool name, e.g. shell")
    p_activity.add_argument(
        "--status",
        default="success",
        help="coarse tool status, e.g. success / error / completed",
    )
    p_activity.add_argument(
        "--duration-ms",
        dest="duration_ms",
        type=_duration_ms,
        default=0,
        help="tool duration in milliseconds",
    )
    p_activity.add_argument(
        "--pulsetime",
        type=float,
        default=5.0,
        help="heartbeat merge window in seconds (default: 5.0)",
    )
    p_activity.set_defaults(func=cmd_emit_activity)

    p_tail = sub.add_parser(
        "tail-codex", help="emit per-tool activity from a Codex rollout transcript"
    )
    p_tail.add_argument(
        "--file",
        help="rollout JSONL to process (default: those under ~/.codex/sessions written "
        "since the last run; the latest on the first run)",
    )
    p_tail.add_argument(
        "--pulsetime",
        type=float,
        default=5.0,
        help="heartbeat merge window in seconds (default: 5.0)",
    )
    p_tail.add_argument("--hostname")
    p_tail.add_argument("--server", default=core_default_server())
    p_tail.set_defaults(func=cmd_tail_codex)

    p_cc = sub.add_parser(
        "tail-claude-code",
        help="emit session working blocks from Claude Code transcripts (no hooks needed)",
    )
    p_cc.add_argument(
        "--file", help="transcript JSONL to process (default: all under ~/.claude/projects)"
    )
    p_cc.add_argument(
        "--gap",
        type=float,
        default=15 * 60,
        help="idle gap in seconds that splits a session into blocks (default: 900)",
    )
    p_cc.add_argument("--hostname")
    p_cc.add_argument("--server", default=core_default_server())
    p_cc.set_defaults(func=cmd_tail_claude_code)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except AWConnectionError as exc:
        print(
            f"aw-watcher-agent: cannot connect to {args.server}: {exc}. "
            "Start ActivityWatch or check --server, then retry.",
            file=sys.stderr,
        )
        return int(args.strict)
    except _NON_FATAL as exc:
        msg = f"aw-watcher-agent: {exc}"
        if args.strict:
            print(msg, file=sys.stderr)
            return 1
        # Non-fatal by default: observing a session must never break it.
        print(f"{msg} (ignored; use --strict to fail)", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
