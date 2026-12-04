"""CLI for the transcript index: ``index``, ``read``, ``sql`` and ``schema``."""

from __future__ import annotations

import dataclasses
import json
import sys
from typing import Any

import click

from . import session_index
from .search import strip_controls as _safe
from .session_index import SessionIndexError
from .store import SessionStore

MAX_WINDOW = 50
MAX_TURN_CHARS = 20_000
MAX_ROWS = 1000
MAX_CELL_CHARS = 4000
# Total text one command prints, whatever the per-row limits add up to.
MAX_OUTPUT_CHARS = 100_000


@click.command("index")
@click.option("--rebuild", is_flag=True, help="Discard the index and build it from scratch")
@click.option("--days", type=click.IntRange(min=0), default=None, help="Only the last N days")
@click.option("--json", "as_json", is_flag=True, help="Output statistics as JSON")
@click.pass_context
def index_command(ctx: click.Context, rebuild: bool, days: int | None, as_json: bool) -> None:
    """Build or update the full-text index over session transcripts.

    Only new and changed transcripts are read. The index is a cache: it can be
    deleted at any time and rebuilt from the transcripts.
    """
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    interactive = sys.stderr.isatty()

    def progress(done: int, total: int) -> None:
        if interactive and (done % 50 == 0 or done == total):
            click.echo(f"\r{done}/{total}", nl=done == total, err=True)

    try:
        stats = session_index.build_index(
            rebuild=rebuild,
            days=days,
            records=store.load_all(include_archives=True),
            progress=progress,
        )
    except SessionIndexError as exc:
        raise click.ClickException(str(exc))
    if as_json:
        click.echo(json.dumps(dataclasses.asdict(stats)))
        return
    click.echo(
        f"{stats.discovered} sessions: {stats.indexed} indexed, {stats.unchanged} unchanged, "
        f"{stats.failed} unreadable, {stats.removed} removed ({stats.seconds:.1f}s)"
    )
    click.echo(f"Index: {session_index.default_index_path()}")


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
    try:
        session_id, total, turns = session_index.read_turns(
            ref, around=around, window=window, max_chars=max_chars, offset=offset, find=find
        )
    except SessionIndexError as exc:
        raise click.ClickException(str(exc))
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
                ensure_ascii=False,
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
    try:
        columns, rows, truncated = session_index.run_sql(query, limit=limit, max_chars=max_chars)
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
        click.echo(
            json.dumps(
                {"columns": columns, "rows": printed, "truncated": truncated}, ensure_ascii=False
            )
        )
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
    try:
        tables = session_index.describe()
    except SessionIndexError as exc:
        raise click.ClickException(str(exc))
    for table in tables:
        for sample in table.get("samples", ()):
            for name, value in sample.items():
                sample[name] = session_index.clip(value, 80)
    if as_json:
        click.echo(json.dumps(tables, indent=2, ensure_ascii=False))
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
    click.echo("For an id prefix use GLOB 'abc*' (indexed), not LIKE 'abc%'.")


index_commands = (index_command, read_command, sql_command, schema_command)
