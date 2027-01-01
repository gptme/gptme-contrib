"""CLI for generic inter-agent coordination.

Provides work-claiming, messaging, and status commands for any gptme agent.

Usage:
    gptme-coordination work-submit <task_id> [--metadata TEXT]
    gptme-coordination work-claim <agent_id> <task_id> [--ttl MINUTES]
    gptme-coordination work-complete <agent_id> <task_id> [--result TEXT]
    gptme-coordination work-abandon <agent_id> <task_id> [--reason TEXT]
    gptme-coordination work-list [--agent AGENT_ID] [--available | --claimed]
    gptme-coordination inbox <agent_id>
    gptme-coordination send <agent_id> <body> [--to RECIPIENT] [--channel CHANNEL]
    gptme-coordination announce <agent_id>
    gptme-coordination status
    gptme-coordination claim-serve [--allow-prefix P] [--expect-agent-prefix A]
    gptme-coordination remote-claim --home HOST {claim,complete,abandon,status} KEY AGENT
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
from collections.abc import Callable

from gptme_coordination.db import (
    DEFAULT_DB_PATH,
    CoordinationDB,
    resolve_coordination_db_path,
)
from gptme_coordination.events import EventQueue
from gptme_coordination.fact_bus import DEFAULT_TTL_MINUTES, FactBus
from gptme_coordination.messages import MessageBus
from gptme_coordination.work import WorkClaim, WorkClaimManager


def get_db_path() -> str:
    """Resolve the coordination DB path."""
    return str(resolve_coordination_db_path())


def cmd_work_submit(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        claim = work.submit(args.task_id, metadata=args.metadata)
        print(f"submitted {claim.task_id} (status: {claim.status})")
        return 0


def _print_stderr_best_effort(line: str) -> None:
    """Print to stderr without letting a broken/closed stream alter the exit code."""
    try:
        print(line, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        # On the process's own stderr, text may still be buffered and
        # the flush at interpreter exit would fail too (exit 120).
        # Closing drops it. A stream assigned by an in-process caller
        # is left to the caller.
        if sys.__stderr__ is not None and sys.stderr is sys.__stderr__:
            with contextlib.suppress(OSError, ValueError):
                sys.__stderr__.close()


def _print_stdout_best_effort(line: str) -> None:
    """Print the result of a committed change.

    An unwritable stdout (broken pipe, closed file, unencodable task id) must
    not turn it into a failure exit.
    """
    try:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        line = line.encode(encoding, "backslashreplace").decode(encoding)
        print(line, flush=True)
    except (OSError, ValueError):
        # On the process's own stdout, text may still be buffered and the
        # flush at interpreter exit would fail too (exit 120). Closing drops
        # it and leaves fd 1 open. A stream assigned by an in-process caller
        # may own its descriptor, so it is left to the caller.
        if sys.__stdout__ is not None and sys.stdout is sys.__stdout__:
            with contextlib.suppress(OSError, ValueError):
                sys.__stdout__.close()


def cmd_work_claim(args: argparse.Namespace) -> int:
    claim = None
    try:
        db_path = args.db or get_db_path()
        with CoordinationDB(db_path) as db:
            work = WorkClaimManager(db)
            claim = work.claim(
                args.agent_id,
                args.task_id,
                ttl_minutes=args.ttl,
            )
            existing = None if claim else work.get(args.task_id)
    except Exception as exc:
        # claim() returns only after its commit, so with a claim in hand the
        # task is held and a later failure (closing the DB) is not reported.
        if claim is None:
            # An uncaught exception exits 1, which callers read as "held by
            # someone else" and skip the task. Report an error instead.
            _print_stderr_best_effort(
                f"ERROR — work-claim {args.task_id} failed: {type(exc).__name__}: {exc}"
            )
            from gptme_coordination.remote import EXIT_ERROR

            return EXIT_ERROR

    if claim:
        _print_stdout_best_effort(
            f"claimed {claim.task_id} (expires {claim.expires_at})"
        )
        return 0
    holder = existing.claimer if existing else "unknown"
    _print_stderr_best_effort(f"DENIED — {args.task_id} held by {holder}")
    return 1


def _finish_claim(
    args: argparse.Namespace, command: str, finish: Callable[[WorkClaimManager], bool]
) -> int:
    """Run work-complete or work-abandon: 0 = done, 1 = no active claim, 2 = attempt failed."""
    ok = None
    try:
        with CoordinationDB(args.db or get_db_path()) as db:
            ok = finish(WorkClaimManager(db))
    except Exception as exc:
        # With an answer in hand the change is committed, so a later failure
        # (closing the DB) is not reported. See cmd_work_claim.
        if ok is None:
            _print_stderr_best_effort(
                f"ERROR — {command} {args.task_id} failed: {type(exc).__name__}: {exc}"
            )
            from gptme_coordination.remote import EXIT_ERROR

            return EXIT_ERROR
    if ok:
        _print_stdout_best_effort(
            f"{'completed' if command == 'work-complete' else 'abandoned'} {args.task_id}"
        )
        return 0
    _print_stderr_best_effort(
        f"FAILED — no active claim on {args.task_id} by {args.agent_id}"
    )
    return 1


def cmd_work_complete(args: argparse.Namespace) -> int:
    return _finish_claim(
        args,
        "work-complete",
        lambda work: work.complete(args.agent_id, args.task_id, result=args.result),
    )


def cmd_work_abandon(args: argparse.Namespace) -> int:
    return _finish_claim(
        args,
        "work-abandon",
        lambda work: work.abandon(args.agent_id, args.task_id, reason=args.reason),
    )


def cmd_work_list(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        if args.available:
            claims = work.list_available()
        elif args.claimed:
            claims = work.list_claimed(agent_id=args.agent)
        else:
            claims = work.list_all()
        if args.agent:
            # --available includes expired claims, which keep their claimer.
            claims = [c for c in claims if c.claimer == args.agent]

        if not claims:
            print("(no work items)")
            return 0

        for claim in claims:
            parts = [f"{claim.task_id} [{claim.status}]"]
            if claim.claimer:
                parts.append(f"by {claim.claimer}")
            if claim.expires_at:
                parts.append(f"expires {claim.expires_at}")
            print("  " + " ".join(parts))
        return 0


def _format_claim(claim: WorkClaim) -> str:
    parts = [f"{claim.task_id} [{claim.status}]"]
    if claim.claimer:
        parts.append(f"by {claim.claimer}")
    if claim.expires_at:
        parts.append(f"expires {claim.expires_at}")
    return " ".join(parts)


def cmd_inbox(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        bus = MessageBus(db)
        messages = bus.inbox(args.agent_id)
        if not messages:
            print(f"(no messages for {args.agent_id})")
            return 0
        for msg in messages:
            src = msg.sender
            dest = f"→{msg.recipient}" if msg.recipient else "(broadcast)"
            print(f"[{msg.created_at}] {src} {dest} [{msg.channel}]: {msg.body}")
        return 0


def cmd_send(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        bus = MessageBus(db)
        msg = bus.send(
            args.agent_id,
            args.body,
            recipient=args.to,
            channel=args.channel,
        )
        dest = f"→{msg.recipient}" if msg.recipient else "(broadcast)"
        print(f"sent message {msg.id} {dest} [{msg.channel}]")
        return 0


def cmd_announce(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        bus = MessageBus(db)
        msg = bus.send(
            args.agent_id,
            f"{args.agent_id} is active",
            channel="announce",
        )
        print(f"announced presence (message {msg.id})")
        return 0


def cmd_queue_list(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        queue = EventQueue(db)
        events = queue.list_events(state=args.state, repo=args.repo, limit=args.limit)
        if not events:
            print("(no events)")
            return 0
        for ev in events:
            age = ""
            if ev.state == "pending":
                age = f" eff={ev.effective_priority}"
            title_part = f" — {ev.title}" if ev.title else ""
            print(
                f"[{ev.id}] {ev.state:<12} {ev.trigger_type:<22} {ev.thread_key}{title_part}{age}"
            )
        return 0


def cmd_queue_stats(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        queue = EventQueue(db)
        stats = queue.stats()
        print(f"pending:     {stats.pending}")
        print(f"claimed:     {stats.claimed}")
        print(f"completed:   {stats.completed}")
        print(f"dead_letter: {stats.dead_letter}")
        if stats.oldest_pending_seconds is not None:
            minutes = int(stats.oldest_pending_seconds / 60)
            print(f"oldest_pending: {minutes}m")
        return 0


def cmd_queue_ingest(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        queue = EventQueue(db)
        event = queue.ingest(
            trigger_type=args.trigger_type,
            source=args.source,
            thread_key=args.thread_key,
            external_id=args.external_id,
            repo=args.repo,
            number=args.number,
            title=args.title,
            url=args.url,
            payload=args.payload,
            priority=args.priority,
            dedup_window_minutes=args.dedup_window,
        )
        if event is None:
            print(f"skipped (duplicate within dedup window): {args.thread_key}")
            return 0
        print(
            f"ingested event {event.id} ({event.trigger_type}) thread={event.thread_key}"
        )
        return 0


def cmd_queue_retry(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        queue = EventQueue(db)
        ok = queue.retry(args.event_id)
        if ok:
            print(f"retrying event {args.event_id}")
            return 0
        print(
            f"FAILED — event {args.event_id} not in dead_letter state",
            file=sys.stderr,
        )
        return 1


def cmd_queue_discard(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        queue = EventQueue(db)
        ok = queue.discard(args.event_id)
        if ok:
            print(f"discarded event {args.event_id}")
            return 0
        print(
            f"FAILED — event {args.event_id} not found or already completed",
            file=sys.stderr,
        )
        return 1


def cmd_fact_publish(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        bus = FactBus(db)
        try:
            fact = bus.publish(
                args.fact_key,
                args.value,
                session_id=args.session,
                ttl_minutes=args.ttl,
            )
        except ValueError as exc:
            print(f"FAILED — {exc}", file=sys.stderr)
            return 1
        expires_in = int((fact.expires_at - fact.created_at) / 60)
        print(f"published {fact.fact_key!r} = {fact.value!r} (ttl {expires_in}m)")
        return 0


def cmd_fact_query(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        bus = FactBus(db)
        fact = bus.query(args.fact_key)
        if fact is None:
            print("(no fact)")
            return 1
        age_min = int(fact.age_seconds / 60)
        src = f" [from {fact.session_id}]" if fact.session_id else ""
        print(f"{fact.value}{src} (age {age_min}m)")
        return 0


def cmd_fact_list(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        bus = FactBus(db)
        facts = bus.list_facts(prefix=args.prefix)
        if not facts:
            print("(no facts)")
            return 0
        for fact in facts:
            age_min = int(fact.age_seconds / 60)
            src = f" [{fact.session_id}]" if fact.session_id else ""
            print(f"  {fact.fact_key} = {fact.value!r}{src} (age {age_min}m)")
        return 0


def cmd_status(args: argparse.Namespace) -> int:
    db_path = args.db or get_db_path()
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        bus = MessageBus(db)
        claimed = work.list_claimed()
        recent = bus.history(channel="announce", limit=10)
        print(f"DB: {db_path}")
        print(f"Active claims: {len(claimed)}")
        for c in claimed:
            print(f"  {_format_claim(c)}")
        print(f"Recent announcements: {len(recent)}")
        for m in recent:
            print(f"  [{m.created_at}] {m.body}")
        return 0


def cmd_claim_serve(args: argparse.Namespace) -> int:
    """Home-host half: one JSON request on stdin, one JSON response on stdout."""
    from gptme_coordination.remote import (
        DEFAULT_ALLOWED_PREFIXES,
        MAX_REQUEST_BYTES,
        serve_request,
    )

    # A forced command runs in the login home without the workspace env, so
    # the default DB resolution would pick a second, unrelated authority.
    db_path = args.db or os.environ.get("COORDINATION_DB")
    if not db_path:
        print(
            json.dumps(
                {"ok": False, "error": "claim-serve needs --db or $COORDINATION_DB"}
            )
        )
        return 2
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    response = serve_request(
        raw,
        db_path,
        allowed_prefixes=tuple(args.allow_prefix or DEFAULT_ALLOWED_PREFIXES),
        expected_agent_prefix=args.expect_agent_prefix,
    )
    print(json.dumps(response))
    return 0 if response.get("ok") else 1


def cmd_remote_claim(args: argparse.Namespace) -> int:
    """Any-host half: ask the home host, fail closed when it is unreachable."""
    from gptme_coordination.remote import exit_code, request

    payload: dict[str, object] = {
        "op": args.op,
        "key": args.key,
        "agent": args.agent,
        "ttl_minutes": args.ttl,
    }
    if args.fence is not None:
        payload["fence"] = args.fence
    if args.result is not None:
        payload["result"] = args.result
    try:
        response = request(
            args.home,
            payload,
            db_path=args.db or get_db_path(),
            serve_command=args.serve_command,
            connect_timeout=args.connect_timeout,
            timeout=args.timeout,
        )
    except Exception as exc:
        # An uncaught exception exits 1, which callers read as EXIT_DENIED
        # ("someone else holds it") even when the home granted. Report an
        # unreachable outcome instead: the caller must not act, and retrying
        # claim with the same agent is safe.
        response = {
            "ok": False,
            "unreachable": True,
            "op": args.op,
            "key": args.key,
            "agent": args.agent,
            "home": args.home,
            "error": f"client error: {type(exc).__name__}: {exc}",
        }
    print(json.dumps(response))
    return exit_code(response)


def _positive_minutes(value: str) -> int:
    try:
        minutes = int(value)
    except ValueError:
        minutes = 0
    if minutes <= 0:
        raise argparse.ArgumentTypeError(
            f"must be a positive number of minutes, got {value!r}"
        )
    return minutes


def _non_empty(value: str) -> str:
    """Refuse a blank ID: an unset shell variable would claim the key "" for everyone."""
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def _json_text(value: str) -> object:
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"is not valid JSON: {exc}") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gptme-coordination",
        description="Inter-agent coordination: work claims, messaging",
    )
    parser.add_argument("--db", help=f"DB path (default: {DEFAULT_DB_PATH})")
    sub = parser.add_subparsers(dest="command")

    # work-submit
    p = sub.add_parser("work-submit", help="Submit a task as available")
    p.add_argument("task_id", type=_non_empty)
    p.add_argument("--metadata", help="Optional metadata")

    # work-claim
    p = sub.add_parser("work-claim", help="Claim a task")
    p.add_argument("agent_id", type=_non_empty)
    p.add_argument("task_id", type=_non_empty)
    p.add_argument(
        "--ttl",
        type=_positive_minutes,
        default=60,
        help="TTL in minutes (default: 60)",
    )

    # work-complete
    p = sub.add_parser("work-complete", help="Mark task complete")
    p.add_argument("agent_id", type=_non_empty)
    p.add_argument("task_id", type=_non_empty)
    p.add_argument("--result", help="Optional result text")

    # work-abandon
    p = sub.add_parser("work-abandon", help="Abandon a task claim")
    p.add_argument("agent_id", type=_non_empty)
    p.add_argument("task_id", type=_non_empty)
    p.add_argument("--reason", help="Optional reason")

    # work-list
    p = sub.add_parser("work-list", help="List work items")
    p.add_argument("--agent", type=_non_empty, help="Filter by agent ID")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--available", action="store_true")
    g.add_argument("--claimed", action="store_true")

    # inbox
    p = sub.add_parser("inbox", help="Read messages")
    p.add_argument("agent_id", type=_non_empty)

    # send
    p = sub.add_parser("send", help="Send a message")
    p.add_argument("agent_id", type=_non_empty, help="Sender ID")
    p.add_argument("body")
    p.add_argument(
        "--to", dest="to", type=_non_empty, help="Recipient agent ID (omit = broadcast)"
    )
    p.add_argument("--channel", default="general")

    # announce
    p = sub.add_parser("announce", help="Announce presence")
    p.add_argument("agent_id", type=_non_empty)

    # fact-publish
    p = sub.add_parser("fact-publish", help="Publish a fact to the shared fact bus")
    p.add_argument(
        "fact_key",
        type=_non_empty,
        help="Fact key (e.g. cascade:supply-verdict:2026-07-25)",
    )
    p.add_argument("value", help="Fact value (plain text)")
    p.add_argument("--session", help="Publishing session ID (for attribution)")
    p.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_TTL_MINUTES,
        help=f"TTL in minutes (default: {DEFAULT_TTL_MINUTES})",
    )

    # fact-query
    p = sub.add_parser("fact-query", help="Query a fact from the shared fact bus")
    p.add_argument("fact_key", type=_non_empty, help="Fact key to look up")

    # fact-list
    p = sub.add_parser("fact-list", help="List non-expired facts")
    p.add_argument("--prefix", help="Filter by key prefix")

    # claim-serve (home host; meant to run behind a forced command)
    p = sub.add_parser(
        "claim-serve", help="Serve one cross-host claim request from stdin"
    )
    p.add_argument(
        "--allow-prefix",
        action="append",
        help="Key prefix to serve (repeatable; default: agent-msg:reply:)",
    )
    p.add_argument(
        "--expect-agent-prefix",
        help="Bind the SSH key to agents named PREFIX or PREFIX-*",
    )

    # remote-claim (any host)
    p = sub.add_parser("remote-claim", help="Claim through the namespace's home host")
    p.add_argument("--home", required=True, help="SSH destination, or 'local'")
    p.add_argument("op", choices=["claim", "complete", "abandon", "status"])
    p.add_argument("key")
    p.add_argument("agent")
    p.add_argument("--ttl", type=float, default=30, help="TTL in minutes")
    p.add_argument("--fence", type=int, help="Fence from the grant")
    p.add_argument("--result", help="Completion result / abandon reason")
    p.add_argument(
        "--serve-command",
        default="gptme-coordination claim-serve",
        help="Remote command (ignored under a forced command)",
    )
    p.add_argument("--connect-timeout", type=float, default=5.0)
    p.add_argument("--timeout", type=float, default=15.0)

    # status
    sub.add_parser("status", help="Show coordination DB status")

    # queue list
    p = sub.add_parser("queue-list", help="List events in the queue")
    p.add_argument(
        "--state",
        help="Filter by state (pending, claimed, completed, dead_letter)",
    )
    p.add_argument("--repo", help="Filter by repo (owner/repo)")
    p.add_argument(
        "--limit", type=int, default=50, help="Max events to show (default: 50)"
    )

    # queue stats
    sub.add_parser("queue-stats", help="Show event queue statistics")

    # queue ingest
    p = sub.add_parser("queue-ingest", help="Ingest an event into the queue")
    p.add_argument(
        "trigger_type", help="Event trigger type (e.g. pr_update, ci_failure_pr)"
    )
    p.add_argument("source", help="Event source (e.g. github, systemd)")
    p.add_argument(
        "thread_key", type=_non_empty, help="Dedup key (e.g. gptme/gptme:2949)"
    )
    p.add_argument("--external-id", help="External ID (e.g. GitHub notification ID)")
    p.add_argument("--repo", help="Repository (owner/repo)")
    p.add_argument("--number", type=int, help="Issue/PR number")
    p.add_argument("--title", help="Event title")
    p.add_argument("--url", help="Event URL")
    p.add_argument("--payload", type=_json_text, help="JSON payload string")
    p.add_argument(
        "--priority", type=int, help="Override priority (default: from trigger type)"
    )
    p.add_argument(
        "--dedup-window",
        type=int,
        default=30,
        help="Dedup window in minutes (default: 30)",
    )

    # queue retry
    p = sub.add_parser("queue-retry", help="Retry a dead-lettered event")
    p.add_argument("event_id", type=int, help="Event ID to retry")

    # queue discard
    p = sub.add_parser("queue-discard", help="Discard an event")
    p.add_argument("event_id", type=int, help="Event ID to discard")

    return parser


COMMANDS = {
    "work-submit": cmd_work_submit,
    "work-claim": cmd_work_claim,
    "work-complete": cmd_work_complete,
    "work-abandon": cmd_work_abandon,
    "work-list": cmd_work_list,
    "inbox": cmd_inbox,
    "send": cmd_send,
    "announce": cmd_announce,
    "fact-publish": cmd_fact_publish,
    "fact-query": cmd_fact_query,
    "fact-list": cmd_fact_list,
    "status": cmd_status,
    "claim-serve": cmd_claim_serve,
    "remote-claim": cmd_remote_claim,
    "queue-list": cmd_queue_list,
    "queue-stats": cmd_queue_stats,
    "queue-ingest": cmd_queue_ingest,
    "queue-retry": cmd_queue_retry,
    "queue-discard": cmd_queue_discard,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 1
    handler = COMMANDS.get(args.command)
    if handler is None:
        print(f"Unknown command: {args.command}", file=sys.stderr)
        return 1
    try:
        return handler(args)
    except (
        FileExistsError,
        FileNotFoundError,
        NotADirectoryError,
        PermissionError,
        sqlite3.DatabaseError,
    ) as exc:
        # Exit 2, as work-claim does: 1 is an answer ("no active claim", "no fact").
        db_path = args.db or get_db_path()
        _print_stderr_best_effort(
            f"error: cannot use the coordination DB {db_path}: {exc}"
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
