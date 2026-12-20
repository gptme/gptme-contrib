"""``gptme-sessions active``: what is running right now."""

from __future__ import annotations

import json
import os

import click

from .active import (
    ACTIVE_HARNESSES,
    DEFAULT_ACTIVE_WINDOW,
    ProcessTableError,
    WaitingPatternError,
    find_active_sessions,
    short_session_id,
)


class _PathSepString(click.ParamType):
    """String that splits env values on ``os.pathsep``, never whitespace.

    Click's default STRING type uses ``str.split()`` for ``multiple=True``
    env vars, so ``admit-after-slot.py --wait`` would become two regexes.
    """

    name = "text"
    envvar_list_splitter = os.pathsep

    def convert(self, value: str, param: click.Parameter | None, ctx: click.Context | None) -> str:
        return value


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
    type=_PathSepString(),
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
    patterns = tuple(p for p in waiting_patterns if p)
    try:
        report = find_active_sessions(harnesses or None, active_window, patterns)
    except (ProcessTableError, WaitingPatternError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2))
        return
    for s in report.sessions:
        sid = short_session_id(s.session_id or "?")
        extra = f" (+{len(s.subagents)} subagents)" if s.subagents else ""
        click.echo(
            f"{s.harness:<12} {sid:<8} pid={s.pid:<8} {s.model or '-':<24} "
            f"{s.state or '-':<6} {s.cwd or '-'}{extra}"
        )
    suffix = f" (+{report.subagent_count} active subagents)" if report.subagent_count else ""
    click.echo(f"sessions: {len(report.sessions)}{suffix}")
    if report.waiting:
        click.echo(f"waiting: {len(report.waiting)}")
