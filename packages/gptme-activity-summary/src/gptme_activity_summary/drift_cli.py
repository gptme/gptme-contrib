"""Local-only drift command; no model, notification or state writes."""

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import click

from .agent_aw_data import fetch_agent_activity
from .aw_data import fetch_aw_activity
from .drift import detect_drift, load_intents


@click.command()
@click.option(
    "--intents", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True
)
@click.option("--days", type=click.IntRange(3, 31), default=3, show_default=True)
@click.option(
    "--end",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Last complete UTC day (default: yesterday; ends more than two days old abstain)",
)
@click.option(
    "--source", type=click.Choice(["window", "agent-session"]), default="window", show_default=True
)
@click.option("--aw-host", help="AW bucket metadata hostname")
@click.option("--workspace", help="Exact agent workspace label (agent-session source only)")
@click.option("--limit", type=click.IntRange(1, 3), default=2, show_default=True)
@click.option("--format", "output_format", type=click.Choice(["json", "text"]), default="json")
def drift(
    intents: Path,
    days: int,
    end: datetime | None,
    source: str,
    aw_host: str | None,
    workspace: str | None,
    limit: int,
    output_format: str,
) -> None:
    """Compare dated intentions with complete UTC days of AW category time.

    Abstentions are explicit. Candidate findings are questions, with daily
    evidence; they do not prove task completion or measure productivity.
    """
    if source == "agent-session" and (not aw_host or not workspace):
        raise click.UsageError("agent-session requires --aw-host and --workspace")
    if source == "window" and workspace is not None:
        raise click.UsageError("--workspace only applies to agent-session")
    try:
        ledger = load_intents(intents)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    today = datetime.now(timezone.utc).date()
    end_day = end.date() if end else today - timedelta(days=1)
    if end_day >= today:
        raise click.UsageError("--end must be a complete UTC day before today")
    start = end_day - timedelta(days=days - 1)
    observations = []
    for i in range(days):
        day = start + timedelta(days=i)
        observations.append(
            fetch_agent_activity(
                day,
                hostname=aw_host,
                workspace=workspace,
                vocabulary_days=30 if day == end_day else 0,
            )
            if source == "agent-session" and aw_host and workspace
            else fetch_aw_activity(day, day, hostname=aw_host)
        )
    if source == "agent-session" and aw_host and workspace:
        # One scoped lookback supplies the known vocabulary, independently of
        # whether a category received any time during the evaluated days.
        latest = observations[-1]
        for observation in observations:
            observation.known_categories = latest.known_categories if latest.available else None
    report = detect_drift(ledger, observations, today=today, limit=limit)
    payload = {
        "status": report.status,
        "start": start,
        "end": end_day,
        "time_basis": source,
        **asdict(report),
    }
    if output_format == "json":
        click.echo(json.dumps(payload, indent=2, default=str, allow_nan=False))
    elif report.findings:
        for finding in report.findings:
            click.echo(f"[{finding.intent_id}] {finding.question}")
            click.echo(f"  {finding.hostname}; {finding.time_basis} time")
            for evidence in finding.evidence:
                click.echo(
                    f"  {evidence.day}: {evidence.matched_seconds:.0f}/{evidence.total_seconds:.0f}s "
                    f"({evidence.observed_share:.1%}); largest category: {evidence.dominant_category}"
                )
    elif not report.abstentions:
        click.echo("Silent: no sustained shortfall for an applicable intention.")
    if output_format == "text":
        for reason in report.abstentions:
            click.echo(f"Abstained: {reason}")
