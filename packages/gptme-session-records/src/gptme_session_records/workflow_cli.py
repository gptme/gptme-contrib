"""Find recurring workflows: per-session opening asks, then cadence per label.

``asks`` emits one row per top-level session with its opening human ask. Rows
contain private text, so the output is meant for local labeling (by a person,
rules or a model), not for sharing. ``cadence`` reads labeled rows and reports
how regularly each label recurs and whether it is overdue by its own rhythm.
Labeling stays outside this package because taxonomies are personal.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TextIO
from statistics import median, pstdev

import click

from .analysis_inputs import DISCOVER, discover_paths, selected_inputs
from .prompts import read_prompts
from gptme_sessions.search import strip_controls

COMMAND = re.compile(r"<command-name>/?([\w:.-]+)</command-name>")


def _invocations(rows: list[dict]) -> list[str]:
    """Slash commands and skills the session invoked, in first-use order."""
    found: dict[str, None] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        msg = r.get("message") or r.get("payload") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            for name in COMMAND.findall(content):
                found.setdefault("/" + name)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    for name in COMMAND.findall(block["text"]):
                        found.setdefault("/" + name)
                elif block.get("type") == "tool_use" and block.get("name") == "Skill":
                    skill = (block.get("input") or {}).get("skill")
                    if isinstance(skill, str):
                        found.setdefault("skill:" + skill)
    return list(found)


def _cwd(rows: list[dict]) -> str | None:
    for r in rows:
        if not isinstance(r, dict):
            continue
        cwd = r.get("cwd")
        payload = r.get("payload")
        if cwd is None and r.get("type") == "session_meta" and isinstance(payload, dict):
            cwd = payload.get("cwd")
        if isinstance(cwd, str):
            return cwd
    return None


def _clip(text: str, limit: int) -> str:
    text = " ".join(strip_controls(COMMAND.sub("", text)).split())
    return text[:limit]


def session_asks(
    paths: Iterable[Path],
    harness: str | None,
    *,
    max_chars: int = 300,
    later: int = 2,
    include_unattributed: bool = False,
    excluded: Counter[str] | None = None,
) -> Iterator[dict]:
    """Yield the opening ask of each top-level session with human input.

    ``attribution`` is ``human`` when the harness marked the input (or it was
    typed), ``unattributed`` when the format carries no origin at all (gptme,
    older Claude Code). Sessions without human input are counted, not yielded.
    """
    excluded = excluded if excluded is not None else Counter()
    for path, fmt, rows in selected_inputs(paths, harness, excluded):
        prompts = [p for p in read_prompts(rows, fmt, excluded) if p.text]
        asks = [p for p in prompts if p.source in ("human", "likely")]
        attribution = "human"
        if not asks and include_unattributed:
            asks = [p for p in prompts if p.source == "unknown"]
            attribution = "unattributed"
        if not asks:
            # The reader already counts automation/injected inputs in `excluded`;
            # what remains here is unattributed text or no human input at all.
            unattributed = any(p.source == "unknown" for p in prompts)
            excluded["unattributed" if unattributed else "no_human_input"] += 1
            continue
        first = asks[0]
        yield {
            "harness": first.harness,
            "path": str(path),
            "cwd": _cwd(rows),
            "start": first.timestamp,
            "end": asks[-1].timestamp,
            "attribution": attribution,
            "asks": len(asks),
            "words": sum(len(p.text.split()) for p in asks),
            "invocations": _invocations(rows),
            "first_ask": _clip(first.text, max_chars),
            "later_asks": [_clip(p.text, max_chars // 2) for p in asks[1 : 1 + later]],
        }


def _day(value: object) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return stamp.date()


CADENCES = (("daily", 1.5), ("weekly", 10), ("biweekly", 20), ("monthly", 45), ("quarterly", 120))


def label_cadence(days: list[date], today: date, min_days: int = 3) -> dict:
    """Recurrence stats for one label from the days it occurred on."""
    active = sorted(set(days))
    gaps = [(b - a).days for a, b in zip(active, active[1:])]
    stats: dict = {
        "sessions": len(days),
        "active_days": len(active),
        "first": active[0].isoformat(),
        "last": active[-1].isoformat(),
        "days_since_last": (today - active[-1]).days,
        "weeks": len({d.isocalendar()[:2] for d in active}),
        "months": len({(d.year, d.month) for d in active}),
    }
    if len(active) < min_days:
        stats["cadence"] = "sporadic"
        return stats
    typical = median(gaps)
    # Coefficient of variation of the gaps: near 0 is clockwork, above 1 is bursty.
    spread = pstdev(gaps) / typical if typical else None
    stats["median_gap_days"] = typical
    stats["gap_cv"] = round(spread, 2) if spread is not None else None
    stats["cadence"] = next((name for name, limit in CADENCES if typical <= limit), "rare")
    if spread is not None and spread > 1.5:
        stats["cadence"] = "bursty"
    stats["overdue"] = stats["cadence"] != "bursty" and stats["days_since_last"] > max(
        2 * typical, typical + 7
    )
    return stats


def _labels(value: object) -> list[str]:
    """A label field may be one string or a list of strings; anything else is skipped."""
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, str) and item]


def cadence_report(
    rows: Iterable[object],
    label_field: str,
    today: date,
    min_days: int = 3,
    skipped: Counter[str] | None = None,
) -> list[dict]:
    skipped = skipped if skipped is not None else Counter()
    by_label: dict[str, list[date]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict):
            skipped["not_an_object"] += 1
            continue
        labels = _labels(row.get(label_field))
        day = _day(row.get("start") or row.get("date"))
        if day is None or not labels:
            skipped["undated" if day is None else "unlabeled"] += 1
            continue
        for label in labels:
            by_label[label].append(day)
    report = [
        {"label": label, **label_cadence(days, today, min_days)} for label, days in by_label.items()
    ]
    return sorted(report, key=lambda r: (-r["active_days"], r["label"]))


@click.command("asks")
@click.argument("paths", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option("--days", type=click.IntRange(1, 36500), default=30, show_default=True)
@click.option("--harness", type=click.Choice(list(DISCOVER)))
@click.option("--max-chars", type=click.IntRange(0, 5000), default=300, show_default=True)
@click.option("--later", type=click.IntRange(0, 10), default=2, show_default=True)
@click.option(
    "--include-unattributed",
    is_flag=True,
    help="Keep sessions whose format has no input origin (gptme, older Claude Code).",
)
def asks_cmd(
    paths: tuple[Path, ...],
    days: int,
    harness: str | None,
    max_chars: int,
    later: int,
    include_unattributed: bool,
) -> None:
    """Emit JSONL: one row per session with its opening human ask (private text).

    Label the rows (e.g. add a "workflow" field), then run ``cadence`` on them.
    """
    excluded: Counter[str] = Counter()
    count = 0
    for row in session_asks(
        paths or discover_paths(days, harness),
        harness,
        max_chars=max_chars,
        later=later,
        include_unattributed=include_unattributed,
        excluded=excluded,
    ):
        click.echo(json.dumps(row, ensure_ascii=False))
        count += 1
    click.echo(json.dumps({"sessions": count, "excluded": dict(excluded)}), err=True)


@click.command("cadence")
@click.argument("rows_file", type=click.File("r"), default="-")
@click.option("--label", "label_field", default="workflow", show_default=True)
@click.option("--min-days", type=click.IntRange(2, 100), default=3, show_default=True)
@click.option(
    "--today",
    "today_d",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Reference date (YYYY-MM-DD); default today (UTC).",
)
@click.option("--json", "as_json", is_flag=True)
def cadence_cmd(
    rows_file: TextIO, label_field: str, min_days: int, today_d: datetime | None, as_json: bool
) -> None:
    """Recurrence per label from labeled JSONL rows (fields: start/date and LABEL).

    A label is overdue when the time since it last occurred exceeds twice its
    typical gap (and at least a week more). Bursty labels are never overdue.
    """
    today = today_d.date() if today_d else datetime.now(timezone.utc).date()
    skipped: Counter[str] = Counter()
    rows: list[object] = []
    for line in rows_file:
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                skipped["invalid_json"] += 1
    report = cadence_report(rows, label_field, today, min_days, skipped)
    if skipped:
        click.echo(json.dumps({"skipped": dict(skipped)}), err=True)
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"{'label':34} {'days':>4} {'wks':>3} {'gap':>5} {'cv':>5} {'since':>5}  cadence")
    for r in report:
        gap = r.get("median_gap_days")
        cv = r.get("gap_cv")
        flag = "  OVERDUE" if r.get("overdue") else ""
        click.echo(
            f"{r['label'][:34]:34} {r['active_days']:>4} {r['weeks']:>3} "
            f"{'' if gap is None else f'{gap:g}':>5} {'' if cv is None else cv:>5} "
            f"{r['days_since_last']:>5}  {r['cadence']}{flag}"
        )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(asks_cmd())
