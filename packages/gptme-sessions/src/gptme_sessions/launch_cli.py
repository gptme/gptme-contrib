"""CLI wrapper for recording direct agent launches."""

from __future__ import annotations

from pathlib import Path

import click

from .launch import run_launch


@click.command("launch", short_help="Run a command and record verifiable launch evidence.")
@click.option(
    "--ledger",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to the launch JSONL ledger (default: $GPTME_SESSIONS_LAUNCH_LEDGER or XDG data dir).",
)
@click.option(
    "--host",
    default=None,
    help="Target host name (defaults to the local host).",
)
@click.option(
    "--caller-harness",
    default=None,
    help="Override detected caller harness.",
)
@click.option(
    "--caller-session-id",
    default=None,
    help="Override detected caller session ID.",
)
@click.option(
    "--child-harness",
    default=None,
    help="Override detected child harness.",
)
@click.option(
    "--child-session-id",
    default=None,
    help="Override detected child session ID.",
)
@click.option(
    "--no-persistence",
    "persistence_off",
    is_flag=True,
    default=None,
    help="Mark the launched child as running with transcript persistence disabled.",
)
@click.option(
    "--only-agents",
    is_flag=True,
    default=False,
    help="Record only agent launches (a known harness, also behind ssh HOST, "
    "nohup, env, timeout, nice or setsid); "
    "run any other command without a ledger row.",
)
@click.argument("cmd", nargs=-1, required=True, type=click.UNPROCESSED)
@click.pass_context
def launch_command(
    ctx: click.Context,
    ledger: Path | None,
    host: str | None,
    caller_harness: str | None,
    caller_session_id: str | None,
    child_harness: str | None,
    child_session_id: str | None,
    persistence_off: bool | None,
    only_agents: bool,
    cmd: tuple[str, ...],
) -> None:
    """Run CMD as a child process and record start/end launch events.

    Pass ``--`` before CMD so flags meant for the child are not parsed by
    ``gptme-sessions launch``::

        gptme-sessions launch -- claude -p "hello" --session-id <uuid>
    """
    ctx.exit(
        run_launch(
            cmd,
            ledger_path=ledger,
            host=host,
            caller_harness=caller_harness,
            caller_session_id=caller_session_id,
            child_harness=child_harness,
            child_session_id=child_session_id,
            persistence_off=persistence_off,
            only_agents=only_agents,
        )
    )
