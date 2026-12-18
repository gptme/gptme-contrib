"""``gptme-sessions active``: what is running right now."""

from __future__ import annotations

import json
import os

import click
from click.core import ParameterSource

from .active import (
    ACTIVE_HARNESSES,
    DEFAULT_ACTIVE_WINDOW,
    ProcessTableError,
    WaitingPatternError,
    find_active_sessions,
)


@click.command()
@click.option(
    "--harness",
    "harnesses",
    type=click.Choice(ACTIVE_HARNESSES),
    multiple=True,
    help="Limit to a harness (repeatable; default: all)",
)
@click.option(
    "--active-window",
    type=float,
    default=DEFAULT_ACTIVE_WINDOW,
    show_default=True,
    help="Seconds since a subagent transcript's last write that still counts as active",
)
@click.option(
    "--waiting-pattern",
    "waiting_patterns",
    multiple=True,
    envvar="GPTME_SESSIONS_WAITING_PATTERNS",
    help="Regex on the command line of queued/slot-waiting dispatchers; reported under "
    "'waiting', never counted as sessions. Repeatable; env var is os.pathsep-separated.",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def active(
    harnesses: tuple[str, ...],
    active_window: float,
    waiting_patterns: tuple[str, ...],
    as_json: bool,
) -> None:
    """List running agent sessions (one row per top-level session).

    A live harness process is mapped to its session through the Claude Code
    registry, ``--session-id``/``--resume`` in argv, or its open trajectory file.
    Subagents nest under their parent session instead of adding rows.

    \b
        gptme-sessions active
        gptme-sessions active --harness claude-code --json
    """
    # Click delivers the env var as one string; split only that, never CLI args
    # (`--waiting-pattern '(?:wait|queue)-slot'` contains `:` / os.pathsep).
    ctx = click.get_current_context()
    if ctx.get_parameter_source("waiting_patterns") == ParameterSource.ENVIRONMENT:
        patterns = tuple(p for raw in waiting_patterns for p in raw.split(os.pathsep) if p)
    else:
        patterns = tuple(p for p in waiting_patterns if p)
    try:
        report = find_active_sessions(harnesses or None, active_window, patterns)
    except (ProcessTableError, WaitingPatternError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2))
        return
    for s in report.sessions:
        sid = (s.session_id or "?")[:8]
        extra = f" (+{len(s.subagents)} subagents)" if s.subagents else ""
        click.echo(
            f"{s.harness:<12} {sid:<8} pid={s.pid:<8} {s.model or '-':<24} "
            f"{s.state or '-':<6} {s.cwd or '-'}{extra}"
        )
    suffix = f" (+{report.subagent_count} active subagents)" if report.subagent_count else ""
    click.echo(f"sessions: {len(report.sessions)}{suffix}")
    if report.waiting:
        click.echo(f"waiting: {len(report.waiting)}")
