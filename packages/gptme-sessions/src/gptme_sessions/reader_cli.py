"""Reader-only CLI entry point for gptme-sessions.

Provides the transcript-layer commands (``transcript``, ``discover``,
``search``, ``index``, ``read``, ``sql``, ``schema``, ``refs``) without
importing the record ledger or analytics modules.  When
``gptme-session-records`` is installed, record commands are loaded lazily on
first use; when it is absent, invoking a record command prints an install hint
(gptme/gptme-contrib#3328).
"""

from __future__ import annotations

import importlib
import json
import math
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import click

from .config import ConfigError
from .discovery import (
    ROOT_ENV_HELP,
    discover_harness_sessions,
    parse_root_specs,
    session_date_from_path,
)
from .active_cli import active
from .archive_cli import prune_command, seal_command
from .index_cli import chosen_kinds, index_commands, records_missing, run_options
from .launch_cli import launch_command

HARNESS_CHOICES = ["gptme", "claude-code", "codex", "copilot-cli"]
DISCOVERY_HARNESS_CHOICES = [*HARNESS_CHOICES, "pi", "agy"]

_DISCOVER_DATE_KEYS = (
    ("gptme", "gptme"),
    ("claude-code", "claude-code"),
    ("codex", "codex"),
    ("copilot-cli", "copilot"),
    ("pi", "pi"),
    ("agy", "agy"),
)

_INSTALL_HINT = (
    "Install it with: pip install "
    '"git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-session-records"'
)

# Record/analytics commands provided by gptme-session-records.
# Kept in sync by tests/test_reader_cli.py.
_RECORD_COMMANDS: frozenset[str] = frozenset(
    {
        "annotate",
        "append",
        "asks",
        "auto-tag",
        "blame",
        "cadence",
        "classify",
        "classify-stats",
        "cost",
        "compare",
        "cost-attribution",
        "dedup",
        "export",
        "grades",
        "judge",
        "post-session",
        "prompts",
        "query",
        "reasoning",
        "regrade",
        "repair-grades",
        "replay",
        "rotate",
        "runs",
        "show",
        "signals",
        "stamp-attempt-kind",
        "stats",
        "sync",
        "thread",
        "threads",
        "wake-signals",
        "yield",
    }
)


def _make_record_stub(cmd_name: str) -> click.Command:
    """Build a stub command that prints an install hint when records are absent."""

    @click.command(
        cmd_name,
        short_help="Requires gptme-session-records.",
        context_settings={
            "ignore_unknown_options": True,
            "allow_extra_args": True,
            "help_option_names": [],
        },
    )
    def _stub() -> None:
        raise click.ClickException(
            f"Command '{cmd_name}' requires gptme-session-records. {_INSTALL_HINT}"
        )

    return _stub


def _parse_roots(specs: tuple[str, ...]) -> dict[str, list[Path]]:
    """Parse ``--root HARNESS=PATH`` options, as a usage error when malformed."""
    try:
        return parse_root_specs(specs)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--root") from exc


def _normalize_session_path(path: str | Path) -> str:
    """Return a stable absolute spelling for trajectory-path comparisons."""
    candidate = Path(path).expanduser()
    try:
        return str(candidate.resolve())
    except (OSError, RuntimeError):
        return str(candidate.absolute())


def _existing_session_paths(records: Iterable[Any]) -> set[str]:
    """Return normalized legacy and current trajectory references in *records*."""
    paths: set[str] = set()
    for record in records:
        for path in (record.journal_path, record.trajectory_path):
            if path:
                paths.add(_normalize_session_path(path))
    return paths


# Units accepted by --since, expressed as a fraction of a day. Sub-day units are
# preserved as fractions so timestamp filters (query/runs) get hour/minute
# precision instead of silently rounding up to a whole day.
_SINCE_UNIT_DAYS: dict[str, float] = {
    "s": 1 / 86400, "sec": 1 / 86400, "secs": 1 / 86400, "second": 1 / 86400, "seconds": 1 / 86400,
    "m": 1 / 1440, "min": 1 / 1440, "mins": 1 / 1440, "minute": 1 / 1440, "minutes": 1 / 1440,
    "h": 1 / 24, "hr": 1 / 24, "hrs": 1 / 24, "hour": 1 / 24, "hours": 1 / 24,
    "d": 1.0, "day": 1.0, "days": 1.0,
    "w": 7.0, "wk": 7.0, "wks": 7.0, "week": 7.0, "weeks": 7.0,
}  # fmt: skip

_SINCE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]*)")
# ISO calendar date, as advertised by the ``regrade --since`` help text.
_SINCE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_since_date(since: str | None) -> date | None:
    """Return the calendar date of an ISO-date ``--since``, or ``None`` for other forms."""
    s = (since or "").strip()
    if not _SINCE_DATE_RE.fullmatch(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise click.BadParameter(f"invalid date {since!r}: {e}", param_hint="'--since'") from e


def _parse_since(since: str | None) -> float | None:
    """Parse a --since value into a number of days (float; None = no filter).

    Accepts compact forms (``90s``, ``30m``, ``2h``, ``7d``, ``2w``), a bare
    number (interpreted as days for backward compatibility — ``30`` == ``30d``),
    natural phrases (``"2 hours ago"``, ``"30 minutes"``, ``"1 week ago"``),
    ISO calendar dates (``2026-08-24``, starting at local midnight), and ``all`` (no
    filter). Sub-day windows are returned as fractions of a day, so
    timestamp filters (``query``, ``runs``) get hour/minute precision rather than
    rounding up to a whole day. The unit ``m`` means *minutes*.
    """
    if not since:
        return None
    s = since.strip().lower()
    if s == "all":
        return None

    day = _parse_since_date(s)
    if day is not None:
        try:
            # Local midnight, with the offset in force on that date (DST may differ).
            start = datetime(day.year, day.month, day.day).astimezone(timezone.utc)
        except (OverflowError, ValueError) as e:
            raise click.BadParameter(f"date out of range: {since!r}", param_hint="'--since'") from e
        now = datetime.now(timezone.utc)
        if start > now:
            raise click.BadParameter("date must not be in the future", param_hint="'--since'")
        return (now - start).total_seconds() / 86400

    match = _SINCE_RE.fullmatch(s)
    if not match and s.endswith("ago"):
        stripped = s[:-3].strip()
        match = _SINCE_RE.fullmatch(stripped)

    if match:
        value = float(match.group(1))
        unit = match.group(2)
        if unit == "":
            return value
        if unit in _SINCE_UNIT_DAYS:
            return value * _SINCE_UNIT_DAYS[unit]
    raise click.BadParameter(
        f"invalid value {since!r} (expected e.g. 90s, 30m, 2h, 7d, 2w, '2 hours ago', YYYY-MM-DD, or 'all')",
        param_hint="'--since'",
    )


def _fmt_since(since_days: float | None) -> str:
    """Format a *since_days* value (float days) for user-facing messages."""
    if since_days is None:
        return "all time"

    seconds = since_days * 86400
    if seconds < 120:
        return f"{int(round(seconds))} seconds"
    if seconds < 3600:
        return f"{int(round(seconds / 60))} minutes"
    if seconds < 86400:
        return f"{int(round(seconds / 3600))} hours"

    if since_days == int(since_days):
        return f"{int(since_days)} days"
    return f"{since_days:.1f} days"


class _SessionsGroup(click.Group):
    """Click group that keeps reader commands fast and loads record commands lazily."""

    _records_state: str = "unloaded"  # "unloaded" | "loaded" | "absent"

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ConfigError as exc:
            raise click.ClickException(str(exc)) from exc

    def _ensure_records(self) -> bool:
        if self._records_state != "unloaded":
            return self._records_state == "loaded"
        try:
            importlib.import_module(".cli", __package__)
            from .prompt_cli import prompts_cmd
            from .reasoning_cli import reasoning_cmd
            from .wake_summary import wake_signals_cmd
            from .workflow_cli import asks_cmd, cadence_cmd
        except ModuleNotFoundError as exc:
            if not records_missing(exc):
                raise
            self._records_state = "absent"
            return False
        self.add_command(prompts_cmd)
        self.add_command(reasoning_cmd)
        self.add_command(wake_signals_cmd)
        self.add_command(asks_cmd)
        self.add_command(cadence_cmd)
        self._records_state = "loaded"
        return True

    def list_commands(self, ctx: click.Context) -> list[str]:
        self._ensure_records()
        return list(super().list_commands(ctx))

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        cmd = self.commands.get(cmd_name)
        if cmd is not None:
            return cmd
        if self._ensure_records():
            return self.commands.get(cmd_name)
        if cmd_name in _RECORD_COMMANDS:
            return _make_record_stub(cmd_name)
        return None


@click.group(cls=_SessionsGroup, invoke_without_command=True)
@click.option(
    "--sessions-dir",
    type=click.Path(path_type=Path),  # type: ignore[type-var]
    default=None,
    help="Path to sessions directory (default: ~/.local/share/gptme-sessions/)",
)
@click.pass_context
def cli(ctx: click.Context, sessions_dir: Path | None) -> None:
    """Session tracking and analytics for agents. Supports trajectories from gptme, Claude Code, Codex, and Copilot."""
    ctx.ensure_object(dict)
    ctx.obj["sessions_dir"] = sessions_dir
    if ctx.invoked_subcommand is None:
        if cli._ensure_records():
            from . import cli as _records_cli

            _records_cli._show_default_summary(sessions_dir)
        else:
            click.echo(
                "gptme-sessions (reader-only mode): use 'discover', 'transcript', "
                "'search', 'index', 'read', 'sql', 'schema', or 'refs'.\n"
                f"For session records and analytics, {_INSTALL_HINT[0].lower()}{_INSTALL_HINT[1:]}"
            )


@cli.command()
@click.option(
    "--harness",
    type=click.Choice(DISCOVERY_HARNESS_CHOICES),
    default=None,
    help="Limit to a specific harness (default: all)",
)
@click.option("--since", default="7d", help="How far back to scan (e.g. 7d, 30d). Default: 7d")
@click.option(
    "--signals", is_flag=True, help="Extract and display productivity signals for each session"
)
@click.option("--unsynced", is_flag=True, help="Show only sessions not yet imported into the store")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option(
    "--root",
    "root_specs",
    multiple=True,
    metavar="HARNESS=PATH",
    help="Scan PATH (globs ok) instead of HARNESS's default log root; repeatable. "
    "Default roots follow env vars: " + ROOT_ENV_HELP,
)
@click.option(
    "--cc-newest",
    type=click.IntRange(min=1),
    default=None,
    metavar="N",
    help="Report only the N most recently written Claude Code sessions in the window, "
    "without opening the older transcripts. Other harnesses are not limited.",
)
@click.option(
    "--cc-undated",
    is_flag=True,
    help="List Claude Code transcripts by file time without opening any: no session "
    "date, and sessions that started before the window but were written in it are included.",
)
@click.pass_context
def discover(
    ctx: click.Context,
    harness: str | None,
    since: str,
    signals: bool,
    unsynced: bool,
    as_json: bool,
    root_specs: tuple[str, ...],
    cc_newest: int | None,
    cc_undated: bool,
) -> None:
    """Discover trajectories from gptme, Claude Code, Codex, Copilot, and Pi.

    Shows a sync-status indicator for each session:
    [S] already imported into the store, [ ] not yet synced,
    [?] sync status unknown (reader-only install).
    Use --unsynced to list only sessions pending import.
    """
    if cc_newest is not None and cc_undated:
        raise click.UsageError("--cc-newest and --cc-undated cannot be combined")
    roots = _parse_roots(root_specs)
    parsed_since = _parse_since(since)
    today = date.today()
    since_all = (since or "").strip().lower() == "all"
    since_date = _parse_since_date(since)
    if since_all:
        # Discoverers compare dates against [start, end], so an unbounded start is cheap.
        start = date.min
        window = "across all time"
    elif since_date is not None:
        start = since_date
        window = f"from {start} to {today}"
    else:
        since_days = parsed_since if parsed_since is not None else 7
        # Discovery scans whole-day session dirs; round sub-day windows up to a day.
        start = today - timedelta(days=math.ceil(since_days))
        window = f"in the last {_fmt_since(since_days)}"

    discovered: list[dict[str, Any]] = []
    for name, date_key in _DISCOVER_DATE_KEYS:
        if harness not in (None, name):
            continue
        start_dates: dict[Path, date] = {}
        for p in discover_harness_sessions(
            name,
            start,
            today,
            roots.get(name),
            cc_newest=cc_newest,
            cc_undated=cc_undated,
            start_dates=start_dates,
        ):
            if name == "gptme":
                jsonl = p / "conversation.jsonl"
                p = jsonl if jsonl.exists() else p
            if name == "claude-code":
                session_date = start_dates.get(p)
            else:
                session_date = session_date_from_path(date_key, p)
            discovered.append({"harness": name, "path": str(p), "session_date": session_date})

    # Sort chronologically across all harnesses; entries without a date sort last.
    discovered.sort(key=lambda e: e.get("session_date") or date.max)

    # Mark each entry as synced or not by cross-referencing the store when available.
    existing_paths: set[str] | None = None
    try:
        from .store import SessionStore
    except ModuleNotFoundError as exc:
        if not records_missing(exc):
            raise
        if unsynced:
            raise click.ClickException(
                f"'discover --unsynced' requires gptme-session-records. {_INSTALL_HINT}"
            ) from exc
    else:
        store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
        records = store.load_all()
        existing_paths = _existing_session_paths(records)

    for entry in discovered:
        entry["synced"] = (
            _normalize_session_path(entry["path"]) in existing_paths
            if existing_paths is not None
            else None
        )

    total_discovered = len(discovered)

    # Apply --unsynced filter before signal extraction (avoid wasted work).
    if unsynced:
        discovered = [e for e in discovered if not e["synced"]]

    # Optionally enrich with signals
    if signals:
        cli_mod = sys.modules.get("gptme_sessions.cli")
        extract_fn: Any = (
            getattr(cli_mod, "extract_from_path", None) if cli_mod is not None else None
        )
        if extract_fn is None:
            try:
                from .signals import extract_from_path as _extract_from_path
            except ModuleNotFoundError as exc:
                if not records_missing(exc):
                    raise
                raise click.ClickException(
                    f"'discover --signals' requires gptme-session-records. {_INSTALL_HINT}"
                ) from exc
            extract_fn = _extract_from_path
        for entry in discovered:
            try:
                result = extract_fn(Path(entry["path"]))
                entry["grade"] = result["grade"]
                entry["productive"] = result["productive"]
                entry["tool_calls"] = sum(result["tool_calls"].values())
                entry["git_commits"] = len(result["git_commits"])
                entry["error_count"] = result["error_count"]
            except Exception as exc:  # noqa: BLE001
                entry["signals_error"] = str(exc)

    if as_json:
        click.echo(
            json.dumps(
                {"sessions": discovered, "total_discovered": total_discovered},
                indent=2,
                default=str,
            )
        )
    else:
        if not discovered:
            if unsynced and total_discovered > 0:
                click.echo(f"All {total_discovered} session(s) {window} are already synced.")
            else:
                click.echo(f"No sessions found {window}.")
            return
        harness_width = max(len(e["harness"]) for e in discovered)
        for entry in discovered:
            path_str = entry["path"]
            harness_str = entry["harness"].ljust(harness_width)
            sync_flag = "?" if entry["synced"] is None else "S" if entry["synced"] else " "
            date_str = str(entry["session_date"]) if entry.get("session_date") else "????"
            if signals and "grade" in entry:
                grade = entry["grade"]
                prod = "+" if entry["productive"] else "-"
                tools = entry["tool_calls"]
                commits = entry["git_commits"]
                errors = entry["error_count"]
                click.echo(
                    f"[{sync_flag}][{prod}] {date_str}  {harness_str}  grade={grade:.2f}"
                    f"  tools={tools} commits={commits} errors={errors}"
                    f"  {path_str}"
                )
            elif "signals_error" in entry:
                click.echo(
                    f"[{sync_flag}][?] {date_str}  {harness_str}"
                    f"  (signals error: {entry['signals_error']})  {path_str}"
                )
            else:
                click.echo(f"[{sync_flag}]   {date_str}  {harness_str}  {path_str}")
        if unsynced:
            synced_skipped = total_discovered - len(discovered)
            footer = (
                f" ({total_discovered} total, {synced_skipped} already synced)"
                if synced_skipped
                else ""
            )
        elif existing_paths is None:
            footer = ", sync status unknown (reader-only mode)"
        else:
            unsynced_count = sum(1 for e in discovered if not e["synced"])
            synced_count = len(discovered) - unsynced_count
            footer = f", {synced_count} synced, {unsynced_count} pending"
        span = "all time" if since_all else f"{start} to {today}"
        click.echo(f"\n{len(discovered)} session(s) found ({span})" + footer)


@cli.command()
@click.argument("path", type=click.Path(path_type=Path))  # type: ignore[type-var]
@click.option("--json", "as_json", is_flag=True, help="Output as JSON (default: human-readable)")
@click.option(
    "--messages-only",
    is_flag=True,
    help="Output only the messages array (implies --json)",
)
@click.option(
    "--include-reasoning",
    is_flag=True,
    help="Include recorded thinking or Codex summaries. May contain private text.",
)
def transcript(path: Path, as_json: bool, messages_only: bool, include_reasoning: bool) -> None:
    """Read a trajectory file and output a normalized session transcript.

    PATH is a gptme session directory or a JSONL file from gptme,
    Claude Code, Codex, Pi, agy, Grok or Copilot. The format is auto-detected.

    Use --json for the full stable machine-readable contract (schema_version,
    session metadata, and messages array). Use --messages-only for just the
    messages array (useful for piping into other tools).

    The JSON output is a stable, versioned contract (schema_version=1) that
    external consumers can depend on across harness updates.
    """
    from .search import strip_controls
    from .transcript import read_transcript

    if not path.is_file() and not (path / "conversation.jsonl").is_file():
        raise click.BadParameter(
            f"{path} not found or missing conversation.jsonl", param_hint="'PATH'"
        )

    try:
        t = read_transcript(path, include_reasoning=include_reasoning)
    except PermissionError:
        raise click.ClickException(f"cannot read {path}: permission denied")
    except UnicodeDecodeError:
        raise click.ClickException(f"{path} contains non-UTF-8 content")

    if messages_only:
        click.echo(json.dumps([m.to_dict() for m in t.messages], indent=2))
        return

    if as_json:
        click.echo(t.to_json())
        return

    # Human-readable summary. Every field comes from the log: one line each, no
    # terminal controls.
    def echo(line: str) -> None:
        click.echo(strip_controls(line.replace("\n", "\\n")))

    echo(f"Harness:      {t.harness}")
    echo(f"Session ID:   {t.session_id}")
    if t.session_name:
        echo(f"Session name: {t.session_name}")
    if t.project:
        echo(f"Project:      {t.project}")
    if t.model:
        echo(f"Model:        {t.model}")
    if t.started_at:
        echo(f"Started at:   {t.started_at}")
    if t.last_activity:
        echo(f"Last activity: {t.last_activity}")
    if t.file_modified_at:
        echo(f"File modified: {t.file_modified_at} (no message timestamps)")
    echo(f"Messages:     {len(t.messages)}")
    echo(f"Capabilities: {', '.join(t.capabilities) or 'none'}")
    echo(f"Schema:       v{t.schema_version}")

    if t.messages:
        click.echo("\nTranscript (first 5 messages):")
        for msg in t.messages[:5]:
            ts_str = f"[{msg.timestamp[:19]}] " if msg.timestamp else ""
            if msg.tool_name:
                echo(f"  {ts_str}{msg.role} → {msg.tool_name}({json.dumps(msg.tool_input or {})})")
            elif msg.role == "tool_result":
                content_preview = (msg.content or "")[:80]
                err_flag = " [ERROR]" if msg.is_error else ""
                echo(f"  {ts_str}tool_result{err_flag}: {content_preview}")
            else:
                content_preview = (msg.content or "")[:80]
                label = "reasoning" if msg.is_reasoning else msg.role
                echo(f"  {ts_str}{label}: {content_preview}")


@cli.command()
@click.argument("query")
@click.option(
    "--days",
    type=int,
    default=None,
    help="Only sessions from the last N days (default: all with an index, 30 without)",
)
@click.option(
    "--harness",
    type=click.Choice(["gptme", "claude-code", "codex", "copilot", "pi", "agy"]),
    default=None,
    help="Limit to a specific harness",
)
@click.option("--max-results", default=10, show_default=True, help="Max sessions to return")
@click.option("--case-sensitive", is_flag=True, help="Case-sensitive search (implies --scan)")
@click.option("--no-snippets", is_flag=True, help="Show only session IDs, no text excerpts")
@click.option("--json", "as_json", is_flag=True, help="Output JSON instead of formatted text")
@click.option(
    "--file", "file_path", default=None, help="Only show sessions that touched this file path"
)
@click.option(
    "--role",
    type=click.Choice(["user", "assistant", "system", "tool_result"]),
    default=None,
    help="Only match turns with this role (needs the index)",
)
@run_options
@click.option("--scan", is_flag=True, help="Ignore the index and scan transcripts for a substring")
def search(
    query: str,
    days: int | None,
    harness: str | None,
    max_results: int,
    case_sensitive: bool,
    no_snippets: bool,
    as_json: bool,
    file_path: str | None,
    role: str | None,
    kinds: tuple[str, ...],
    subagents: bool,
    scan: bool,
) -> None:
    """Search session transcripts for a query string.

    With an index (see 'gptme-sessions index') this is ranked full-text search
    over all indexed sessions: every word must occur in the same turn, and
    "quoted phrases" match in order. Each excerpt carries a citation
    (<session_id>:<seq>) that 'gptme-sessions read' accepts.

    Subagents are searched as sessions of their own. Eval runs are left out
    unless --kind asks for them.

    Without one, or with --scan or --case-sensitive, it is a substring scan of
    the last 30 days, ranked by recency then hit count.

    Use --file to narrow results to sessions that touched a specific file:

        gptme-sessions search "module not found" --days 30
        gptme-sessions search "refactor" --file src/mymodule.py
    """
    from .search import search_sessions, strip_controls
    from .session_index import IndexMissing, search_index, stale_index_note

    results = None
    needs_index = "--role" if role else "--kind" if kinds else "" if subagents else "--no-subagents"
    if not (scan or case_sensitive):
        note = stale_index_note()  # before the search: a rebuild may be swapped in
        try:
            found = search_index(
                query,
                harness=harness,
                days=days,
                max_results=max_results,
                role=role,
                file_path=file_path,
                kinds=chosen_kinds(kinds),
                subagents=subagents,
                allow_older=True,
            )
        except IndexMissing as exc:
            if needs_index:
                raise click.ClickException(str(exc))
            click.echo(f"{exc} (scanning instead)", err=True)
        else:
            results = found.results
            if note:
                click.echo(note, err=True)
            click.echo(
                f"Searched the index for {query!r} (updated {found.updated_at or 'never'})",
                err=True,
            )
            if found.coverage:
                click.echo(found.coverage.describe(), err=True)
            if found.partial:
                click.echo("No turn has every term; showing partial matches.", err=True)
    elif needs_index:
        raise click.UsageError(f"{needs_index} needs the index; drop --scan/--case-sensitive")

    if results is None:
        days = 30 if days is None else days
        msg = f"Searching {days}-day window for: {query!r}"
        if file_path:
            msg += f" (filtered to sessions touching {file_path!r})"
        click.echo(msg, err=True)
        results = search_sessions(
            query=query,
            harness=harness,
            days=days,
            max_results=max_results,
            case_sensitive=case_sensitive,
            file_path=file_path,
        )

    if as_json:
        import dataclasses

        click.echo(
            json.dumps(
                [
                    {
                        "session_id": r.session_id,
                        "harness": r.harness,
                        "path": r.path,
                        "hit_count": r.hit_count,
                        "started_at": r.started_at.isoformat() if r.started_at else None,
                        "summary": r.summary,
                        "kind": r.kind,
                        "parent_session_id": r.parent_session_id,
                        "snippets": [dataclasses.asdict(s) for s in r.snippets],
                    }
                    for r in results
                ],
                indent=2,
            )
        )
        return

    if not results:
        click.echo("No sessions found.")
        return

    click.echo(f"\nFound {len(results)} session(s):\n")
    for r in results:
        harness_label = f"[{r.harness}]"
        header = f"  {r.display_date}  {harness_label}  {r.session_id}  ({r.hit_count} hit(s))"
        if r.kind in ("eval", "test"):
            header += f"  {r.kind}"
        if r.parent_session_id:
            header += f"  parent: {r.parent_session_id}"
        click.echo(strip_controls(header))
        if r.summary:
            click.echo(f"    {strip_controls(r.summary)}")
        if not no_snippets:
            for s in r.snippets:
                role_label = s.role.upper()[:4]
                cite = f"{s.citation}  " if s.citation else ""
                click.echo(strip_controls(f"    {cite}[{role_label}] {s.text}"))
        click.echo()


for _command in index_commands:
    cli.add_command(_command)
cli.add_command(active)
cli.add_command(launch_command)
cli.add_command(seal_command)
cli.add_command(prune_command)


def main() -> int:
    """Entry point for console_scripts (backward-compatible wrapper).

    Uses standalone_mode=False so Click returns instead of calling sys.exit(),
    preserving the return-code contract expected by callers and tests.
    """
    try:
        result = cli(standalone_mode=False)
        if isinstance(result, int):
            return result
    except SystemExit as e:
        return int(e.code) if e.code else 0
    except click.exceptions.ClickException as e:
        e.show()
        return int(e.exit_code)
    return 0


if __name__ == "__main__":
    # Record decorators register on the canonically imported reader CLI group.
    from gptme_sessions.reader_cli import main as _main

    sys.exit(_main())
