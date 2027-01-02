"""Text output and shared options of ``stats`` and ``runs``."""

from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from typing import TextIO

import click

from .record import SessionRecord

_HOME_RE = re.compile(r"^(?:/home/[^/]+|/Users/[^/]+|/root)(?=/|$)")


def project_label(project: str) -> str:
    """A project's path relative to the home directory.

    The same folder on two machines gets one label, and two folders that only
    share a last component (``workspace``, ``cwd``) keep their own.
    """
    return _HOME_RE.sub("~", project.rstrip("/") or "/")


def project_contains(project: str | None, text: str) -> bool:
    """Whether a project's path contains ``text``, in any form a user has at hand.

    That is the stored path, a label copied from a table (``~/app``, or cut as
    ``…/app``), or ``~/app`` after the shell turned it into this machine's home.
    """
    if not project:
        return False
    return text in project or _HOME_RE.sub("~", text.lstrip("…")) in project_label(project)


def summary_options(func):  # type: ignore[no-untyped-def,unused-ignore]
    """Decorator for commands that print breakdown tables."""
    for option in reversed(
        [
            click.option(
                "--top",
                type=click.IntRange(min=0),
                default=10,
                show_default=True,
                help="Rows per table, largest groups first (0: all)",
            ),
            click.option(
                "--exclude-project",
                "exclude_projects",
                multiple=True,
                help="Leave out projects whose path contains this text (repeatable)",
            ),
        ]
    ):
        func = option(func)
    return func


def without_projects(
    records: list[SessionRecord], excluded: tuple[str, ...]
) -> tuple[list[SessionRecord], int]:
    """The records outside the excluded projects, and how many were left out."""
    kept = [r for r in records if not any(project_contains(r.project, t) for t in excluded)]
    return kept, len(records) - len(kept)


#: Group names that say nothing when they are the only one.
_NO_LABEL = {"null", "unknown", "unbound"}

_LABEL_WIDTH = 48


def _says_something(groups: dict[str, dict] | None) -> bool:
    return bool(groups) and not set(groups or ()) <= _NO_LABEL


def _fit_label(label: str) -> str:
    """Shorten a long label from the left: the end of a path identifies it."""
    return label if len(label) <= _LABEL_WIDTH else "…" + label[1 - _LABEL_WIDTH :]


def _fmt_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _write_groups(
    out: TextIO,
    title: str,
    groups: dict[str, dict],
    top: int | None,
    notes: dict[str, str] | None = None,
) -> None:
    """One table, largest group first, cut after ``top`` rows."""
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    shown = ranked[:top] if top else ranked
    width = max(24, *(len(_fit_label(k)) for k, _ in shown))
    out.write(f"{title + ':':<{width + 2}}  sessions  productive\n")
    for key, g in shown:
        note = (notes or {}).get(key, "")
        line = (
            f"  {_fit_label(key):<{width}}  {g['total']:>8}  "
            f"{g['productive']:>5}  {g['rate']:>4.0%}  {note}"
        )
        out.write(line.rstrip() + "\n")
    rest = ranked[len(shown) :]
    if rest:
        sessions = sum(g["total"] for _, g in rest)
        out.write(f"  … {len(rest)} more with {sessions} session(s) (stats --top 0 shows all)\n")
    out.write("\n")


def _harness_notes(by_harness_model: dict[str, dict]) -> dict[str, str]:
    """Where each model ran, e.g. ``codex 172, gptme 3``. Empty for one harness."""
    ran_in: dict[str, list[tuple[int, str]]] = {}
    harnesses = set()
    for key, g in by_harness_model.items():
        harness, model = key.split("×", 1)
        harnesses.add(harness)
        ran_in.setdefault(model, []).append((g["total"], harness))
    if len(harnesses) < 2:
        return {}
    return {
        model: ", ".join(
            harness if len(runs) == 1 else f"{harness} {n}"
            for n, harness in sorted(runs, key=lambda r: (-r[0], r[1]))
        )
        for model, runs in ran_in.items()
    }


def format_stats(stats: dict, out: TextIO | None = None, top: int | None = 10) -> None:
    """Pretty-print session statistics, at most ``top`` rows a table (0: all)."""
    out = out or sys.stdout
    total = stats.get("total", 0)
    if total == 0:
        out.write("No session records found.\n")
        return

    # A session without a commit or another deliverable is "noop", and that
    # includes every answered question, so this share is not a success rate.
    out.write(
        f"Sessions: {total} total, {stats['productive']} productive "
        f"({stats.get('success_rate', 0):.0%}), {stats.get('noop', 0)} noop\n"
    )
    violated = stats.get("violated_policy", 0)
    if violated:
        out.write(f"  Policy violations: {violated} session(s)\n")

    dur = stats.get("duration", {})
    if dur:
        # Not the average or the sum: a session left open overnight swamps both.
        out.write(
            f"Duration: median {_fmt_duration(dur['median'])}, "
            f"90% under {_fmt_duration(dur['p90'])} "
            f"(start to end with idle time, {dur['count']} sessions)\n"
        )
    out.write("\n")

    if stats.get("by_harness"):
        _write_groups(out, "By harness", stats["by_harness"], top)
    if stats.get("by_model"):
        notes = _harness_notes(stats.get("by_harness_model", {}))
        _write_groups(out, "By model", stats["by_model"], top, notes)
    if stats.get("by_project"):
        _write_groups(out, "By project", stats["by_project"], top)
    if _says_something(stats.get("by_run_type")):
        _write_groups(out, "By run type", stats["by_run_type"], top)
        # Only when both dimensions have 2+ distinct values
        if len(stats["by_run_type"]) >= 2 and len(stats.get("by_model", {})) >= 2:
            _write_groups(out, "By model × run type", stats["by_model_run_type"], top)


def _bar(count: int, largest: int, width: int = 40) -> str:
    """A bar in proportion to the largest count, one ``#`` each while they fit."""
    if count <= 0:
        return ""
    return "#" * max(1, round(count * min(1, width / largest)))


def _with_empty_days(daily: dict[str, int]) -> dict[str, int]:
    """Fill the days without a run, so that a gap is visible."""
    try:
        days = sorted(date.fromisoformat(d) for d in daily)
    except ValueError:
        return daily
    span = (days[-1] - days[0]).days + 1
    if span > 92:  # one stray old record must not print years of zeros
        return daily
    every_day = ((days[0] + timedelta(days=i)).isoformat() for i in range(span))
    return {d: daily.get(d, 0) for d in every_day}


def _write_noop_rates(out: TextIO, title: str, groups: dict[str, dict], top: int | None) -> None:
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    shown = ranked[:top] if top else ranked
    out.write(f"{title}:\n")
    for key, v in shown:
        out.write(f"  {key:15s}  {v['noop']:3d}/{v['total']:3d}  ({v['rate']:.0%})\n")
    if len(ranked) > len(shown):
        out.write(f"  … {len(ranked) - len(shown)} more (runs --top 0 shows all)\n")
    out.write("\n")


def format_run_analytics(analytics: dict, out: TextIO | None = None, top: int | None = 10) -> None:
    """Pretty-print run analytics, at most ``top`` rows a breakdown (0: all)."""
    out = out or sys.stdout
    total = analytics.get("total", 0)
    if total == 0:
        out.write("No session records found.\n")
        return

    out.write(f"Run Analytics ({total} sessions)\n")
    out.write("=" * 50 + "\n\n")

    # Duration distribution
    dist = analytics.get("duration_distribution", {})
    if dist:
        out.write("Duration distribution:\n")
        largest = max(dist.values())
        for bucket, count in dist.items():
            bar = _bar(count, largest)
            pct = count / total * 100
            out.write(f"  {bucket:>7s}  {count:4d}  ({pct:4.1f}%)  {bar}".rstrip() + "\n")
        out.write("\n")

    if "noop_share" in analytics:
        noops = sum(v["noop"] for v in analytics.get("noop_by_dispatch_source", {}).values())
        out.write(f"NOOP share: {noops}/{total} ({analytics['noop_share']:.0%})\n\n")

    cs = analytics.get("class_share")
    if cs:
        share = "n/a" if cs["share"] is None else f"{cs['share']:.0%}"
        out.write(
            f"Non-worthwhile share ({', '.join(cs['classes'])}): "
            f"{cs['non_worthwhile']}/{cs['classified']} ({share}), "
            f"coverage {cs['classified']}/{cs['total']} ({cs['coverage']:.0%})\n\n"
        )

    # A breakdown with nothing but "unknown" repeats the share above.
    for title, field in (
        ("NOOP rate by run type", "noop_by_run_type"),
        ("NOOP rate by dispatch source", "noop_by_dispatch_source"),
        ("NOOP rate by launch binding", "noop_by_bound"),
    ):
        groups = analytics.get(field, {})
        if _says_something(groups):
            _write_noop_rates(out, title, groups, top)

    # Short runs
    short = analytics.get("short_runs", {})
    if short:
        if set(short) <= _NO_LABEL:
            out.write(f"Short runs (<2min): {sum(short.values())}\n\n")
        else:
            out.write("Short runs (<2min) by type:\n")
            for rt, count in sorted(short.items(), key=lambda x: -x[1]):
                out.write(f"  {rt:15s}  {count:3d}\n")
            out.write("\n")

    # Daily counts
    daily = analytics.get("daily_counts", {})
    if daily:
        out.write("Daily run counts:\n")
        largest = max(daily.values())
        for day, count in _with_empty_days(daily).items():
            out.write(f"  {day}  {count:4d}  {_bar(count, largest)}".rstrip() + "\n")
        out.write("\n")

    # Model × outcome
    model = analytics.get("model_outcome", {})
    if model:
        ranked = sorted(model.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
        shown = ranked[:top] if top else ranked
        width = max(12, *(len(_fit_label(m)) for m, _ in shown))
        out.write("Model × outcome:\n")
        for m, v in shown:
            out.write(
                f"  {_fit_label(m):<{width}}  {v['productive']:4d} productive, "
                f"{v['noop']:4d} noop  ({v['rate']:.0%} productive)\n"
            )
        if len(ranked) > len(shown):
            out.write(f"  … {len(ranked) - len(shown)} more (runs --top 0 shows all)\n")
