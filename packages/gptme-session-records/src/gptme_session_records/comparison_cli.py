"""CLI for per-session and root-run cross-harness comparison."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

from .record import SessionRecord
from .store import SessionStore


@click.command("compare")
@click.option("--since", default="14d", help="Include records since this window, or all.")
@click.option("--harness", default=None, help="Restrict to one harness.")
@click.option(
    "--roll-up", is_flag=True, help="One row per root, including its recorded descendants."
)
@click.option(
    "--pricing",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON model rates: input/cache_read/output USD per million; optional long_context tier.",
)
@click.option(
    "--subscription-monthly-usd",
    type=click.FloatRange(min=0),
    default=None,
    help="Plan price for the selected Codex sessions, assumed to share one account.",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Output full metrics and per-tool counts as JSON."
)
@click.pass_context
def compare(
    ctx: click.Context,
    since: str,
    harness: str | None,
    roll_up: bool,
    pricing: Path | None,
    subscription_monthly_usd: float | None,
    as_json: bool,
) -> None:
    """Compare session usage, tools and three distinct cost measures.

    Run sync --signals first to backfill existing records. Unknown coverage is
    null, never zero. Nested code-mode tool counts are static call sites.
    """
    from .comparison import compare_records, validate_prices
    from .cli import _parse_since, _parse_record_datetime

    try:
        prices = validate_prices(json.loads(pricing.read_text(encoding="utf-8"))) if pricing else {}
        records = list(
            SessionStore(sessions_dir=ctx.obj["sessions_dir"]).iter_all(include_archives=True)
        )
        days = _parse_since(since)
        cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days is not None else None

        def selected(r: SessionRecord) -> bool:
            when = _parse_record_datetime(r.timestamp) or datetime.min.replace(tzinfo=timezone.utc)
            return (cutoff is None or when >= cutoff) and (not harness or r.harness == harness)

        if roll_up:
            # Filter by each run's root: a child that starts after the cutoff (or runs
            # on another harness) must not be promoted to a root row with partial totals.
            by_id = {r.session_id: r for r in records}
            # A Claude team lead owns its teammates by transcript path, not parent id.
            lead_of: dict[str, SessionRecord] = {}
            for r in records:
                for child in (r.comparison_metrics or {}).get("embedded_children") or []:
                    if child.get("trajectory_path"):
                        lead_of.setdefault(str(Path(child["trajectory_path"]).resolve()), r)

            def parent_of(r: SessionRecord) -> SessionRecord | None:
                if r.parent_session_id in by_id:
                    return by_id[r.parent_session_id]
                path = str(Path(r.trajectory_path).resolve()) if r.trajectory_path else ""
                return lead_of.get(path)

            def root_of(r: SessionRecord) -> SessionRecord:
                seen = {r.session_id}
                while (up := parent_of(r)) is not None and up.session_id not in seen:
                    r = up
                    seen.add(r.session_id)
                return r

            records = [r for r in records if selected(root_of(r))]
        else:
            records = [r for r in records if selected(r)]
        rows = compare_records(
            records, roll_up=roll_up, prices=prices, monthly_usd=subscription_monthly_usd
        )
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    notes = [
        "Unknown metrics/costs are null; sync --signals backfills old records.",
        "Nested tool counts are static call sites, not executed runtime counts.",
        "Default pricing uses gptme-usage; --pricing supplies exact model rates and long-context tiers.",
    ]
    if subscription_monthly_usd is not None:
        notes.append(
            "Subscription equivalent assumes one Codex account and only the selected population; weekly quota deltas are apportioned by active sessions' list-price share. Whole-percent quota is coarse; missing windows/resets/prices stay unknown."
        )
    if as_json:
        click.echo(json.dumps({"sessions": rows, "notes": notes}, indent=2))
        return
    click.echo(
        "Session             Harness        Children   Input       Output     Wall(s)  Billed $   List $    Sub eq $"
    )

    def amount(value: float | None) -> str:
        return "?" if value is None else f"{value:.4f}"

    for row in rows:
        click.echo(
            f"{row['session_id']:<19} {row['harness'] or '?':<14} {row['subagent_count']:>8} {str(row['input_tokens']):>11} {str(row['output_tokens']):>10} {str(row['wall_seconds']):>9} {amount(row['billed_usd']):>9} {amount(row['list_price_usd']):>9} {amount(row['subscription_equivalent_usd']):>9}"
        )
        if row["tools"]:
            click.echo("  tools: " + json.dumps(row["tools"], sort_keys=True))
    for note in notes:
        click.echo(note)
