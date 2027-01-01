"""CLI for the transcript index: ``index``, ``read``, ``sql`` and ``schema``."""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import click

from . import launch_index, lineage, session_index
from .discovery import ROOT_ENV_HELP, parse_root_specs
from .github_refs import ACTION_RANK, parse_ref
from .config import load_config
from .search import strip_controls as _safe
from .session_index import SessionIndexError

MAX_WINDOW = 50
MAX_TURN_CHARS = 20_000
MAX_ROWS = 1000
MAX_CELL_CHARS = 4000
# Total text one command prints, whatever the per-row limits add up to.
MAX_OUTPUT_CHARS = 100_000


def _importable(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        # find_spec raises ValueError for a module whose __spec__ is None and
        # ModuleNotFoundError (an ImportError) when a parent package is absent.
        return False


def records_missing(exc: ModuleNotFoundError) -> bool:
    """True when *exc* means the optional session records are not installed.

    False when any of them can be found: the install is then broken, not
    reader-only, and the caller should let *exc* surface.
    """
    name = exc.name or ""
    if name == "gptme_session_records":
        return True
    if name.partition(".")[0] not in ("gptme_session_records", "gptme_sessions"):
        return False
    return not any(
        map(_importable, ("gptme_session_records", "gptme_sessions.store", "gptme_sessions.cli"))
    )


def run_options(command: Any) -> Any:
    """``--kind`` and ``--no-subagents``, for commands that report on sessions."""
    command = click.option(
        "--subagents/--no-subagents",
        default=True,
        show_default=True,
        help="Include sessions that another session started",
    )(command)
    return click.option(
        "--kind",
        "kinds",
        multiple=True,
        type=click.Choice([*lineage.KINDS, "all"]),
        help="Only this kind of run; repeatable (default: all but eval)",
    )(command)


def chosen_kinds(kinds: tuple[str, ...]) -> tuple[str, ...] | None:
    return lineage.KINDS if "all" in kinds else kinds or None


@click.command("index")
@click.option("--rebuild", is_flag=True, help="Discard the index and build it from scratch")
@click.option("--days", type=click.IntRange(min=0), default=None, help="Only the last N days")
@click.option("--json", "as_json", is_flag=True, help="Output statistics as JSON")
@click.option(
    "--root",
    "root_specs",
    multiple=True,
    metavar="HARNESS=PATH",
    help="Index PATH (globs ok) instead of HARNESS's default log root; repeatable. "
    "Default roots follow env vars: " + ROOT_ENV_HELP,
)
@click.option(
    "--archive",
    "archives",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Directory of sealed bundles (from 'seal --out'); repeatable. A transcript that "
    "left the disk but sits verified in a bundle stays searchable instead of being dropped. "
    "Added to 'archives' in the config file",
)
@click.option(
    "--launch-ledger",
    "launch_ledgers",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="A launch ledger written by 'gptme-sessions launch' (repeatable), for example one "
    "copied from another host. Replaces local and configured ledgers for this run only; "
    "use 'launch_ledgers' in config.toml for persistent extra paths.",
)
@click.pass_context
def index_command(
    ctx: click.Context,
    rebuild: bool,
    days: int | None,
    as_json: bool,
    root_specs: tuple[str, ...],
    archives: tuple[Path, ...],
    launch_ledgers: tuple[Path, ...],
) -> None:
    """Build or update the full-text index over session transcripts.

    Only new and changed transcripts are read. The index is a cache of the
    transcripts on disk, except for archived sessions (see --archive): their
    transcripts are gone, so a rebuild carries their rows across as they are.
    """
    try:
        roots = parse_root_specs(root_specs)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--root") from exc
    config = load_config()
    archives = tuple(dict.fromkeys([*archives, *config.archives]))
    records: Any = None
    try:
        from .store import SessionStore
    except ModuleNotFoundError as exc:
        # Reader-only install: index without the ledger join.
        if not records_missing(exc):
            raise
    else:
        store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
        # Streamed: the full record history as a list is over a gigabyte.
        records = store.iter_all(include_archives=True)
    interactive = sys.stderr.isatty()

    def progress(done: int, total: int) -> None:
        if interactive and (done % 50 == 0 or done == total):
            click.echo(f"\r{done}/{total}", nl=done == total, err=True)

    try:
        stats = session_index.build_index(
            rebuild=rebuild,
            days=days,
            roots=roots,
            records=records,
            archives=archives,
            launch_ledgers=launch_ledgers or None,
            progress=progress,
        )
    except SessionIndexError as exc:
        raise click.ClickException(str(exc))
    if as_json:
        click.echo(json.dumps(dataclasses.asdict(stats)))
        return
    click.echo(
        f"{stats.discovered} sessions: {stats.indexed} indexed, {stats.unchanged} unchanged, "
        f"{stats.failed} unreadable, {stats.removed} removed, "
        f"{stats.archived} newly archived, {stats.reparsed} re-read from bundles "
        f"({stats.seconds:.1f}s)"
    )
    if stats.launches or stats.launches_skipped:
        click.echo(f"{stats.launches} launches ({stats.launches_skipped} ledger entries skipped)")
    if stats.unverified:
        click.echo(
            f"{stats.unverified} sessions left the disk but their bundle could not be verified; "
            "rows kept, checked again on the next run",
            err=True,
        )
    click.echo(f"Index: {session_index.default_index_path()}")


def _note_stale() -> None:
    """Tell the user an older index answers, until a rebuild replaces it.

    Call it before the query: a rebuild swapped in between then costs a needless
    note, not a missing one.
    """
    note = session_index.stale_index_note()
    if note:
        click.echo(note, err=True)


@click.command("read")
@click.argument("ref")
@click.option("--around", type=click.IntRange(min=0), default=None, help="Turn to center on")
@click.option(
    "--window",
    type=click.IntRange(0, MAX_WINDOW),
    default=3,
    show_default=True,
    help="Turns to show on each side",
)
@click.option(
    "--max-chars",
    type=click.IntRange(1, MAX_TURN_CHARS),
    default=2000,
    show_default=True,
    help="Characters to show per turn",
)
@click.option(
    "--offset",
    type=click.IntRange(min=0),
    default=0,
    help="Skip this many characters of the centered turn (to page through a long one)",
)
@click.option("--find", default=None, help="Start near this text in the centered turn")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def read_command(
    ref: str,
    around: int | None,
    window: int,
    max_chars: int,
    offset: int,
    find: str | None,
    as_json: bool,
) -> None:
    """Show the verbatim turns around one point in a session.

    REF is a citation (<session_id>:<seq>) as printed by 'search', or a session
    id, id prefix, session-record id or transcript path.
    """
    _note_stale()
    try:
        session_id, total, turns = session_index.read_turns(
            ref,
            around=around,
            window=window,
            max_chars=max_chars,
            offset=offset,
            find=find,
            allow_older=True,
        )
    except SessionIndexError as exc:
        raise click.ClickException(_safe(str(exc)))
    # Trim from the edges inwards so the centered turn survives the output cap.
    _, cited = session_index.parse_citation(ref)
    center = around if around is not None else (cited or 0)
    kept: list[session_index.Turn] = []
    used = 0
    for turn in sorted(turns, key=lambda t: abs(t.seq - center)):
        if kept and used + len(turn.text) > MAX_OUTPUT_CHARS:
            break
        kept.append(turn)
        used += len(turn.text)
    dropped = len(turns) - len(kept)
    kept.sort(key=lambda t: t.seq)
    if as_json:
        click.echo(
            json.dumps(
                {
                    "session_id": session_id,
                    "turn_count": total,
                    "dropped_turns": dropped,
                    "turns": [dataclasses.asdict(t) for t in kept],
                },
                indent=2,
            )
        )
        return
    click.echo(_safe(f"{session_id}  ({total} turns)"))
    for turn in kept:
        tool = f" {turn.tool_name}" if turn.tool_name else ""
        error = " [ERROR]" if turn.is_error else ""
        when = f"  {turn.ts[:19]}" if turn.ts else ""
        click.echo(_safe(f"\n--- {turn.citation}  {turn.role}{tool}{error}{when}"))
        click.echo(_safe(turn.text))
        start, end = turn.offset, turn.offset + len(turn.text)
        if start or end < turn.total_chars:
            more = ""
            if end < turn.total_chars:
                more = f"; continue: read {_safe(turn.citation)} --window 0 --offset {end}"
            click.echo(f"[chars {start}-{end} of {turn.total_chars}{more}]")
    if dropped:
        click.echo(f"\n[{dropped} outer turn(s) dropped by the output cap]")


@click.command("sql")
@click.argument("query")
@click.option(
    "--limit",
    type=click.IntRange(1, MAX_ROWS),
    default=50,
    show_default=True,
    help="Maximum rows to print",
)
@click.option(
    "--max-chars",
    type=click.IntRange(1, MAX_CELL_CHARS),
    default=300,
    show_default=True,
    help="Characters to print per value",
)
@click.option("--json", "as_json", is_flag=True, help="Output rows as JSON")
def sql_command(query: str, limit: int, max_chars: int, as_json: bool) -> None:
    """Run one read-only SQL query against the transcript index.

    See 'gptme-sessions schema' for tables and columns. Full-text example:

    \b
        SELECT t.citation, substr(t.text, 1, 200)
        FROM turns_fts f JOIN turns t ON t.id = f.rowid
        WHERE turns_fts MATCH '"merge queue"' ORDER BY f.rank LIMIT 10
    """
    _note_stale()
    try:
        columns, rows, truncated = session_index.run_sql(
            query, limit=limit, max_chars=max_chars, allow_older=True
        )
    except SessionIndexError as exc:
        raise click.ClickException(str(exc))
    printed: list[list[Any]] = []
    used = 0
    for row in rows:
        cells = list(row)
        used += sum(len(str(c)) for c in cells)
        if printed and used > MAX_OUTPUT_CHARS:
            truncated = True
            break
        printed.append(cells)
    if as_json:
        click.echo(json.dumps({"columns": columns, "rows": printed, "truncated": truncated}))
        return
    click.echo(_safe("\t".join(columns)))
    for cells in printed:
        line = "\t".join("" if c is None else " ".join(str(c).split()) for c in cells)
        click.echo(_safe(line))
    note = f"({len(printed)} row(s)"
    click.echo(
        note + (", more available: raise --limit or narrow)" if truncated else ")"), err=True
    )


@click.command("schema")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def schema_command(as_json: bool) -> None:
    """Show the index tables, columns, row counts and sample rows."""
    _note_stale()
    try:
        tables = session_index.describe(allow_older=True)
    except SessionIndexError as exc:
        raise click.ClickException(str(exc))
    for table in tables:
        for sample in table.get("samples", ()):
            for name, value in sample.items():
                sample[name] = session_index.clip(value, 80)
    if as_json:
        click.echo(json.dumps(tables, indent=2))
        return
    for table in tables:
        rows = f"  ({table['rows']} rows)" if "rows" in table else ""
        click.echo(f"{table['table']}{rows}")
        for column in table["columns"]:
            click.echo(f"  {column['name']} {column['type']}".rstrip())
        for sample in table.get("samples", ()):
            shown = {k: v for k, v in sample.items() if v is not None}
            click.echo("  e.g. " + _safe(json.dumps(shown, ensure_ascii=False)))
        click.echo()
    click.echo("turns_fts.rowid = turns.id; a citation is <session_id>:<seq>.")
    click.echo(
        "sessions also holds evals (kind) and subagents (parent_reason); filter them in counts.\n"
        "A launch (table launches) is not a session and does not change ancestry or counts.\n"
        "Its state and transcript are not columns; 'gptme-sessions launches' works them out."
    )
    click.echo("For an id prefix use GLOB 'abc*' (indexed), not LIKE 'abc%'.")


def _parse_since(value: str | None) -> str | None:
    """Start of the ``refs --since`` window: what ``discover`` takes, or an ISO time."""
    from .reader_cli import _parse_since as _parse_since_days  # it imports this module

    text = (value or "").strip()
    if len(text) > len("YYYY-MM-DD"):
        try:
            moment = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", text))
            # Without an offset it is local time, like a date without a time.
            return (moment if moment.tzinfo else moment.astimezone()).isoformat()
        except (OverflowError, ValueError):
            pass
    days = _parse_since_days(text)
    if days is None:
        return None
    try:
        start = datetime.now(timezone.utc) - timedelta(days=days)
    except OverflowError as exc:
        raise click.BadParameter(f"out of range: {value!r}", param_hint="'--since'") from exc
    return start.isoformat(timespec="seconds")


def _gh_head_branch(repo: str, number: int) -> tuple[str, str] | None:
    """Resolve a PR's head repository and branch (opt-in ``--gh`` only)."""
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "headRefName,headRepository,headRepositoryOwner",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
        branch = data.get("headRefName")
        owner = (data.get("headRepositoryOwner") or {}).get("login")
        name = (data.get("headRepository") or {}).get("name")
        if all(isinstance(value, str) and value for value in (branch, owner, name)):
            return f"{owner}/{name}".lower(), branch
    except (ValueError, AttributeError):
        pass
    return None


@click.command("refs")
@click.argument("ref", required=False)
@click.option(
    "--session", "session_id", default=None, help="Show all GitHub refs touched by one session"
)
@click.option(
    "--since", default=None, help="Only include activity since this time (e.g. 2h, 7d, or ISO)"
)
@click.option(
    "--min-action",
    type=click.Choice(list(ACTION_RANK), case_sensitive=False),
    default=None,
    help="Minimum strongest action to include",
)
@click.option(
    "--gh", "use_gh", is_flag=True, help="Query gh for the PR head branch to match pushed rows"
)
@run_options
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def refs_command(
    ref: str | None,
    session_id: str | None,
    since: str | None,
    min_action: str | None,
    use_gh: bool,
    kinds: tuple[str, ...],
    subagents: bool,
    as_json: bool,
) -> None:
    """Reverse lookup: which sessions touched a GitHub PR/issue, or what one session touched.

    Eval runs are left out unless --kind asks for them.
    """
    if bool(ref) == bool(session_id):
        raise click.UsageError("Provide either REF (e.g. owner/repo#123) or --session ID.")
    if session_id is not None and (kinds or not subagents):
        raise click.UsageError("--kind and --no-subagents choose sessions for a REF")

    min_act = min_action.lower() if min_action else None
    since_iso = _parse_since(since)
    _note_stale()

    if session_id is not None:
        try:
            hits = session_index.refs_of(
                session_id, min_action=min_act, since=since_iso, allow_older=True
            )
        except SessionIndexError as exc:
            raise click.ClickException(_safe(str(exc)))
        if as_json:
            click.echo(json.dumps([dataclasses.asdict(h) for h in hits], indent=2))
            return
        if not hits:
            click.echo(f"No GitHub refs found for session {session_id}.")
            return
        for h in hits:
            counts = ", ".join(f"{k}={v}" for k, v in h.action_counts.items())
            cite = (
                h.first_citation
                if h.first_citation == h.last_citation
                else f"{h.first_citation}..{h.last_citation.split(':')[-1]}"
            )
            span = ""
            if h.first_ts:
                span = f"  {h.first_ts[:16]}"
                if h.last_ts and h.last_ts[:16] != h.first_ts[:16]:
                    span += f"..{h.last_ts[:16]}"
            click.echo(_safe(f"{h.strongest_action:<11} {h.ref}  ({counts})  {cite}{span}"))
        return

    assert ref is not None
    parsed = parse_ref(ref)
    if parsed is None:
        raise click.ClickException(
            f"invalid GitHub ref {ref!r} (expected owner/repo#N or a GitHub PR/issue URL)"
        )
    head_branch: str | None = None
    try:
        res = session_index.refs_for(
            ref,
            since=since_iso,
            min_action=min_act,
            head_branch=head_branch,
            kinds=chosen_kinds(kinds),
            subagents=subagents,
            allow_older=True,
        )
        if use_gh:
            head = _gh_head_branch(parsed.repo, parsed.number)
            if head:
                head_repo, head_branch = head
                res = session_index.refs_for(
                    ref,
                    since=since_iso,
                    min_action=min_act,
                    head_branch=head_branch,
                    head_repo=head_repo,
                    kinds=chosen_kinds(kinds),
                    subagents=subagents,
                    allow_older=True,
                )
    except SessionIndexError as exc:
        raise click.ClickException(_safe(str(exc)))

    if as_json:
        click.echo(
            json.dumps(
                {
                    "ref": res.ref,
                    "head_branch": res.head_branch,
                    "unresolved_count": res.unresolved_count,
                    "sessions": [dataclasses.asdict(s) for s in res.sessions],
                },
                indent=2,
            )
        )
        return

    if not res.sessions:
        click.echo(f"No indexed sessions found for {res.ref}.")
    else:
        for s in res.sessions:
            counts = ", ".join(f"{k}={v}" for k, v in s.action_counts.items())
            cite = (
                s.first_citation
                if s.first_citation == s.last_citation
                else f"{s.first_citation}..{s.last_citation.split(':')[-1]}"
            )
            parts = [f"{s.strongest_action:<11}", s.harness, cite, f"({counts})"]
            if s.first_ts:
                span = s.first_ts[:16]
                if s.last_ts and s.last_ts[:16] != span:
                    span += f"..{s.last_ts[:16]}"
                parts.append(span)
            if s.outcome:
                parts.append(f"outcome={s.outcome}")
            if s.cost_usd is not None:
                parts.append(f"${s.cost_usd:.3f}")
            if s.kind in ("eval", "test"):
                parts.append(s.kind)
            if s.parent_session_id:
                parts.append(f"parent={s.parent_session_id}")
            click.echo(_safe("  ".join(parts)))
            if s.resume:
                click.echo(_safe(f"  resume: {s.resume}"))

    if res.unresolved_count:
        click.echo(
            f"\n({res.unresolved_count} unresolved-repo row(s) with #{parsed.number}; "
            "repo could not be resolved from cwd at index time)",
            err=True,
        )


@click.command("launches")
@click.option(
    "--state",
    "states",
    multiple=True,
    type=click.Choice(launch_index.STATES),
    help="Only launches in this state (repeatable).",
)
@click.option("--since", default=None, help="Only launches since this time (e.g. 2h, 7d, or ISO)")
@click.option("--limit", type=click.IntRange(min=1, max=MAX_ROWS), default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def launches_command(states: tuple[str, ...], since: str | None, limit: int, as_json: bool) -> None:
    """List direct agent launches and whether each has a transcript.

    A launch is evidence that a caller started a child; it is not a session. State
    says what is known: linked (one transcript), failed (could not start), running
    (no end row), no-transcript (persistence off), unresolved (child id never known),
    pending (ended on a host whose transcripts come from a configured root), unmatched
    (id known, no indexed transcript has it) or ambiguous. Launches outside a ledger
    (a CLI started without the wrapper) are not seen. Counts of sessions do not change.
    """
    parsed_since = _parse_since(since)
    if since is not None and parsed_since is None:
        raise click.BadParameter(
            "use a duration (e.g. 2h, 7d) or ISO timestamp", param_hint="--since"
        )
    _note_stale()
    try:
        with contextlib.closing(session_index.open_reader(allow_older=True)) as conn:
            stored = session_index._stored_version(conn) or 0
            if not launch_index.has_table(conn) or stored < launch_index.SINCE_VERSION:
                raise click.ClickException(
                    "the session index has no launches yet; run 'gptme-sessions index'"
                )
            rows = launch_index.list_launches(conn, states=states, since=parsed_since, limit=limit)
    except SessionIndexError as exc:
        raise click.ClickException(_safe(str(exc)))
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("No launches.")
        return
    for row in rows:
        caller = f"{row['caller_harness'] or '?'}:{row['caller_session_id'] or '?'}"
        child = f"{row['child_harness'] or '?'}:{row['child_session_id'] or '?'}"
        started = row["started_at"] or "?"
        exit_note = f" exit={row['exit_code']}" if row["exit_code"] is not None else ""
        click.echo(
            _safe(f"{started}  {row['state']:<13} {row['host']}  {caller} -> {child}{exit_note}")
        )


index_commands = (
    index_command,
    read_command,
    sql_command,
    schema_command,
    refs_command,
    launches_command,
)
