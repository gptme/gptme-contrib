"""CLI entry point for gptme-sessions."""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, TextIO, cast

import click

from .discovery import (
    ROOT_ENV_HELP,
    discover_harness_sessions,
    parse_root_specs,
    extract_cc_cwd,
    extract_cc_model,
    extract_project,
    extract_session_name,
    parse_gptme_config,
    session_date_from_path,
    session_datetime_from_path,
)
from . import attribution
from .index_cli import index_commands
from .post_session import (
    VALID_AB_GROUPS,
    VALID_CONTEXT_TIERS,
    VALID_REASONING_PROFILES,
    check_reasoning_effort,
    post_session,
)
from .replay import (
    ToolResultsMode,
    render_replay,
    resolve_replay_target,
    resolve_session_record_prefix,
)
from .record import (
    ANNOTATABLE_FIELDS,
    ATTEMPT_KINDS,
    DISPATCH_KINDS,
    SessionRecord,
    normalize_run_type,
    trajectory_revision_for,
)
from .pi import PI_EXTRACTION_SCHEMA_VERSION, PiSessionFormatError
from .session_rows import class_share, load_session_rows_all, report_rows
from .repo_commits import (
    lift_foreign_exclusions,
    prune_excluded_deliverables,
    strip_excluded_deliverables,
)
from .signals import extract_from_path
from .trajectory_identity import TrajectoryIdentityError, validate_claude_trajectory
from .accepted_yield import (
    compute_accepted_yield,
    format_accepted_yield,
    read_outcome_files,
)
from .store import (
    SessionStore,
    compute_run_analytics,
    format_run_analytics,
    format_stats,
)

logger = logging.getLogger(__name__)

HARNESS_CHOICES = ["gptme", "claude-code", "codex", "copilot-cli"]
# Pi can already be recorded from an explicitly supplied native trajectory.
# Automatic Pi discovery remains a separate retention slice.
POST_SESSION_HARNESS_CHOICES = [*HARNESS_CHOICES, "pi", "agy"]

# Maps usage dict keys (from extract_from_path) to SessionRecord field names.
_USAGE_FIELD_MAP: dict[str, str] = {
    "model": "model",
    "provider": "provider",
    "cost": "cost_usd",
    "stop_reason": "stop_reason",
    "total_tokens": "token_count",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_creation_tokens": "cache_creation_tokens",
    "cache_creation_1h_tokens": "cache_creation_1h_tokens",
    "cache_read_tokens": "cache_read_tokens",
    "sys_prompt_tokens": "sys_prompt_tokens",
    "context_peak_tokens": "context_peak_tokens",
    "context_window": "context_window",
    "sys_prompt_bytes": "sys_prompt_bytes",
    "first_turn_bytes": "first_turn_bytes",
    "context_peak_bytes": "context_peak_bytes",
    "session_total_bytes": "session_total_bytes",
    "reasoning_effort": "reasoning_effort",
    "reasoning_tokens": "reasoning_tokens",
    "served_model": "served_model",
    "served_models": "served_models",
}

# Fields whose absence should trigger ``sync --signals`` re-extraction.
# Missing fields that a harness never emits must not keep backfill true forever.
_COPILOT_BACKFILL_FIELDS: tuple[str, ...] = (
    "model",
    "sys_prompt_bytes",
    "first_turn_bytes",
    "context_peak_bytes",
    "session_total_bytes",
)

_DEFAULT_BACKFILL_FIELDS: tuple[str, ...] = (
    "token_count",
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
    "sys_prompt_tokens",
    "context_peak_tokens",
    "context_window",
    "sys_prompt_bytes",
    "first_turn_bytes",
    "context_peak_bytes",
    "session_total_bytes",
)


def _usage_backfill_fields(harness: str | None) -> tuple[str, ...]:
    """Record fields that ``sync --signals`` should backfill for ``harness``.

    Copilot trajectories never contain token-count fields — only byte metrics
    and model name are extractable. Pi and agy use ``trajectory_revision`` as their
    enrichment marker because several valid route/context fields can be absent;
    missing-field checks would reparse unchanged history forever. Grok Build
    end records carry a terminal ``stopReason`` that older records omitted.
    """
    if harness == "copilot-cli":
        return _COPILOT_BACKFILL_FIELDS
    if harness in {"pi", "agy"}:
        return ()
    if harness == "grok-build":
        return (*_DEFAULT_BACKFILL_FIELDS, "stop_reason")
    return _DEFAULT_BACKFILL_FIELDS


def _assign_if_missing(record: SessionRecord, field: str, value: object) -> bool:
    """Set ``record.field`` when it is empty/unknown and ``value`` is usable."""
    if value is None:
        return False
    current = getattr(record, field)
    # Zero is an observed cost, especially for local/subscription providers.
    # It must not be treated as an empty value and replaced during a later sync.
    if field == "cost_usd" and current is not None:
        return False
    if isinstance(current, list):
        if current:
            return False
        if isinstance(value, list):
            if not value:
                return False
            setattr(record, field, value)
            return True
        return False
    if current not in (None, "", 0, "unknown"):
        return False
    if current == value:
        return False
    setattr(record, field, value)
    return True


def _assign_extracted_if_missing(record: SessionRecord, field: str, value: object) -> bool:
    """Backfill an extracted value unless an operator explicitly overrode it."""
    # Deliverables are additive evidence. ``annotate --add-deliverable`` must
    # coexist with later source discoveries rather than freezing the list.
    if field not in {"deliverables", "deliverable_details"} and field in record.annotated_fields:
        return False
    return _assign_if_missing(record, field, value)


def _apply_extract_result_to_record(record: SessionRecord, result: dict) -> bool:
    """Backfill missing fields on an existing record from ``extract_from_path`` output."""
    result = strip_excluded_deliverables(record.foreign_deliverables, result)
    # Values credited before the exclusion was persisted are not in ``result``
    # and the backfill below only fills gaps, so prune them explicitly.
    changed = prune_excluded_deliverables(record)

    if record.outcome == "unknown" and "outcome" not in record.annotated_fields:
        record.outcome = "productive" if result.get("productive") else "noop"
        changed = True
    changed |= _assign_extracted_if_missing(
        record, "duration_seconds", int(result.get("session_duration_s") or 0)
    )
    changed |= _assign_extracted_if_missing(record, "deliverables", result.get("deliverables", []))
    changed |= _assign_extracted_if_missing(
        record, "deliverable_details", result.get("deliverable_details", [])
    )
    changed |= _assign_extracted_if_missing(record, "category", result.get("inferred_category"))
    _subagent_summary = result.get("subagent_summary")
    if isinstance(_subagent_summary, dict):
        # A re-extraction of the same trajectory is authoritative: replace a
        # stale summary (e.g. a resumed Pi session whose subagent counters
        # grew) instead of backfill-missing. Only an explicit operator
        # annotation freezes it.
        if "subagent_summary" not in record.annotated_fields and (
            record.subagent_summary != _subagent_summary
        ):
            record.subagent_summary = _subagent_summary
            changed = True
    _wake_summary = result.get("wake_summary")
    if isinstance(_wake_summary, dict) and record.wake_summary != _wake_summary:
        record.wake_summary = _wake_summary
        changed = True

    usage = result.get("usage")
    if isinstance(usage, dict):
        for usage_key, record_key in _USAGE_FIELD_MAP.items():
            changed |= _assign_extracted_if_missing(record, record_key, usage.get(usage_key))

    return changed


def _refresh_resumable_extract_result(record: SessionRecord, result: dict) -> bool:
    """Monotonically refresh source-derived fields on a resumed Pi/agy session.

    A file whose latest assistant turn stopped normally can be resumed later.
    Preserve caller/manual annotations, while promoting trajectory outcomes,
    counters, and discovered deliverables as the append-only history grows.
    """
    result = strip_excluded_deliverables(record.foreign_deliverables, result)
    changed = _apply_extract_result_to_record(record, result)

    usage = result.get("usage")
    # Older extraction semantics coerced absent cost to 0.0. If the current
    # extractor has no cost key, that zero has no source evidence and must not
    # become permanent when we stamp the new extraction schema version.
    # Only Pi/agy ever had those semantics: for claude-code and codex an
    # observed 0.0 (subscription or local provider) is real data, and
    # ``_assign_if_missing`` treats zero as observed, so wiping it would report
    # the session as having unknown cost (gptme-contrib#3334).
    if (
        record.harness in {"pi", "agy"}
        and record.cost_usd == 0.0
        and "cost_usd" not in record.annotated_fields
        and (not isinstance(usage, dict) or "cost" not in usage)
    ):
        record.cost_usd = None
        changed = True

    if (
        "outcome" not in record.annotated_fields
        and result.get("productive")
        and record.outcome in ("unknown", "noop")
    ):
        if record.outcome != "productive":
            record.outcome = "productive"
            changed = True

    duration = int(result.get("session_duration_s") or 0)
    if "duration_seconds" not in record.annotated_fields and duration > record.duration_seconds:
        record.duration_seconds = duration
        changed = True

    for field in ("deliverables", "deliverable_details"):
        values = result.get(field)
        if not isinstance(values, list):
            continue
        current = getattr(record, field)
        merged = list(current)
        for value in values:
            if value not in merged:
                merged.append(value)
        if merged != current:
            setattr(record, field, merged)
            changed = True

    if not isinstance(usage, dict):
        return changed

    latest_fields = {"model", "provider", "stop_reason", "reasoning_effort"}
    for usage_key, record_key in _USAGE_FIELD_MAP.items():
        if record_key in record.annotated_fields:
            continue
        value = usage.get(usage_key)
        if value is None:
            continue
        current = getattr(record, record_key)
        if record_key in latest_fields:
            if current != value:
                setattr(record, record_key, value)
                changed = True
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            # Pi/agy counters only ever grow across a resume, so the larger
            # reading wins. For other harnesses the source is authoritative:
            # Claude Code sums usage per assistant event while a session runs
            # and the final result reports a lower, correct total, so a max
            # would pin the inflated partial value forever (gptme-contrib#3334).
            if current is None or (
                value > current if record.harness in {"pi", "agy"} else value != current
            ):
                setattr(record, record_key, value)
                changed = True

    return changed


def _merge_concurrent_record_updates(
    records: list[SessionRecord],
    latest_records: list[SessionRecord],
    original_records: dict[str, dict[str, object]],
) -> None:
    """Three-way merge updates that landed after sync's initial store read.

    Sync intentionally extracts outside the store lock because trajectory
    parsing can be slow. Before rewriting, compare the final locked re-read
    with the original snapshot: fields changed by another writer win, while
    fields untouched on disk retain sync's extracted values.
    """
    latest_by_id = {record.session_id: record for record in latest_records}
    for record in records:
        latest = latest_by_id.get(record.session_id)
        original = original_records.get(record.session_id)
        if latest is None or original is None:
            continue

        latest_values = latest.to_dict()
        original_annotations = original.get("annotated_fields")
        if not isinstance(original_annotations, list):
            original_annotations = []
        concurrently_annotated = set(latest.annotated_fields) - set(original_annotations)
        for field, latest_value in latest_values.items():
            if field == "session_id":
                continue
            if original.get(field) == latest_value and field not in concurrently_annotated:
                continue
            if field in {"deliverables", "deliverable_details"} and isinstance(latest_value, list):
                current_value = getattr(record, field)
                for item in latest_value:
                    if item not in current_value:
                        current_value.append(item)
                continue
            if hasattr(record, field):
                setattr(record, field, latest_value)
            else:
                record._legacy_fields[field] = latest_value
        # The merge above appends on-disk deliverables, which can restore a
        # sibling's commit that this run just pruned.
        prune_excluded_deliverables(record)


def _apply_extract_result_to_kwargs(record_kwargs: dict, result: dict) -> None:
    """Populate new-record kwargs from ``extract_from_path`` output."""
    record_kwargs["outcome"] = "productive" if result.get("productive") else "noop"
    record_kwargs["duration_seconds"] = int(result.get("session_duration_s") or 0)
    record_kwargs["deliverables"] = result.get("deliverables", [])
    record_kwargs["deliverable_details"] = result.get("deliverable_details", [])
    if result.get("inferred_category"):
        record_kwargs["category"] = result["inferred_category"]
    _subagent_summary = result.get("subagent_summary")
    if isinstance(_subagent_summary, dict):
        record_kwargs["subagent_summary"] = _subagent_summary
    if isinstance(result.get("wake_summary"), dict):
        record_kwargs["wake_summary"] = result["wake_summary"]

    usage = result.get("usage")
    if not isinstance(usage, dict):
        return

    for usage_key, record_key in _USAGE_FIELD_MAP.items():
        value = usage.get(usage_key)
        if value is not None:
            record_kwargs[record_key] = value


def _judge_fields(
    score: float | None,
    reason: str | None,
    model: str | None,
) -> dict[str, object]:
    """Return legacy and multivariate-alignment fields for CLI results."""
    if score is None:
        return {}

    fields: dict[str, object] = {
        "llm_judge_score": score,
        "llm_judge_reason": reason,
        "llm_judge_model": model,
        "grades": {"alignment": score},
    }
    if reason is not None:
        fields["grade_reasons"] = {"alignment": reason}
    return fields


# Keep discovery's wider harness set separate from the post-session choices.
# This also lets the route-metadata slice add Pi post-session support without
# making the otherwise independent follow-up branches conflict at this block.
DISCOVERY_HARNESS_CHOICES = [*HARNESS_CHOICES, "pi", "agy"]


def _discover_all(
    since_days: float = 30,
    harness_filter: str | None = None,
    roots: dict[str, list[Path]] | None = None,
) -> list[dict]:
    """Collect discovered sessions across all harnesses, sorted chronologically.

    Returns a list of dicts with keys ``harness``, ``path``, and
    ``session_date`` (a :class:`datetime.date` or ``None``).
    Dicts for ``gptme`` and ``claude-code`` harnesses also include ``model``
    (may be ``None`` if extraction fails); ``codex``, ``copilot``, and ``pi``
    entries do not include ``model``. Callers should use ``.get("model")``
    accordingly.
    Results are sorted oldest-first across all harnesses so callers get a
    unified chronological view rather than harness-grouped output.
    Used for fallback display and the ``sync`` command.

    *roots* maps a harness to the log roots that replace its defaults
    (see :func:`~gptme_sessions.discovery.discover_harness_sessions`).
    """
    roots = roots or {}
    today = date.today()
    # Discovery scans whole-day session dirs; round sub-day windows up to a day.
    start = today - timedelta(days=math.ceil(since_days))
    discovered: list[dict] = []

    if harness_filter in (None, "gptme"):
        for p in discover_harness_sessions("gptme", start, today, roots.get("gptme")):
            jsonl = p / "conversation.jsonl"
            resolved = jsonl if jsonl.exists() else p
            model = parse_gptme_config(p).get("model") or None
            discovered.append(
                {
                    "harness": "gptme",
                    "path": resolved,
                    "model": model,
                    "session_date": session_date_from_path("gptme", resolved),
                    "session_name": extract_session_name("gptme", resolved),
                    "project": extract_project("gptme", resolved),
                }
            )
    if harness_filter in (None, "claude-code"):
        for p in discover_harness_sessions("claude-code", start, today, roots.get("claude-code")):
            model = extract_cc_model(p)
            discovered.append(
                {
                    "harness": "claude-code",
                    "path": p,
                    "model": model,
                    "session_date": session_date_from_path("claude-code", p),
                    "session_name": extract_session_name("claude-code", p),
                    "project": extract_project("claude-code", p),
                }
            )
    if harness_filter in (None, "codex"):
        for p in discover_harness_sessions("codex", start, today, roots.get("codex")):
            discovered.append(
                {
                    "harness": "codex",
                    "path": p,
                    "session_date": session_date_from_path("codex", p),
                    "session_name": extract_session_name("codex", p),
                    "project": extract_project("codex", p),
                }
            )
    if harness_filter in (None, "copilot-cli"):
        for p in discover_harness_sessions("copilot-cli", start, today, roots.get("copilot-cli")):
            discovered.append(
                {
                    "harness": "copilot-cli",
                    "path": p,
                    "session_date": session_date_from_path("copilot", p),
                    "session_name": extract_session_name("copilot", p),
                    "project": extract_project("copilot", p),
                }
            )
    if harness_filter in (None, "pi"):
        for p in discover_harness_sessions("pi", start, today, roots.get("pi")):
            try:
                session_name = extract_session_name("pi", p)
                project = extract_project("pi", p)
            except PiSessionFormatError as exc:
                logger.warning(
                    "Skipping Pi session changed during metadata extraction %s: %s", p, exc
                )
                continue
            if session_name is None:
                logger.warning(
                    "Skipping Pi session no longer readable during metadata extraction: %s", p
                )
                continue
            discovered.append(
                {
                    "harness": "pi",
                    "path": p,
                    "session_date": session_date_from_path("pi", p),
                    "session_name": session_name,
                    "project": project,
                }
            )
    if harness_filter in (None, "agy"):
        for p in discover_harness_sessions("agy", start, today, roots.get("agy")):
            discovered.append(
                {
                    "harness": "agy",
                    "path": p,
                    "session_date": session_date_from_path("agy", p),
                    "session_name": extract_session_name("agy", p),
                    "project": None,
                }
            )

    # Sort chronologically across harnesses; entries without a date sort last.
    discovered.sort(key=lambda e: e.get("session_date") or date.max)
    return discovered


# discover's harness names, paired with the key session_date_from_path expects.
_DISCOVER_DATE_KEYS = (
    ("gptme", "gptme"),
    ("claude-code", "claude-code"),
    ("codex", "codex"),
    ("copilot-cli", "copilot"),
    ("pi", "pi"),
    ("agy", "agy"),
)


def _parse_roots(specs: tuple[str, ...]) -> dict[str, list[Path]]:
    """Parse ``--root HARNESS=PATH`` options, as a usage error when malformed."""
    try:
        return parse_root_specs(specs)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--root") from exc


def _normalize_project(project: str | Path) -> str:
    """Absolute, user-expanded path without a trailing slash."""
    return os.path.abspath(os.path.expanduser(str(project))).rstrip("/") or "/"


def _project_key(project: str | Path) -> str:
    """Lossy key matching Claude Code's project-dir naming.

    Claude Code names project dirs by replacing every non-alphanumeric
    character with ``-``, and decoding that back is lossy (``/a/b-c`` and
    ``/a/b/c`` both decode to ``/a/b/c``). Only use this for claude-code
    entries; other harnesses keep the exact path.

    The input is encoded as given, not normalized: a decoded Claude Code
    path like ``/home/u//repo`` (from ``/home/u/.repo``) must keep its
    doubled separator, which ``abspath()`` would collapse, and a trailing
    one (``/home/u/repo-`` decodes to ``/home/u/repo/``). Callers
    normalize user-supplied paths before passing them here.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", str(project) or "/")


def _project_matches(entry: dict, wanted: set[str]) -> bool:
    """Whether a discovered entry's project is one of the normalized ``wanted`` paths.

    Claude Code entries are first matched on the lossy dir-name key. Since
    sibling workspaces like ``/a/my-ws`` and ``/a/my/ws`` share that key, a
    key match is then confirmed against the ``cwd`` recorded in the session's
    JSONL (``entry["path"]``) when it has one consistent with the dir name.
    Trajectories without a usable ``cwd`` fall back to the key match.
    """
    project = entry.get("project")
    if not project:
        return False
    if entry.get("harness") != "claude-code":
        return _normalize_project(project) in wanted
    key = _project_key(project)
    if key not in {_project_key(w) for w in wanted}:
        return False
    path = entry.get("path")
    cwd = extract_cc_cwd(Path(path)) if path else None
    # A cwd that doesn't encode to the dir name (e.g. the session later moved
    # elsewhere) says nothing about which workspace the dir belongs to.
    if cwd and _project_key(_normalize_project(cwd)) == key:
        return _normalize_project(cwd) in wanted
    return True


def _count_unsynced(
    store: SessionStore,
    records: list[SessionRecord] | None = None,
    since_days: int = 14,
) -> int:
    """Count sessions discovered in the last *since_days* days not yet in the store.

    Pass *records* to avoid a redundant ``store.load_all()`` call when the
    caller has already loaded them (e.g. for ``store.stats()``).

    Uses the same path-matching logic as the ``sync`` command so the count
    accurately reflects what ``sync`` would import for the same *since_days*
    window.  Note that ``sync --since`` accepts custom windows (e.g. 90d), so
    running ``sync`` with a wider window may import sessions not counted here.
    """
    discovered = _discover_all(since_days=since_days)
    if not discovered:
        return 0
    if records is None:
        records = store.load_all()
    existing_paths = _existing_session_paths(records)
    return sum(
        1 for entry in discovered if _normalize_session_path(entry["path"]) not in existing_paths
    )


def _normalize_session_path(path: str | Path) -> str:
    """Return a stable absolute spelling for trajectory-path comparisons."""
    candidate = Path(path).expanduser()
    try:
        return str(candidate.resolve())
    except (OSError, RuntimeError):
        return str(candidate.absolute())


def _trajectory_revision(path: Path) -> str | None:
    """Compatibility alias for :func:`trajectory_revision_for`."""
    return trajectory_revision_for(path)


def _existing_session_paths(records: list[SessionRecord]) -> set[str]:
    """Return normalized legacy and current trajectory references in *records*."""
    paths: set[str] = set()
    for record in records:
        for path in (record.journal_path, record.trajectory_path):
            if path:
                paths.add(_normalize_session_path(path))
    return paths


def _show_discovery_fallback(since_days: int = 30) -> None:
    """Show discovered sessions when the store has no records.

    Prints a summary grouped by harness, then a hint to run ``sync``.
    """
    discovered = _discover_all(since_days=since_days)
    click.echo("No session records found in store.")
    if not discovered:
        click.echo(
            f"No sessions discovered in the last {_fmt_since(since_days)} either.\n"
            "To record sessions, run 'gptme-sessions post-session' after each agent run."
        )
        return

    # Summarize by harness
    counts: dict[str, int] = {}
    for e in discovered:
        counts[e["harness"]] = counts.get(e["harness"], 0) + 1

    click.echo(f"Discovered {len(discovered)} session(s) in the last {_fmt_since(since_days)}:\n")
    for harness, n in sorted(counts.items()):
        click.echo(f"  {harness:14s}  {n} session(s)")

    click.echo(
        "\nRun 'gptme-sessions sync' to import sessions into the store for analytics."
        "\nRun 'gptme-sessions discover' to list session paths."
    )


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


def _parse_since(since: str | None) -> float | None:
    """Parse a --since value into a number of days (float; None = no filter).

    Accepts compact forms (``90s``, ``30m``, ``2h``, ``7d``, ``2w``), a bare
    number (interpreted as days for backward compatibility — ``30`` == ``30d``),
    natural phrases (``"2 hours ago"``, ``"30 minutes"``, ``"1 week ago"``), and
    ``all`` (no filter). Sub-day windows are returned as fractions of a day, so
    timestamp filters (``query``, ``runs``) get hour/minute precision rather than
    rounding up to a whole day. The unit ``m`` means *minutes*.
    """
    if not since:
        return None
    s = since.strip().lower()
    if s == "all":
        return None

    # Try direct match first
    match = _SINCE_RE.fullmatch(s)
    if not match and s.endswith("ago"):
        # Try after stripping trailing "ago" (handles "2 hours ago", "1d ago")
        stripped = s[:-3].strip()
        match = _SINCE_RE.fullmatch(stripped)

    if match:
        value = float(match.group(1))
        unit = match.group(2)
        if unit == "":
            return value  # bare number == days (back-compat)
        if unit in _SINCE_UNIT_DAYS:
            return value * _SINCE_UNIT_DAYS[unit]
    raise click.BadParameter(
        f"invalid value {since!r} (expected e.g. 90s, 30m, 2h, 7d, 2w, '2 hours ago', or 'all')",
        param_hint="'--since'",
    )


def _fmt_since(since_days: float | None) -> str:
    """Format a *since_days* value (float days) for user-facing messages.

    Converts raw floats like ``0.08333`` into ``"2 hours"`` so that sub-day
    windows display readably.
    """
    if since_days is None:
        return "all time"

    seconds = since_days * 86400
    if seconds < 120:  # less than 2 minutes
        return f"{int(round(seconds))} seconds"
    if seconds < 3600:  # less than 1 hour → minutes
        return f"{int(round(seconds / 60))} minutes"
    if seconds < 86400:  # less than 1 day → hours
        return f"{int(round(seconds / 3600))} hours"

    # Days — show as integer when whole, otherwise one decimal
    if since_days == int(since_days):
        return f"{int(since_days)} days"
    return f"{since_days:.1f} days"


def _record_timestamp_sort_key(record: SessionRecord) -> tuple[int, float | str]:
    """Sort records newest-first using ISO timestamps when possible."""
    if record.timestamp:
        try:
            ts = datetime.fromisoformat(record.timestamp.replace("Z", "+00:00"))
            return (1, ts.timestamp())
        except ValueError:
            pass
    return (0, record.session_id)


def _select_auto_tag_targets(
    records: list[SessionRecord],
    *,
    limit: int,
    retag_all: bool,
) -> list[SessionRecord]:
    """Return newest matching records for ``auto-tag`` processing."""
    candidates = [
        record
        for record in records
        if retag_all or not record.category or record.category == "unknown"
    ]
    candidates.sort(key=_record_timestamp_sort_key, reverse=True)
    return candidates[:limit]


def _load_auto_tag_mapping(mapping_file: Path) -> list[tuple[str, str]]:
    """Load YAML mapping of ``pattern: category`` entries for ``auto-tag``."""
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - depends on environment packaging
        raise click.ClickException(
            "PyYAML is required for --mapping-file support. Install the 'pyyaml' package first."
        ) from exc

    try:
        raw = yaml.safe_load(mapping_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise click.ClickException(f"Failed to read mapping file {mapping_file}: {exc}") from exc
    except Exception as exc:
        raise click.ClickException(
            f"Failed to parse YAML mapping file {mapping_file}: {exc}"
        ) from exc

    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise click.ClickException(
            f"{mapping_file} must contain a YAML mapping of 'pattern: category' entries."
        )

    rules: list[tuple[str, str]] = []
    for pattern, category in raw.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise click.ClickException(f"{mapping_file} contains an empty or non-string pattern.")
        if not isinstance(category, str) or not category.strip():
            raise click.ClickException(
                f"{mapping_file} maps pattern {pattern!r} to an empty or non-string category."
            )
        rules.append((pattern.strip(), category.strip()))
    return rules


def _match_auto_tag_override(
    rules: list[tuple[str, str]],
    candidates: list[str],
) -> tuple[str, str] | None:
    """Return the first matching override as ``(category, pattern)``."""
    normalized = [candidate.lower() for candidate in candidates if candidate]
    for pattern, category in rules:
        pattern_norm = pattern.lower()
        has_glob = any(ch in pattern for ch in "*?[")
        for candidate in normalized:
            matched = fnmatch(candidate, pattern_norm) if has_glob else pattern_norm in candidate
            if matched:
                return category, pattern
    return None


# -- dedup helpers -----------------------------------------------------------

# Fields whose presence signals a "richer" (more complete) record. Used both to
# rank duplicate records and to decide which fields to merge into the keeper.
_RICHNESS_FIELDS: tuple[str, ...] = (
    "start_time",
    "end_time",
    "session_name",
    "project",
    "category",
    "recommended_category",
    "selector_mode",
    "trajectory_path",
    "journal_path",
    "trajectory_grade",
    "llm_judge_score",
    "token_count",
    "context_peak_tokens",
    "harm_category",
    "span_aggregates",
    "subagent_summary",
)

# Values that count as "empty" for richness/merge purposes.
# Do NOT include numeric 0: Python's 0 == 0.0 would treat a legitimate 0.0
# llm_judge_score or trajectory_grade as missing and silently overwrite it.
_EMPTY_VALUES: tuple[object, ...] = (None, "", "unknown")


def _record_interval(record: SessionRecord) -> tuple[datetime, datetime] | None:
    """Return ``(start, end)`` datetimes for a record, or ``None`` if unparseable.

    Prefers ``start_time``/``end_time``; falls back to ``timestamp`` plus
    ``duration_seconds`` when the explicit end is missing.
    """
    start_raw = record.start_time or record.timestamp
    if not start_raw:
        return None
    try:
        start = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    end: datetime | None = None
    if record.end_time:
        try:
            end = datetime.fromisoformat(record.end_time.replace("Z", "+00:00"))
        except ValueError:
            end = None
    if end is None:
        end = start + timedelta(seconds=max(record.duration_seconds or 0, 0))
    if end < start:
        end = start
    return start, end


def _overlap_ratio(
    a: tuple[datetime, datetime],
    b: tuple[datetime, datetime],
) -> float:
    """Jaccard overlap of two intervals: intersection / union (0.0-1.0).

    Jaccard (not "fraction of the shorter interval") is the right test for
    *duplicate* records — two recordings of the same session have near-identical
    start AND end, so their intersection ≈ their union. A short session merely
    nested inside a longer, genuinely different session has a small union ratio
    and is correctly left alone.
    """
    earliest_start = min(a[0], b[0])
    latest_end = max(a[1], b[1])
    union = (latest_end - earliest_start).total_seconds()
    if union <= 0:
        # Both intervals are the same zero-length instant → identical.
        return 1.0
    latest_start = max(a[0], b[0])
    earliest_end = min(a[1], b[1])
    intersection = (earliest_end - latest_start).total_seconds()
    if intersection <= 0:
        return 0.0
    return min(intersection / union, 1.0)


def _record_richness(record: SessionRecord) -> int:
    """Count populated metadata fields; higher means a more complete record."""
    score = sum(1 for name in _RICHNESS_FIELDS if getattr(record, name, None) not in _EMPTY_VALUES)
    score += len(record.deliverables or [])
    score += len(record.deliverable_details or [])
    score += len(record.grades or {})
    return score


def _find_duplicate_groups(
    records: list[SessionRecord],
    *,
    min_overlap: float,
) -> list[list[SessionRecord]]:
    """Group same-harness records whose time intervals overlap by ``>= min_overlap``.

    Returns groups of 2+ records, each sorted richest-first. Records without a
    parseable interval are never grouped. Overlap is transitive (union-find), so
    a chain of overlapping sessions collapses into a single group.
    """
    by_harness: dict[str, list[tuple[SessionRecord, tuple[datetime, datetime]]]] = {}
    for record in records:
        interval = _record_interval(record)
        if interval is None:
            continue
        by_harness.setdefault(record.harness or "unknown", []).append((record, interval))

    groups: list[list[SessionRecord]] = []
    for items in by_harness.values():
        count = len(items)
        parent = list(range(count))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(count):
            for j in range(i + 1, count):
                if _overlap_ratio(items[i][1], items[j][1]) >= min_overlap:
                    parent[find(i)] = find(j)

        clusters: dict[int, list[SessionRecord]] = {}
        for idx in range(count):
            clusters.setdefault(find(idx), []).append(items[idx][0])
        for members in clusters.values():
            if len(members) >= 2:
                members.sort(key=_record_richness, reverse=True)
                groups.append(members)
    return groups


def _merge_into_keeper(
    keeper: SessionRecord,
    duplicate: SessionRecord,
    *,
    apply: bool,
) -> list[str]:
    """Fill the keeper's empty fields from a duplicate; return the filled names.

    When ``apply`` is False the field list is computed without mutating, so the
    same call powers both ``--dry-run`` previews and real merges.
    """
    filled: list[str] = []
    for name in _RICHNESS_FIELDS:
        if getattr(keeper, name, None) not in _EMPTY_VALUES:
            continue
        other = getattr(duplicate, name, None)
        if other not in _EMPTY_VALUES:
            if apply:
                setattr(keeper, name, other)
            filled.append(name)
    # Merge deliverables (list[str])
    existing = set(keeper.deliverables or [])
    extra = [d for d in (duplicate.deliverables or []) if d not in existing]
    if extra:
        if apply:
            if keeper.deliverables is None:
                keeper.deliverables = list(extra)
            else:
                keeper.deliverables.extend(extra)
        filled.append("deliverables")
    # Merge deliverable_details (list[dict]) — union by value equality
    existing_details = keeper.deliverable_details or []
    extra_details = [d for d in (duplicate.deliverable_details or []) if d not in existing_details]
    if extra_details:
        if apply:
            if keeper.deliverable_details is None:
                keeper.deliverable_details = list(extra_details)
            else:
                keeper.deliverable_details.extend(extra_details)
        filled.append("deliverable_details")
    # Merge grades (dict[str, float]) — add keys the keeper lacks
    dup_grades = duplicate.grades or {}
    extra_grades = {k: v for k, v in dup_grades.items() if k not in (keeper.grades or {})}
    if extra_grades:
        if apply:
            if keeper.grades is None:
                keeper.grades = dict(extra_grades)
            else:
                keeper.grades.update(extra_grades)
        filled.append("grades")
    return filled


@click.group(invoke_without_command=True)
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
        _unsync_window = 14  # days to scan for unsynced sessions
        _default_since = 30  # default stats window
        store = SessionStore(sessions_dir=sessions_dir)
        records = store.load_all(include_archives=True)

        # Default to last 30 days for top-level stats
        recent = store.query(since_days=_default_since)
        s = store.stats(recent)
        if s.get("total", 0) == 0:
            if records:
                # Records exist but all fall outside the default window
                click.echo(
                    f"No records in the last {_default_since} days. "
                    "Use 'gptme-sessions stats --since all' for all-time data."
                )
            else:
                _show_discovery_fallback()
        else:
            click.echo(
                f"Last {_default_since} days (use 'gptme-sessions stats --since all' for all-time):\n"
            )
            format_stats(s)
            unsynced = _count_unsynced(store, records=records, since_days=_unsync_window)
            if unsynced > 0:
                click.echo(
                    f"\nTip: {unsynced} new session(s) available in the last {_unsync_window} days. "
                    "Run 'gptme-sessions sync' to import."
                )
            else:
                click.echo("\nTip: Run 'gptme-sessions sync' to keep the store up to date.")


# -- Shared filter options for query/stats/export ----------------------------


def _query_filter_options(func):  # type: ignore[no-untyped-def,unused-ignore]
    """Decorator adding shared query filters (no output format)."""
    for option in reversed(
        [
            click.option("--model", default=None, help="Filter by model (e.g. opus, sonnet)"),
            click.option("--run-type", default=None, help="Filter by run type"),
            click.option("--category", default=None, help="Filter by category"),
            click.option("--harness", default=None, help="Filter by harness"),
            click.option("--outcome", default=None, help="Filter by outcome"),
            click.option(
                "--project", default=None, help="Filter by project name (substring match)"
            ),
            click.option(
                "--since",
                default=None,
                help="Filter by recency (e.g. 90s, 30m, 2h, 7d, 2w, '2 hours ago', or 'all')",
            ),
        ]
    ):
        func = option(func)
    return func


def _filter_options(func):  # type: ignore[no-untyped-def,unused-ignore]
    """Decorator adding common filter options including JSON output."""
    func = click.option("--json", "as_json", is_flag=True, help="Output as JSON")(func)
    return _query_filter_options(func)


# -- query -------------------------------------------------------------------


@cli.command()
@_filter_options
@click.option("--stats", "show_stats", is_flag=True, help="Show summary statistics")
@click.pass_context
def query(
    ctx: click.Context,
    model: str | None,
    run_type: str | None,
    category: str | None,
    harness: str | None,
    outcome: str | None,
    project: str | None,
    since: str | None,
    as_json: bool,
    show_stats: bool,
) -> None:
    """Query session records."""
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    since_days = _parse_since(since)

    if show_stats:
        records = store.query(
            model=model,
            run_type=run_type,
            category=category,
            harness=harness,
            outcome=outcome,
            since_days=since_days,
            project=project,
        )
        s = store.stats(records)
        if as_json:
            click.echo(json.dumps(s, indent=2))
        else:
            format_stats(s)
        return

    records = store.query(
        model=model,
        run_type=run_type,
        category=category,
        harness=harness,
        outcome=outcome,
        since_days=since_days,
        project=project,
    )
    if as_json:
        click.echo(json.dumps([r.to_dict() for r in records], indent=2))
    else:
        for r in records:
            status = "+" if r.outcome == "productive" else "-"
            cat = r.category or "?"
            dur = f"{r.duration_seconds // 60:3d}m" if r.duration_seconds > 0 else "   ?"
            # Show date only (not time) for compactness
            date_str = r.timestamp[:10] if r.timestamp else "????"
            # Session name or short ID
            name = r.session_name or r.session_id[:8]
            # Project: last path component
            proj = ""
            if r.project:
                proj = r.project.rstrip("/").rsplit("/", 1)[-1] if "/" in r.project else r.project
            click.echo(
                f"[{status}] {date_str}  {name:20s}  {(r.model_normalized or 'unknown'):8s}  "
                f"{cat:14s}  {dur}  {proj}"
            )
        click.echo(f"\n{len(records)} records")


# -- export ------------------------------------------------------------------


def _export_record_dict(record: SessionRecord) -> dict[str, Any]:
    """Serialize a record for export, including the computed model alias."""
    row = record.to_dict()
    row["model_normalized"] = record.model_normalized
    return row


def _csv_cell(value: object) -> str:
    """Render a record field as a CSV cell.

    Nested lists/dicts stay JSON so a spreadsheet round-trip keeps structure.
    ``None`` becomes empty (not the string ``"None"``).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    # OWASP's trigger set includes these controls and full-width variants, but not space.
    if isinstance(value, str) and value.startswith(
        ("=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠")
    ):
        return "'" + value
    return str(value)


def _csv_fieldnames(rows: list[dict[str, Any]]) -> list[str]:
    """Stable CSV header: dataclass field order + model_normalized, then extras."""
    names = [name for name in SessionRecord.__dataclass_fields__ if not name.startswith("_")]
    if "model" in names:
        names.insert(names.index("model") + 1, "model_normalized")
    else:
        names.append("model_normalized")
    extras = sorted({key for row in rows for key in row} - set(names))
    return names + extras


def _write_export(records: list[SessionRecord], fmt: str, dest: TextIO) -> None:
    """Write session records to *dest* as JSON or CSV."""
    rows = [_export_record_dict(record) for record in records]
    if fmt == "json":
        dest.write(json.dumps(rows, indent=2) + "\n")
        return
    if fmt == "csv":
        fieldnames = _csv_fieldnames(rows)
        writer = csv.DictWriter(
            dest,
            fieldnames=fieldnames,
            extrasaction="ignore",
            lineterminator="\n",
            quoting=csv.QUOTE_ALL,
        )
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_cell(row.get(key)) for key in fieldnames})
        return
    raise ValueError(f"unsupported export format: {fmt}")


@cli.command()
@_query_filter_options
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "csv"], case_sensitive=False),
    default="json",
    show_default=True,
    help="Export format",
)
@click.option(
    "-o",
    "--output",
    type=click.File("w", encoding="utf-8"),
    default="-",
    help="Output path (default: stdout)",
)
@click.pass_context
def export(
    ctx: click.Context,
    model: str | None,
    run_type: str | None,
    category: str | None,
    harness: str | None,
    outcome: str | None,
    project: str | None,
    since: str | None,
    fmt: str,
    output: TextIO,
) -> None:
    """Export session records as JSON or CSV.

    Structured export for backups, audit trails, and data-portability requests.
    Defaults to all records; pass --since 7d (and the shared --category /
    --model filters) to narrow the set.

    \b
        gptme sessions export --format json --since 7d
        gptme sessions export --format csv --category code --model opus
        gptme sessions export --format json -o sessions.json
    """
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.query(
        model=model,
        run_type=run_type,
        category=category,
        harness=harness,
        outcome=outcome,
        since_days=_parse_since(since),
        project=project,
    )
    _write_export(records, fmt.lower(), output)


# -- show --------------------------------------------------------------------


@cli.command()
@click.argument("session_id")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.pass_context
def show(ctx: click.Context, session_id: str, as_json: bool) -> None:
    """Show details for a single session record by ID prefix.

    SESSION_ID is a full or prefix of a session ID (e.g. 'a1b2c3d4' or 'a1b2').
    """
    if not session_id:
        raise click.UsageError("Session ID must not be empty.")
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    try:
        record = resolve_session_record_prefix(store.load_all(include_archives=True), session_id)
    except ValueError as exc:
        raise click.ClickException(str(exc))

    if as_json:
        click.echo(json.dumps(record.to_dict(), indent=2))
        return

    status = "+" if record.outcome == "productive" else "-"
    click.echo(f"[{status}] {record.session_id}  {record.timestamp[:10]}")
    if record.session_name:
        click.echo(f"  {'Name:':<14}{record.session_name}")
    if record.project:
        click.echo(f"  {'Project:':<14}{record.project}")
    click.echo(f"  {'Harness:':<14}{record.harness or 'unknown'}")
    click.echo(f"  {'Model:':<14}{record.model or 'unknown'}")
    click.echo(f"  {'Run type:':<14}{record.run_type or 'unknown'}")
    click.echo(f"  {'Outcome:':<14}{record.outcome}")
    if record.duration_seconds:
        _s = record.duration_seconds
        _h, _rem = divmod(_s, 3600)
        _m, _sec = divmod(_rem, 60)
        dur_str = f"{_h}h {_m}m {_sec}s" if _h else f"{_m}m {_sec}s"
        click.echo(f"  {'Duration:':<14}{dur_str}")
    if record.category:
        click.echo(f"  {'Category:':<14}{record.category}")
    if record.recommended_category:
        click.echo(f"  {'Recommended:':<14}{record.recommended_category}")
    if record.selector_mode:
        click.echo(f"  {'Selector:':<14}{record.selector_mode}")
    if record.token_count is not None:
        click.echo(f"  {'Tokens:':<14}{record.token_count:,}")
    if record.llm_judge_score is not None:
        click.echo(f"  {'Judge score:':<14}{record.llm_judge_score:.2f}")
    if record.llm_judge_reason:
        click.echo(f"  {'Judge reason:':<14}{record.llm_judge_reason}")
    if record.llm_judge_model:
        click.echo(f"  {'Judge model:':<14}{record.llm_judge_model}")
    if record.trigger:
        click.echo(f"  {'Trigger:':<14}{record.trigger}")
    if record.journal_path:
        click.echo(f"  {'Journal:':<14}{record.journal_path}")
    if record.deliverables:
        click.echo("  Deliverables:")
        for d in record.deliverables:
            click.echo(f"    - {d}")


# -- stats -------------------------------------------------------------------


@cli.command()
@_filter_options
@click.pass_context
def stats(
    ctx: click.Context,
    model: str | None,
    run_type: str | None,
    category: str | None,
    harness: str | None,
    outcome: str | None,
    project: str | None,
    since: str | None,
    as_json: bool,
) -> None:
    """Show summary statistics.

    Defaults to last 30 days. Use --since all for all-time stats.
    """
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    # Default to 30d when no --since specified
    since_days = _parse_since(since) if since else 30
    records = store.query(
        model=model,
        run_type=run_type,
        category=category,
        harness=harness,
        outcome=outcome,
        since_days=since_days,
        project=project,
    )
    s = store.stats(records)
    showed_fallback = False
    if as_json:
        click.echo(json.dumps(s, indent=2))
    elif s.get("total", 0) == 0:
        has_filters = any([model, run_type, category, harness, outcome, project, since])
        if has_filters:
            click.echo("No records match your filters.")
        elif store.load_all(include_archives=True):
            # Records exist but all fall outside the implicit 30-day window
            click.echo(
                f"No records in the last {_fmt_since(since_days)}. Use --since all for all-time data."
            )
        else:
            _show_discovery_fallback(since_days=30)
            showed_fallback = True
    else:
        if not since:
            click.echo(f"Last {_fmt_since(since_days)} (use --since all for all-time):\n")
        format_stats(s)
    if not as_json and not showed_fallback:
        # Check for unsynced sessions regardless of whether stats matched anything —
        # hint is useful even when results exist (import may add more context).
        # Skip when _show_discovery_fallback already printed a sync recommendation.
        # Discovery is day-granular; round a sub-day window up to whole days.
        hint_window = math.ceil(since_days) if since_days else 30
        unsynced = _count_unsynced(store, since_days=hint_window)
        if unsynced > 0:
            click.echo(
                f"\nHint: {unsynced} session(s) discovered but not synced. "
                "Run 'gptme-sessions sync' to import."
            )


# -- runs --------------------------------------------------------------------


@cli.command()
@click.option("--since", default="14d", help="Time window (e.g. 2h, 7d, 2w, or 'all')")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option(
    "--non-worthwhile-class",
    "non_worthwhile",
    multiple=True,
    help="outcome_class value the host counts as non-worthwhile (repeatable); "
    "adds a class-based share over monitoring-deduplicated rows",
)
@click.pass_context
def runs(ctx: click.Context, since: str, as_json: bool, non_worthwhile: tuple[str, ...]) -> None:
    """Run analytics (duration, NOOP rate, trends)."""
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    since_days = _parse_since(since)
    records = store.query(since_days=since_days)
    analytics = compute_run_analytics(records)
    if non_worthwhile and records:
        ids = {r.session_id for r in records}
        # query() defaults to include_archives=True, so read the rotated archives
        # too (oldest first) or the class share would silently cover only the
        # unrotated tail while the header counts the whole window. Filter to the
        # window before pair collapsing: a worker inside the window whose
        # controller started earlier would otherwise be dropped here and its
        # kept controller filtered out, silently omitting the session.
        rows = load_session_rows_all([*store.archive_paths(), store.path], session_ids=ids)
        analytics["class_share"] = class_share(rows, non_worthwhile)
    if as_json:
        click.echo(json.dumps(analytics, indent=2))
    elif analytics.get("total", 0) == 0:
        # --since always acts as a filter (default: 14d). Only show discovery
        # fallback when the store itself is empty, not when the time window
        # simply has no runs.
        if store.query():
            click.echo(f"No runs found in the last {_fmt_since(since_days or 14)}.")
        else:
            _show_discovery_fallback(since_days=math.ceil(since_days or 14))
    else:
        format_run_analytics(analytics)


# -- yield -------------------------------------------------------------------


@cli.command("yield")
@click.option("--since", default="7d", help="Time window (e.g. 2h, 7d, 2w, or 'all')")
@click.option(
    "--outcomes",
    "outcome_files",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        'JSONL of {"item": KEY, "outcome": LABEL} rows from the host (repeatable; '
        "last row per item wins). Items with no row are pending."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.pass_context
def yield_(ctx: click.Context, since: str, outcome_files: tuple[Path, ...], as_json: bool) -> None:
    """Accepted-outcome yield per dispatch source.

    Items are task:<id> / pr:<owner/repo#n> keys taken from each session's
    dispatch_cause or PR deliverables. Outcome labels: accepted, durable,
    zero, harmful, closed (decided), unverified, pending.
    """
    try:
        outcomes = read_outcome_files(outcome_files)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    since_days = _parse_since(since)
    rows = report_rows(store.iter_all(include_archives=True), since_days=since_days)
    report = compute_accepted_yield(rows, outcomes)
    window = "all time" if since_days is None else f"last {_fmt_since(since_days)}"
    if as_json:
        click.echo(json.dumps(report, indent=2))
    elif not report:
        click.echo(f"No sessions found ({window}).")
    else:
        click.echo(format_accepted_yield(report, window))


# -- threads -----------------------------------------------------------------


def _thread_forest(
    ctx: click.Context,
    since: str,
    agent: str,
    journal_root: Path | None,
    no_journals: bool,
    min_weight: float,
    coherence: float,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    from .thread_inputs import build_forest, from_records, read_journal_text

    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.query(since_days=_parse_since(since))
    nodes = from_records(
        records,
        agent=agent,
        journal_root=journal_root,
        read_journal=None if no_journals else read_journal_text,
    )
    return build_forest(nodes, min_weight=min_weight, coherence=coherence)


def _thread_options(func):  # type: ignore[no-untyped-def,unused-ignore]
    for option in reversed(
        [
            click.option("--since", default="14d", help="Time window (e.g. 2h, 7d, 2w, or 'all')"),
            click.option(
                "--agent", default="self", help="Agent id to assign these records (default: self)"
            ),
            click.option(
                "--journal-root",
                type=click.Path(path_type=Path, file_okay=False),  # type: ignore[type-var]
                default=None,
                help="Base for relative journal paths (default: each record's project dir)",
            ),
            click.option(
                "--no-journals", is_flag=True, help="Skip journal digests (record fields only)"
            ),
            click.option(
                "--min-weight",
                type=float,
                default=0.5,
                show_default=True,
                help="Weakest link kept as a predecessor",
            ),
            click.option(
                "--coherence",
                type=click.FloatRange(0, 1),
                default=1.0,
                show_default=True,
                help="Topic-coherence penalty for off-topic parent/mention/commit/chain links",
            ),
            click.option("--json", "as_json", is_flag=True, help="Output as JSON"),
        ]
    ):
        func = option(func)
    return func


def _fmt_ts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _fmt_link(row: dict[str, Any]) -> str:
    if row["predecessor"] is None:
        return "(root)"
    key = f" {row['key']}" if row.get("key") else ""
    return f"<- {str(row['predecessor'])[:8]} {row['kind']} {row['weight']:.2f}{key}"


@cli.command()
@_thread_options
@click.pass_context
def threads(
    ctx: click.Context,
    since: str,
    agent: str,
    journal_root: Path | None,
    no_journals: bool,
    min_weight: float,
    coherence: float,
    as_json: bool,
) -> None:
    """Thread sessions: each session's best predecessor and its thread.

    Mines evidence links between sessions (parent ids, journal mentions, cited
    commits, shared tasks/PRs) and keeps each session's single strongest link to
    an earlier one. Each resulting tree is a thread of work.
    """
    rows, summary = _thread_forest(
        ctx, since, agent, journal_root, no_journals, min_weight, coherence
    )
    if as_json:
        click.echo(json.dumps({"sessions": rows, "stats": summary}, indent=2))
        return
    for row in rows:
        title = f"  {row['title']}" if row.get("title") else ""
        text = (
            f"{_fmt_ts(row['start'])}  {str(row['id'])[:8]}  "
            f"thread={str(row['thread'])[:8]}  {_fmt_link(row)}{title}"
        )
        # Record fields and journal titles are untrusted terminal content.
        click.echo(re.sub(r"[\x00-\x1f\x7f-\x9f]", "", text))
    pct = 100 * summary["linked"] / summary["sessions"] if summary["sessions"] else 0.0
    click.echo(
        f"\n{summary['sessions']} sessions, {summary['linked']} linked ({pct:.0f}%), "
        f"{summary['threads']} threads"
    )


@cli.command()
@click.argument("session_id")
@_thread_options
@click.pass_context
def thread(
    ctx: click.Context,
    session_id: str,
    since: str,
    agent: str,
    journal_root: Path | None,
    no_journals: bool,
    min_weight: float,
    coherence: float,
    as_json: bool,
) -> None:
    """Show one session's ancestry and descendants (id or unique prefix)."""
    rows, _ = _thread_forest(ctx, since, agent, journal_root, no_journals, min_weight, coherence)
    by_id = {str(r["id"]): r for r in rows}
    matches = [k for k in by_id if k == session_id] or [
        k for k in by_id if k.startswith(session_id)
    ]
    if len(matches) != 1:
        problem = "not found" if not matches else f"ambiguous ({len(matches)} matches)"
        raise click.ClickException(f"session {session_id!r} {problem} in --since {since}")
    target = by_id[matches[0]]

    ancestry: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = target
    while cur is not None:
        ancestry.append(cur)
        pid = cur["predecessor"]
        cur = by_id.get(str(pid)) if pid is not None else None
    ancestry.reverse()

    children: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r["predecessor"] is not None:
            children.setdefault(str(r["predecessor"]), []).append(r)
    descendants: list[tuple[int, dict[str, Any]]] = []
    stack = [(1, c) for c in reversed(children.get(str(target["id"]), []))]
    while stack:
        depth, r = stack.pop()
        descendants.append((depth, r))
        stack.extend((depth + 1, c) for c in reversed(children.get(str(r["id"]), [])))

    if as_json:
        click.echo(
            json.dumps(
                {
                    "session": target,
                    "ancestry": ancestry[:-1],
                    "descendants": [dict(r, depth=d) for d, r in descendants],
                },
                indent=2,
            )
        )
        return

    def line(r: dict[str, Any], indent: int) -> str:
        mark = "*" if r is target else " "
        title = f"  {r['title']}" if r.get("title") else ""
        return (
            f"{mark} {'  ' * indent}{_fmt_ts(r['start'])}  {str(r['id'])[:8]}  "
            f"{_fmt_link(r)}{title}"
        )

    for r in ancestry:
        click.echo(re.sub(r"[\x00-\x1f\x7f-\x9f]", "", line(r, 0)))
    for depth, r in descendants:
        click.echo(re.sub(r"[\x00-\x1f\x7f-\x9f]", "", line(r, depth)))


# -- append ------------------------------------------------------------------


@cli.command()
@click.option("--harness", default="unknown", help="Harness name")
@click.option("--model", default="unknown", help="Model name")
@click.option("--run-type", default="autonomous", help="Run type")
@click.option("--category", default=None, help="Category (e.g. code, content)")
@click.option("--outcome", default="unknown", help="Session outcome")
@click.option("--duration", type=int, default=0, help="Duration in seconds")
@click.option("--selector-mode", default=None, help="Selector mode used")
@click.option("--journal-path", default=None, help="Path to journal entry")
@click.option("--deliverables", multiple=True, help="Commit SHAs, PR URLs")
@click.pass_context
def append(
    ctx: click.Context,
    harness: str,
    model: str,
    run_type: str,
    category: str | None,
    outcome: str,
    duration: int,
    selector_mode: str | None,
    journal_path: str | None,
    deliverables: tuple[str, ...],
) -> None:
    """Append a session record.

    Deprecated: use 'sync' to import sessions from trajectories, or 'annotate'
    to correct metadata on an existing record.
    """
    click.echo(
        "Warning: 'append' is deprecated. Use 'sync' to import sessions from trajectories "
        "or 'annotate' to correct metadata on an existing record.",
        err=True,
    )
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    record = SessionRecord(
        harness=harness,
        model=model,
        run_type=run_type,
        category=category,
        outcome=outcome,
        duration_seconds=duration,
        selector_mode=selector_mode,
        journal_path=journal_path,
        deliverables=list(deliverables),
    )
    path = store.append(record)
    click.echo(f"Appended session {record.session_id} to {path}")


# -- annotate ----------------------------------------------------------------


@cli.command()
@click.argument("session_id")
@click.option("--model", default=None, help="Override model name")
@click.option("--harness", default=None, help="Override harness")
@click.option("--run-type", default=None, help="Override run type")
@click.option("--category", default=None, help="Override category")
@click.option(
    "--outcome",
    default=None,
    type=click.Choice(["productive", "noop", "failed", "unknown", "violated_policy"]),
    help="Override outcome",
)
@click.option(
    "--duration",
    type=click.IntRange(min=0),
    default=None,
    help="Override duration in seconds (must be non-negative)",
)
@click.option("--journal-path", default=None, help="Override journal path")
@click.option(
    "--selector-mode",
    default=None,
    help="Override selector mode (e.g. scored, llm-context)",
)
@click.option(
    "--trigger",
    default=None,
    type=click.Choice(["timer", "dispatch", "manual", "spawn"]),
    help="Override trigger",
)
@click.option(
    "--token-count", type=click.IntRange(min=0), default=None, help="Override token count"
)
@click.option(
    "--recommended-category",
    default=None,
    help="Override recommended category (from Thompson sampling / CASCADE)",
)
@click.option(
    "--subagent-summary",
    default=None,
    help=(
        "Override subagent summary fields as a JSON object merged into the "
        "extracted summary (e.g. '{\"subagents_total\": 3}' corrects just "
        "that counter). Annotated summaries are frozen against re-extraction "
        "on sync/regrade."
    ),
)
@click.option("--add-deliverable", multiple=True, help="Add deliverable(s) to existing list")
@click.option(
    "--json", "as_json", is_flag=True, help="Output updated record as JSON after applying changes"
)
@click.pass_context
def annotate(
    ctx: click.Context,
    session_id: str,
    model: str | None,
    harness: str | None,
    run_type: str | None,
    category: str | None,
    outcome: str | None,
    duration: int | None,
    journal_path: str | None,
    selector_mode: str | None,
    trigger: str | None,
    token_count: int | None,
    recommended_category: str | None,
    subagent_summary: str | None,
    add_deliverable: tuple[str, ...],
    as_json: bool,
) -> None:
    """Amend an existing session record by session ID (prefix match supported).

    Useful for manually correcting metadata extracted at sync time — for
    example fixing a misidentified model, reclassifying the outcome, or
    adding a journal path that wasn't set during the session.

    Only fields explicitly supplied are updated; all other fields are left
    unchanged.  To add deliverables without overwriting existing ones, use
    ``--add-deliverable``.  There is currently no option to replace the whole
    deliverables list; edit the session-records.jsonl file directly for that.
    """
    # Validate session_id first — its error message is more precise than the
    # no-op guard, so diagnose it regardless of what other options were passed.
    if not session_id:
        raise click.UsageError("Session ID must not be empty.")

    # Guard: if nothing was supplied, avoid a no-op rewrite (check before touching the store)
    nothing_supplied = (
        model is None
        and harness is None
        and run_type is None
        and category is None
        and outcome is None
        and duration is None
        and journal_path is None
        and selector_mode is None
        and trigger is None
        and token_count is None
        and recommended_category is None
        and subagent_summary is None
        and not add_deliverable
    )
    if nothing_supplied:
        raise click.UsageError(
            "No fields specified. Provide at least one option to update "
            "(e.g. --model, --outcome, --add-deliverable)."
        )

    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    store.sessions_dir.mkdir(parents=True, exist_ok=True)

    # Hold the store's exclusive lock across the whole load → mutate → rewrite
    # cycle so a concurrent writer cannot land between the load and the
    # rewrite and have its update clobbered by our stale in-memory copy.
    # SessionStore.lock() is reentrant, so the rewrite() below nests safely.
    with store.lock():
        records = store.load_all()

        if not records:
            raise click.ClickException("No session records found in store.")

        # Resolve by prefix — short IDs like "a1b2" are common; IDs are lowercase hex
        matches = [r for r in records if r.session_id.startswith(session_id)]
        if not matches:
            raise click.ClickException(
                f"No session found with ID prefix {session_id!r}. "
                "Run 'gptme-sessions query' to list available session IDs."
            )
        if len(matches) > 1:
            ids = ", ".join(r.session_id for r in matches)
            raise click.ClickException(
                f"Ambiguous prefix {session_id!r} matches {len(matches)} sessions: {ids}"
            )

        record = matches[0]

        def set_annotated(field: str, value: object) -> None:
            """Apply an explicit override and retain its operator provenance."""
            if field not in ANNOTATABLE_FIELDS:
                raise ValueError(f"unsupported annotation field: {field}")
            setattr(record, field, value)
            if field not in record.annotated_fields:
                record.annotated_fields.append(field)

        # Apply only the fields that were explicitly provided
        if model is not None:
            set_annotated("model", model)
        if harness is not None:
            set_annotated("harness", harness)
        if run_type is not None:
            set_annotated("run_type", normalize_run_type(run_type))
        if category is not None:
            set_annotated("category", category)
        if outcome is not None:
            set_annotated("outcome", outcome)
        if duration is not None:
            set_annotated("duration_seconds", duration)
        if journal_path is not None:
            set_annotated("journal_path", journal_path)
        if selector_mode is not None:
            set_annotated("selector_mode", selector_mode)
        if trigger is not None:
            set_annotated("trigger", trigger)
        if token_count is not None:
            set_annotated("token_count", token_count)
        if recommended_category is not None:
            set_annotated("recommended_category", recommended_category)
        if subagent_summary is not None:

            def _reject_constant(name: str) -> None:
                raise ValueError(f"non-finite JSON constant {name!r} is not allowed")

            try:
                parsed_summary = json.loads(subagent_summary, parse_constant=_reject_constant)
            except ValueError as e:
                raise click.BadParameter(
                    f"--subagent-summary must be a valid JSON object: {e}",
                    param_hint="--subagent-summary",
                ) from e
            if not isinstance(parsed_summary, dict):
                raise click.BadParameter(
                    "--subagent-summary must be a JSON object (e.g. '{\"subagents_total\": 3}')",
                    param_hint="--subagent-summary",
                )
            # Merge into the extracted summary so a partial correction does
            # not silently drop the other extracted counters.
            merged_summary: dict[str, Any] = dict(record.subagent_summary or {})
            merged_summary.update(parsed_summary)
            set_annotated("subagent_summary", merged_summary)
        if add_deliverable:
            existing = list(record.deliverables or [])
            for d in add_deliverable:
                if d not in existing:
                    existing.append(d)
            record.deliverables = existing
            # An explicit deliverable overrides a persisted ownership
            # exclusion; otherwise the next sync would prune it again.
            lift_foreign_exclusions(record, add_deliverable)

        store.rewrite(records)

    if as_json:
        click.echo(json.dumps(record.to_dict(), indent=2, default=str))
    else:
        click.echo(f"Updated session {record.session_id}.")


# -- auto-tag ----------------------------------------------------------------


@cli.command("auto-tag")
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=10,
    show_default=True,
    help="Maximum number of matching records to process",
)
@click.option(
    "--retag-all",
    is_flag=True,
    help="Retag records even when they already have a category",
)
@click.option(
    "--mapping-file",
    type=click.Path(path_type=Path, exists=True),  # type: ignore[type-var]
    default=None,
    help="Optional YAML mapping of 'pattern: category' overrides",
)
@click.option("--dry-run", is_flag=True, help="Show category changes without rewriting the store")
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON")
@click.pass_context
def auto_tag(
    ctx: click.Context,
    limit: int,
    retag_all: bool,
    mapping_file: Path | None,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Assign categories to session records from trajectory-derived signals."""
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.load_all()
    if not records:
        click.echo("No records in store.")
        return

    targets = _select_auto_tag_targets(records, limit=limit, retag_all=retag_all)
    if not targets:
        scope = "records" if retag_all else "untagged records"
        click.echo(f"No {scope} matched the auto-tag selection.")
        return

    override_rules = _load_auto_tag_mapping(mapping_file) if mapping_file else []
    results: list[dict[str, Any]] = []
    changed = 0
    unchanged = 0
    skipped = 0

    for record in targets:
        row: dict[str, Any] = {
            "session_id": record.session_id,
            "previous_category": record.category,
            "trajectory_path": record.trajectory_path,
        }
        if not record.trajectory_path:
            row["status"] = "skipped"
            row["reason"] = "missing trajectory_path"
            results.append(row)
            skipped += 1
            continue

        traj_path = Path(record.trajectory_path)
        if not traj_path.exists():
            row["status"] = "skipped"
            row["reason"] = "trajectory_path does not exist"
            results.append(row)
            skipped += 1
            continue

        try:
            extract_result = extract_from_path(traj_path)
        except Exception as exc:
            row["status"] = "skipped"
            row["reason"] = f"signal extraction failed: {exc}"
            results.append(row)
            skipped += 1
            continue

        candidate_paths = [
            value
            for value in [
                record.project,
                record.journal_path,
                record.trajectory_path,
                *extract_result.get("file_writes", []),
                *extract_result.get("journal_paths", []),
            ]
            if isinstance(value, str) and value
        ]
        override = _match_auto_tag_override(override_rules, candidate_paths)
        inferred_category = cast(str | None, extract_result.get("inferred_category"))
        category: str | None
        if override is not None:
            category, pattern = override
            source = f"mapping:{pattern}"
        else:
            category = inferred_category
            source = "signals"

        if not category:
            row["status"] = "skipped"
            row["reason"] = "no category inferred"
            results.append(row)
            skipped += 1
            continue

        row["category"] = category
        row["source"] = source
        if record.category == category:
            row["status"] = "unchanged"
            unchanged += 1
        else:
            row["status"] = "updated" if not dry_run else "would-update"
            changed += 1
            if not dry_run:
                record.category = category
        results.append(row)

    if changed and not dry_run:
        store.rewrite(records)

    if as_json:
        click.echo(json.dumps(results, indent=2))
    else:
        for row in results:
            status = row["status"]
            session_id = str(row["session_id"])
            if status == "skipped":
                click.echo(f"{session_id:<12}  skipped      {row['reason']}")
                continue
            previous = row.get("previous_category") or "?"
            current = row.get("category") or "?"
            click.echo(
                f"{session_id:<12}  {status:<11}  {previous:<14} -> {current:<14}  [{row['source']}]"
            )

        summary_verb = "Would tag" if dry_run else "Tagged"
        click.echo(
            f"\n{summary_verb} {changed} record(s); {unchanged} unchanged; {skipped} skipped."
        )


@cli.command()
@click.option(
    "--min-overlap",
    type=click.FloatRange(0.0, 1.0),
    default=0.6,
    show_default=True,
    help="Minimum Jaccard time-overlap (intersection/union) for two "
    "same-harness records to count as duplicates",
)
@click.option("--dry-run", is_flag=True, help="Show the merge plan without rewriting the store")
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON")
@click.pass_context
def dedup(
    ctx: click.Context,
    min_overlap: float,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Merge duplicate session records into the richer record.

    Two records are duplicates when they share a harness and their time
    intervals overlap by at least ``--min-overlap`` (Jaccard:
    intersection/union). The richest record in each
    group is kept and enriched with any metadata it was missing; the other
    records are tagged with ``duplicate_of`` so analytics can filter them out.

    Records are **never deleted** — trajectory/session data is preserved
    (re-running is idempotent: already-merged duplicates are skipped).
    """
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.load_all()
    if not records:
        click.echo("No records in store.")
        return

    groups = _find_duplicate_groups(records, min_overlap=min_overlap)
    if not groups:
        click.echo("No duplicate session records found.")
        return

    results: list[dict[str, Any]] = []
    merged_count = 0
    for group in groups:
        keeper = group[0]
        dup_rows: list[dict[str, Any]] = []
        for dup in group[1:]:
            if dup._legacy_fields.get("duplicate_of"):
                # Already merged in a prior run — keep idempotent.
                continue
            filled = _merge_into_keeper(keeper, dup, apply=not dry_run)
            if not dry_run:
                dup._legacy_fields["duplicate_of"] = keeper.session_id
            dup_rows.append(
                {
                    "session_id": dup.session_id,
                    "richness": _record_richness(dup),
                    "merged_fields": filled,
                    "status": "would-merge" if dry_run else "merged",
                }
            )
            merged_count += 1
        if dup_rows:
            results.append(
                {
                    "keeper": keeper.session_id,
                    "keeper_richness": _record_richness(keeper),
                    "harness": keeper.harness or "unknown",
                    "duplicates": dup_rows,
                }
            )

    if not results:
        click.echo("No new duplicates to merge (all already deduped).")
        return

    if merged_count and not dry_run:
        store.rewrite(records)

    if as_json:
        click.echo(json.dumps(results, indent=2))
    else:
        for row in results:
            click.echo(
                f"keeper {row['keeper']} ({row['harness']}, richness={row['keeper_richness']}):"
            )
            for dup in row["duplicates"]:
                fields = ", ".join(dup["merged_fields"]) or "no new fields"
                click.echo(
                    f"  {dup['status']:<11}  {dup['session_id']:<12}  "
                    f"richness={dup['richness']:<3}  [{fields}]"
                )
        summary_verb = "Would merge" if dry_run else "Merged"
        click.echo(
            f"\n{summary_verb} {merged_count} duplicate record(s) into {len(results)} keeper(s)."
        )


# -- discover ----------------------------------------------------------------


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
@click.pass_context
def discover(
    ctx: click.Context,
    harness: str | None,
    since: str,
    signals: bool,
    unsynced: bool,
    as_json: bool,
    root_specs: tuple[str, ...],
) -> None:
    """Discover trajectories from gptme, Claude Code, Codex, Copilot, and Pi.

    Shows a sync-status indicator for each session:
    [S] already imported into the store, [ ] not yet synced.
    Use --unsynced to list only sessions pending import.
    """
    roots = _parse_roots(root_specs)
    since_days = _parse_since(since) or 7
    today = date.today()
    # Discovery scans whole-day session dirs; round sub-day windows up to a day.
    start = today - timedelta(days=math.ceil(since_days))

    discovered: list[dict] = []
    for name, date_key in _DISCOVER_DATE_KEYS:
        if harness not in (None, name):
            continue
        for p in discover_harness_sessions(name, start, today, roots.get(name)):
            if name == "gptme":
                jsonl = p / "conversation.jsonl"
                p = jsonl if jsonl.exists() else p
            discovered.append(
                {
                    "harness": name,
                    "path": str(p),
                    "session_date": session_date_from_path(date_key, p),
                }
            )

    # Sort chronologically across all harnesses; entries without a date sort last.
    discovered.sort(key=lambda e: e.get("session_date") or date.max)

    # Mark each entry as synced or not by cross-referencing the store.
    # Normalize paths so symlinks/relative paths don't cause false mismatches.
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.load_all()
    existing_paths = _existing_session_paths(records)
    for entry in discovered:
        entry["synced"] = _normalize_session_path(entry["path"]) in existing_paths

    total_discovered = len(discovered)

    # Apply --unsynced filter before signal extraction (avoid wasted work).
    if unsynced:
        discovered = [e for e in discovered if not e["synced"]]

    # Optionally enrich with signals
    if signals:
        for entry in discovered:
            try:
                result = extract_from_path(Path(entry["path"]))
                entry["grade"] = result["grade"]
                entry["productive"] = result["productive"]
                entry["tool_calls"] = sum(result["tool_calls"].values())
                entry["git_commits"] = len(result["git_commits"])
                entry["error_count"] = result["error_count"]
            except Exception as exc:  # noqa: BLE001
                entry["signals_error"] = str(exc)

    if as_json:
        # Always emit a wrapper object so the schema is consistent regardless
        # of whether --unsynced is used.  Consumers can always read
        # ``output["sessions"]`` without branching on the flag.
        # ``total_discovered`` lets callers distinguish "nothing found in
        # window" (total_discovered=0, sessions=[]) from "all already synced"
        # (total_discovered>0, sessions=[]) when --unsynced is active.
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
                click.echo(
                    f"All {total_discovered} session(s) in the last {_fmt_since(since_days)} are already synced."
                )
            else:
                click.echo(f"No sessions found in the last {_fmt_since(since_days)}.")
            return
        harness_width = max(len(e["harness"]) for e in discovered)
        for entry in discovered:
            path_str = entry["path"]
            harness_str = entry["harness"].ljust(harness_width)
            sync_flag = "S" if entry["synced"] else " "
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
        else:
            unsynced_count = sum(1 for e in discovered if not e["synced"])
            synced_count = len(discovered) - unsynced_count
            footer = f", {synced_count} synced, {unsynced_count} pending"
        click.echo(f"\n{len(discovered)} session(s) found ({start} to {today})" + footer)


# -- signals -----------------------------------------------------------------


@cli.command()
@click.argument("path", type=click.Path(path_type=Path))  # type: ignore[type-var]
@click.option(
    "--json", "as_json", is_flag=True, help="Output as JSON (default: human-readable summary)"
)
@click.option("--grade", is_flag=True, help="Output grade only (float 0.0-1.0)")
@click.option("--usage", is_flag=True, help="Output token usage breakdown")
@click.option(
    "--llm-judge",
    is_flag=True,
    help="Run LLM-as-judge scoring (requires anthropic or gptme package)",
)
@click.option("--goals", default=None, help="Agent goals for LLM judge (default: generic)")
@click.option("--category", "judge_category", default=None, help="Category hint for LLM judge")
@click.option(
    "--model",
    "judge_model",
    default=None,
    help="Judge model ID. Anthropic IDs (claude-*, anthropic/*) use the anthropic SDK; "
    "other provider-prefixed IDs (openrouter/..., openai-subscription/..., lmstudio/...) "
    "route via gptme.llm.reply. Default: GPTME_SESSIONS_JUDGE_MODEL environment override "
    "or claude-haiku-4-5-20251001.",
)
def signals(
    path: Path,
    as_json: bool,
    grade: bool,
    usage: bool,
    llm_judge: bool,
    goals: str | None,
    judge_category: str | None,
    judge_model: str | None,
) -> None:
    """Extract productivity signals from a gptme or Claude Code trajectory (.jsonl)."""
    # Validate mutual exclusivity
    flags = sum([as_json, grade, usage])
    if flags > 1:
        raise click.UsageError("--json, --grade, and --usage are mutually exclusive")

    if not path.is_file():
        if path.is_dir():
            raise click.BadParameter(
                f"{path} is a directory, expected a .jsonl file", param_hint="'PATH'"
            )
        else:
            raise click.BadParameter(f"{path} not found", param_hint="'PATH'")
    try:
        result = extract_from_path(path)
    except PermissionError:
        raise click.ClickException(f"cannot read {path}: permission denied")
    except UnicodeDecodeError:
        raise click.ClickException(f"{path} contains non-UTF-8 content")

    # Run LLM judge if requested (skip with --grade/--usage — result not displayed in those modes)
    if llm_judge and not (grade or usage):
        from .judge import judge_from_signals

        judge_kwargs: dict = {}
        if goals:
            judge_kwargs["goals"] = goals
        if judge_model:
            judge_kwargs["model"] = judge_model
        verdict = judge_from_signals(
            result,
            category=judge_category,
            **judge_kwargs,
        )
        if verdict:
            result["llm_judge"] = verdict
        else:
            click.echo(
                "LLM judge: unavailable (missing API key, SDK, or judge returned no result)",
                err=True,
            )

    if grade:
        click.echo(f"{result['grade']:.4f}")
        return
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return
    if usage:
        u = result.get("usage")
        if u:
            if u.get("total_tokens", 0) > 0:
                click.echo(
                    f"input={u.get('input_tokens', 0)} "
                    f"output={u.get('output_tokens', 0)} "
                    f"cache_read={u.get('cache_read_tokens', 0)} "
                    f"cache_create={u.get('cache_creation_tokens', 0)} "
                    f"total={u['total_tokens']}"
                )
            elif u.get("rate_limit_primary_pct") is not None:
                primary = u["rate_limit_primary_pct"]
                secondary = u.get("rate_limit_secondary_pct")
                sec_str = f" secondary={secondary:.1f}%" if secondary is not None else ""
                click.echo(
                    f"Rate limits: primary={primary:.1f}%{sec_str} (no absolute token counts)"
                )
        return

    # Human-readable summary
    tc = result["tool_calls"]
    total_tools = sum(tc.values())
    steps = result.get("steps", 0)
    click.echo(f"Format: {result.get('format', 'gptme')}")
    tools_per_step = f" ({total_tools / steps:.1f} tools/step)" if steps else ""
    click.echo(
        f"Tool calls: {total_tools} in {steps} step(s){tools_per_step} "
        f"({', '.join(f'{t}:{n}' for t, n in sorted(tc.items(), key=lambda x: -x[1])[:5])})"
    )
    click.echo(f"Git commits: {len(result['git_commits'])}")
    unique_writes = len(set(result["file_writes"]))
    total_writes = len(result["file_writes"])
    write_str = (
        str(unique_writes)
        if unique_writes == total_writes
        else f"{unique_writes} unique ({total_writes} total)"
    )
    click.echo(f"File writes: {write_str}")
    click.echo(f"Errors: {result['error_count']}")
    click.echo(f"Retries: {result['retry_count']}")
    duration_s = result.get("session_duration_s")
    # None means the trajectory carries too few timestamps to measure (agy, grok).
    click.echo(f"Duration: {duration_s}s" if duration_s is not None else "Duration: unknown")
    click.echo(f"Productive: {result['productive']}")
    click.echo(f"Grade: {result['grade']:.4f}")
    if result.get("usage"):
        u = result["usage"]
        if "total_tokens" in u:
            click.echo(
                f"Tokens: {u['total_tokens']:,} total "
                f"(in={u.get('input_tokens', 0):,} out={u.get('output_tokens', 0):,} "
                f"cache_create={u.get('cache_creation_tokens', 0):,} "
                f"cache_read={u.get('cache_read_tokens', 0):,})"
            )
        elif u.get("rate_limit_primary_pct") is not None:
            primary = u["rate_limit_primary_pct"]
            secondary = u.get("rate_limit_secondary_pct")
            sec_str = f" secondary={secondary:.1f}%" if secondary is not None else ""
            click.echo(f"Rate limits: primary={primary:.1f}%{sec_str} (no absolute token counts)")
    if result.get("llm_judge"):
        j = result["llm_judge"]
        click.echo(f"LLM Judge: {j['score']:.2f} ({j['model']}) — {j['reason']}")
    if result["deliverables"]:
        click.echo("Deliverables:")
        for d in result["deliverables"][:10]:
            click.echo(f"  - {d}")


# -- transcript --------------------------------------------------------------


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

    # Human-readable summary
    click.echo(f"Harness:      {t.harness}")
    click.echo(f"Session ID:   {t.session_id}")
    if t.session_name:
        click.echo(f"Session name: {t.session_name}")
    if t.project:
        click.echo(f"Project:      {t.project}")
    if t.model:
        click.echo(f"Model:        {t.model}")
    if t.started_at:
        click.echo(f"Started at:   {t.started_at}")
    if t.last_activity:
        click.echo(f"Last activity: {t.last_activity}")
    if t.file_modified_at:
        click.echo(f"File modified: {t.file_modified_at} (no message timestamps)")
    click.echo(f"Messages:     {len(t.messages)}")
    click.echo(f"Capabilities: {', '.join(t.capabilities) or 'none'}")
    click.echo(f"Schema:       v{t.schema_version}")

    if t.messages:
        click.echo("\nTranscript (first 5 messages):")
        for msg in t.messages[:5]:
            ts_str = f"[{msg.timestamp[:19]}] " if msg.timestamp else ""
            if msg.tool_name:
                click.echo(
                    f"  {ts_str}{msg.role} → {msg.tool_name}({json.dumps(msg.tool_input or {})})"
                )
            elif msg.role == "tool_result":
                content_preview = (msg.content or "")[:80].replace("\n", "\\n")
                err_flag = " [ERROR]" if msg.is_error else ""
                click.echo(f"  {ts_str}tool_result{err_flag}: {content_preview}")
            else:
                content_preview = (msg.content or "")[:80].replace("\n", "\\n")
                label = "reasoning" if msg.is_reasoning else msg.role
                click.echo(f"  {ts_str}{label}: {content_preview}")


@cli.command()
@click.argument("target")
@click.option(
    "--raw-system",
    is_flag=True,
    help="Show initial system messages instead of collapsing them",
)
@click.option(
    "--tool-input",
    is_flag=True,
    help="Show structured tool inputs for tool calls",
)
@click.option(
    "--tool-results",
    type=click.Choice(["summary", "full", "hide"], case_sensitive=False),
    default="summary",
    show_default=True,
    help="How to render tool result payloads",
)
@click.option(
    "--tail",
    type=click.IntRange(min=1),
    help="Render only the last N normalized messages",
)
@click.pass_context
def replay(
    ctx: click.Context,
    target: str,
    raw_system: bool,
    tool_input: bool,
    tool_results: str,
    tail: int | None,
) -> None:
    """Replay a completed session in the terminal.

    TARGET can be either a trajectory path or a session-record ID prefix.
    """
    try:
        transcript = resolve_replay_target(target, sessions_dir=ctx.obj["sessions_dir"])
    except UnicodeDecodeError:
        # Must precede ValueError: UnicodeDecodeError is a subclass. Preserve
        # the path-naming message the signals/transcript commands give.
        raise click.ClickException(f"{target} contains non-UTF-8 content")
    except (FileNotFoundError, ValueError) as exc:
        raise click.ClickException(str(exc))
    except PermissionError:
        raise click.ClickException(f"cannot read {target}: permission denied")

    tool_results_mode = cast(ToolResultsMode, tool_results)
    click.echo(
        render_replay(
            transcript,
            raw_system=raw_system,
            show_tool_input=tool_input,
            tool_results=tool_results_mode,
            tail=tail,
        ),
        nl=False,
    )


# -- sync --------------------------------------------------------------------


@cli.command()
@click.option(
    "--harness",
    type=click.Choice(DISCOVERY_HARNESS_CHOICES),
    default=None,
    help="Limit to a specific harness (default: all)",
)
@click.option("--since", default="14d", help="How far back to scan (e.g. 7d, 30d). Default: 14d")
@click.option(
    "--signals/--no-signals",
    "with_signals",
    default=True,
    show_default=True,
    help="Extract duration, tokens, model, cost and outcome from each trajectory. "
    "--no-signals is faster but writes placeholder records (duration 0, no tokens) "
    "that stats and cost cannot use; a later sync backfills them.",
)
@click.option("--dry-run", is_flag=True, help="Show what would be imported without writing")
@click.option(
    "--project",
    "projects",
    multiple=True,
    help=(
        "Only import sessions whose project is this path (repeatable). Without it, "
        "sync imports sessions from every project, including headless calls run "
        "from other directories. With --fix-timestamps, only fixes records whose "
        "stored project matches."
    ),
)
@click.option(
    "--fix-timestamps",
    is_flag=True,
    help="Backfill correct timestamps for existing records from their trajectory paths",
)
@click.option(
    "--root",
    "root_specs",
    multiple=True,
    metavar="HARNESS=PATH",
    help="Scan PATH (globs ok) instead of HARNESS's default log root; repeatable. "
    "Default roots follow env vars: " + ROOT_ENV_HELP,
)
@click.pass_context
def sync(
    ctx: click.Context,
    harness: str | None,
    since: str,
    with_signals: bool,
    dry_run: bool,
    projects: tuple[str, ...],
    fix_timestamps: bool,
    root_specs: tuple[str, ...],
) -> None:
    """Discover trajectory files and import them into the session store.

    Scans known trajectory directories for gptme, Claude Code, Codex, Copilot,
    and Pi sessions and appends a
    :class:`~gptme_sessions.record.SessionRecord` for each one not already in
    the store.

    By default each trajectory is read for its signals (outcome, duration,
    tokens, model, cost, deliverables), so records are ready for ``stats``,
    ``cost`` and ``runs``.  ``--no-signals`` skips that for a fast index-only
    import; those records carry placeholder values until a later ``sync``.

    Re-running ``sync`` is safe: sessions already in the store (matched by
    trajectory path) are skipped, except that records missing signals (e.g.
    ``outcome=unknown`` from an earlier ``--no-signals`` sync) are backfilled
    in place.

    Source trajectories are never copied, moved, rewritten, or deleted. Pi
    native sessions are historical artifacts; retain or back up the source
    tree so the stored ``trajectory_path`` remains readable.
    """
    roots = _parse_roots(root_specs)
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])

    # Handle --fix-timestamps: correct timestamps on existing records using
    # session dates extracted from their trajectory paths.
    if fix_timestamps:
        existing_records = store.load_all()
        if not existing_records:
            click.echo("No records in store to fix.")
            return
        # --project scopes which records get fixed by their stored project;
        # the store is still rewritten as a whole.
        candidates = existing_records
        if projects:
            wanted = {_normalize_project(p) for p in projects}
            candidates = [
                rec
                for rec in existing_records
                if _project_matches(
                    {
                        "harness": rec.harness,
                        "project": rec.project,
                        "path": rec.trajectory_path,
                    },
                    wanted,
                )
            ]
        fixed = 0
        for rec in candidates:
            if not rec.trajectory_path:
                continue
            h = rec.harness or "unknown"
            traj = Path(rec.trajectory_path)
            # Prefer the real start time from the trajectory; fall back to
            # session_date at midnight when the trajectory can't be read.
            real_dt = session_datetime_from_path(h, traj) if traj.is_file() else None
            if real_dt:
                correct_ts = real_dt.isoformat()
                new_prefix = real_dt.date().isoformat()
            else:
                sd = session_date_from_path(h, traj)
                if sd is None:
                    continue
                correct_ts = f"{sd.isoformat()}T00:00:00+00:00"
                new_prefix = sd.isoformat()

            # Detect noon-UTC placeholder: synthetic 12:00:00 timestamps
            # produced by the old sync path. We include records whose duration
            # was later backfilled by --with-signals — those still have the
            # wrong time even though duration_seconds is now non-zero.
            is_noon_placeholder = (
                real_dt is not None
                and rec.timestamp[11:19] == "12:00:00"
                and real_dt.isoformat()[11:19] != "12:00:00"
            )
            needs_fix = not rec.timestamp.startswith(new_prefix) or is_noon_placeholder
            if needs_fix:
                if dry_run:
                    click.echo(
                        f"  would fix: {rec.session_id}  {rec.timestamp[:19]} → {correct_ts[:19]}"
                    )
                else:
                    rec.timestamp = correct_ts
                fixed += 1
        if not dry_run and fixed:
            store.rewrite(existing_records)
        scope = " matching --project" if projects else ""
        click.echo(
            f"{'Would fix' if dry_run else 'Fixed'} {fixed} timestamp(s) "
            f"out of {len(candidates)} record(s){scope}."
        )
        return

    since_days = _parse_since(since)  # None means "all time"
    since_days_effective = since_days if since_days is not None else 36500  # ~100 years
    discovered = _discover_all(since_days=since_days_effective, harness_filter=harness, roots=roots)
    if projects:
        wanted = {_normalize_project(p) for p in projects}
        discovered = [e for e in discovered if _project_matches(e, wanted)]

    if not discovered:
        window_desc = f"last {_fmt_since(since_days)}"
        click.echo(f"No sessions found in the {window_desc}.")
        return

    # Build lookup structures for deduplication and in-place updates.
    existing_records = store.load_all()
    original_records = {record.session_id: record.to_dict() for record in existing_records}
    existing_by_path: dict[str, SessionRecord] = {}
    for record in existing_records:
        # ``journal_path`` held trajectories in records written before the
        # dedicated trajectory_path field existed. Keep both source keys for
        # backward-compatible deduplication, but compare canonical spellings so
        # relative paths and symlink aliases cannot import the same session twice.
        for stored_path in (record.journal_path, record.trajectory_path):
            if stored_path:
                existing_by_path[_normalize_session_path(stored_path)] = record

    new_records: list[SessionRecord] = []
    updated_paths: set[str] = set()
    imported = 0
    updated = 0
    skipped = 0
    duplicates = 0
    signal_failures = 0

    # Warn when a large number of new sessions would be imported.
    # This catches accidental wide-window syncs (e.g. --since 90d) that inflate stats.
    discovered_paths = {_normalize_session_path(entry["path"]) for entry in discovered}
    new_count_estimate = len(discovered_paths - existing_by_path.keys())
    if not dry_run and new_count_estimate > 100:
        window_warn = _fmt_since(since_days)
        click.echo(
            f"Warning: {new_count_estimate} new session(s) would be imported "
            f"(window: {window_warn}). Use --dry-run to preview. Proceeding...",
            err=True,
        )

    seen_discovered_paths: set[str] = set()
    for entry in discovered:
        path_str = _normalize_session_path(entry["path"])
        traj_path = Path(path_str)

        # Discovery normally canonicalizes aliases, but retain this import-side
        # guard for alternative discovery providers and files that race through
        # different spellings within one batch.
        if path_str in seen_discovered_paths:
            duplicates += 1
            continue
        seen_discovered_paths.add(path_str)

        if path_str in existing_by_path:
            existing = existing_by_path[path_str]
            if existing.harness == "claude-code" and traj_path.is_file():
                try:
                    validate_claude_trajectory(traj_path, existing.cc_session_uuid)
                except TrajectoryIdentityError as exc:
                    click.echo(f"  skipping {existing.session_id}: {exc}", err=True)
                    continue
            needs_update = False
            signal_extraction_failed = False

            # Update model if it was previously unknown and we now know it.
            entry_model = entry.get("model")
            if (
                entry_model
                and "model" not in existing.annotated_fields
                and (not existing.model or existing.model == "unknown")
            ):
                existing.model = entry_model
                needs_update = True

            # Backfill session_name and project if missing.
            if not existing.session_name and entry.get("session_name"):
                existing.session_name = entry["session_name"]
                needs_update = True
            if not existing.project and entry.get("project"):
                existing.project = entry["project"]
                needs_update = True

            usage_backfill_needed = any(
                getattr(existing, field) is None
                for field in _usage_backfill_fields(existing.harness)
            )
            # Pre-wake_summary CC records have a known outcome and full usage, so
            # no other trigger would ever re-extract them.
            wake_backfill_needed = (
                existing.harness == "claude-code" and existing.wake_summary is None
            )
            source_revision = _trajectory_revision(traj_path) if traj_path.is_file() else None
            # Cheap backfill for non-resumable harnesses: stamp revision once
            # the source file is still readable. Pi and agy keep
            # revision as an extract-success marker so a failed extract can
            # retry instead of looking "up to date".
            if (
                existing.harness not in {"pi", "agy"}
                and source_revision is not None
                and existing.trajectory_revision is None
                and "trajectory_revision" not in existing.annotated_fields
            ):
                existing.trajectory_revision = source_revision
                needs_update = True
            # Any harness's file can still be growing when a default sync reads
            # it, so a changed source revision re-extracts monotonically
            # (gptme-contrib#3334): an in-progress snapshot must not freeze.
            resumable_source_changed = source_revision is not None and (
                source_revision != existing.trajectory_revision
                or (
                    existing.harness == "pi"
                    and existing.trajectory_extract_version != PI_EXTRACTION_SCHEMA_VERSION
                )
            )

            if (
                with_signals
                and traj_path.is_file()
                and (
                    existing.outcome == "unknown"
                    or usage_backfill_needed
                    or wake_backfill_needed
                    or resumable_source_changed
                )
            ):
                if not dry_run:
                    try:
                        result = extract_from_path(traj_path)
                        if resumable_source_changed or existing.harness in {"pi", "agy"}:
                            needs_update |= _refresh_resumable_extract_result(existing, result)
                        else:
                            # First-time backfill: fill gaps, keep annotations.
                            needs_update |= _apply_extract_result_to_record(existing, result)
                        # Persist the revision captured before extraction.
                        # If the source appends concurrently, the next sync sees a
                        # different revision and re-extracts the unseen tail.
                        if source_revision is not None and (
                            existing.trajectory_revision != source_revision
                        ):
                            existing.trajectory_revision = source_revision
                            needs_update = True
                        if (
                            existing.harness == "pi"
                            and existing.trajectory_extract_version != PI_EXTRACTION_SCHEMA_VERSION
                        ):
                            existing.trajectory_extract_version = PI_EXTRACTION_SCHEMA_VERSION
                            needs_update = True
                    except Exception as exc:
                        signal_failures += 1
                        signal_extraction_failed = True
                        click.echo(
                            f"  warning: signals extraction failed for {path_str}: {exc}",
                            err=True,
                        )
                else:
                    needs_update = True  # mark for dry-run reporting
            elif (
                with_signals
                and not traj_path.is_file()
                and (existing.outcome == "unknown" or usage_backfill_needed)
            ):
                click.echo(
                    f"  warning: trajectory not found, cannot backfill signals for {path_str}",
                    err=True,
                )

            if needs_update:
                if dry_run:
                    click.echo(f"  would update: {entry['harness']:14s}  {path_str}")
                    updated_paths.add(path_str)
                else:
                    updated_paths.add(path_str)
                    updated += 1
            elif not signal_extraction_failed:
                skipped += 1
            continue

        # Build the record with correct timestamp from the trajectory's first
        # event (not now()).  Without this, all bulk-synced records either get
        # today's timestamp (skewing daily stats) or a noon-UTC placeholder
        # (which collapses many sessions to a single hour and breaks hourly
        # analytics).  Read the real first-event datetime when possible;
        # fall back to noon-UTC on the session_date only if the trajectory
        # has no readable timestamp.
        session_dt: datetime | None = (
            session_datetime_from_path(entry["harness"], traj_path) if traj_path.is_file() else None
        )
        session_date: date | None = entry.get("session_date")
        record_kwargs: dict = {
            "harness": entry["harness"],
            "trajectory_path": path_str,  # used for deduplication on re-sync
        }
        if session_dt:
            record_kwargs["timestamp"] = session_dt.isoformat()
        elif session_date:
            record_kwargs["timestamp"] = datetime(
                session_date.year,
                session_date.month,
                session_date.day,
                12,
                0,
                0,
                tzinfo=timezone.utc,
            ).isoformat()
        if entry.get("model"):
            record_kwargs["model"] = entry["model"]
        if entry.get("session_name"):
            record_kwargs["session_name"] = entry["session_name"]
        if entry.get("project"):
            record_kwargs["project"] = entry["project"]

        if with_signals and traj_path.is_file() and not dry_run:
            try:
                source_revision = _trajectory_revision(traj_path)
                result = extract_from_path(traj_path)
                _apply_extract_result_to_kwargs(record_kwargs, result)
                if source_revision is not None:
                    record_kwargs["trajectory_revision"] = source_revision
                if entry["harness"] == "pi":
                    record_kwargs["trajectory_extract_version"] = PI_EXTRACTION_SCHEMA_VERSION
            except Exception as exc:
                signal_failures += 1
                click.echo(
                    f"  warning: signals extraction failed for {path_str}: {exc}",
                    err=True,
                )

        if dry_run:
            click.echo(f"  would import: {entry['harness']:14s}  {path_str}")
        else:
            new_records.append(SessionRecord(**record_kwargs))
            imported += 1

    if not dry_run:
        if updated_paths:
            # Rewrite the store to persist in-place mutations on existing_records.
            # Extraction happens outside the lock; three-way merge a final
            # locked re-read so no concurrent record mutation is lost.
            with store.lock():
                _merge_concurrent_record_updates(
                    existing_records, store.load_all(), original_records
                )
                store.rewrite(existing_records + new_records)
        else:
            for rec in new_records:
                store.append(rec)

    if dry_run:
        n_would_update = len(updated_paths)
        unique_found = len(seen_discovered_paths)
        n_would_import = unique_found - skipped - n_would_update
        click.echo(
            f"\n{unique_found} found, {skipped} unchanged, "
            f"{n_would_import} would be imported"
            + (f", {n_would_update} would be updated" if n_would_update else "")
            + (f", {duplicates} duplicate aliases" if duplicates else "")
        )
    else:
        parts = [f"Imported {imported} session(s)"]
        if updated:
            parts.append(f"updated {updated}")
        parts.append(f"{skipped} unchanged.")
        if duplicates:
            parts.append(f"{duplicates} duplicate aliases.")
        if signal_failures:
            suffix = "" if signal_failures == 1 else "s"
            parts.append(f"{signal_failures} signal extraction failure{suffix}.")
        click.echo(", ".join(parts))


# Process-level outcomes that trajectory extraction cannot reconstruct.
# post_session() sets these from exit_code / policy checks, which outrank
# the extractor's binary productive/noop mapping.
_PROCESS_OUTCOMES = frozenset({"failed", "violated_policy"})


def _regrade_outcome(
    current: str,
    productive: bool,
    *,
    annotated: bool = False,
) -> str:
    """Map extractor productivity onto a stored outcome without erasing failures.

    ``extract_from_path`` only reports productive vs not. ``failed`` and
    ``violated_policy`` come from process exit / policy and must be preserved
    — a nonproductive trajectory must not collapse them to ``noop``.
    Operator-annotated outcomes are frozen the same way: the helper itself
    returns ``current``, so a caller cannot overwrite them by forgetting a
    separate guard.
    """
    if annotated or current in _PROCESS_OUTCOMES:
        return current
    return "productive" if productive else "noop"


@cli.command("regrade")
@click.option("--harness", default=None, help="Restrict to a specific harness (e.g. codex)")
@click.option(
    "--outcome",
    default="noop",
    type=click.Choice(["productive", "noop", "failed", "unknown", "violated_policy", "all"]),
    show_default=True,
    help="Only regrade records whose current outcome matches this value ('all' = no filter)",
)
@click.option(
    "--since",
    default=None,
    help="Only regrade records newer than this window (e.g. 10d, 2026-08-24)",
)
@click.option("--dry-run", is_flag=True, help="Show what would change without rewriting the store")
@click.pass_context
def regrade(
    ctx: click.Context,
    harness: str | None,
    outcome: str,
    since: str | None,
    dry_run: bool,
) -> None:
    """Re-extract trajectory signals for existing session records.

    Useful after a signal-extractor bug fix to backfill sessions that were
    incorrectly graded (e.g., productive runs classified as noop because the
    extractor missed a new tool-call shape).

    Unlike ``sync --signals``, this command forces re-extraction even when
    ``outcome`` is already set (not just ``unknown``), as long as the field
    has not been manually annotated.  Annotated fields are preserved.

    Process-level outcomes (``failed``, ``violated_policy``) are never
    overwritten — the extractor cannot reconstruct them from a trajectory.

    After running this command, the store is updated in place.  Bandit
    posteriors are caller-side; recompute them separately from the corrected
    records (e.g. ``gptme-sessions export --harness codex --since 10d``).

    Example — fix false-noops from the Codex wait-continuation bug (#1567):

        gptme-sessions regrade --harness codex --since 10d --dry-run
        gptme-sessions regrade --harness codex --since 10d
    """
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    since_days = _parse_since(since) if since else None
    effective_outcome = None if outcome == "all" else outcome

    candidates = store.query(
        harness=harness,
        outcome=effective_outcome,
        since_days=since_days,
        include_archives=False,
    )

    if not candidates:
        click.echo("No matching records found.")
        return

    # Snapshot before mutation so a locked three-way merge can keep concurrent
    # field updates. Extraction is slow, so it stays outside the store lock
    # (same pattern as sync).
    original_records = {rec.session_id: rec.to_dict() for rec in candidates}
    mutated: list[SessionRecord] = []

    regraded = 0
    no_trajectory = 0
    unchanged = 0
    errors = 0

    for rec in candidates:
        traj = Path(rec.trajectory_path) if rec.trajectory_path else None
        if traj is None or not traj.is_file():
            if rec.outcome in _PROCESS_OUTCOMES or "outcome" in rec.annotated_fields:
                unchanged += 1
                continue
            no_trajectory += 1
            if dry_run:
                click.echo(
                    f"  no-trajectory: {rec.session_id}  "
                    f"outcome={rec.outcome}  (would reset to unknown)"
                )
            else:
                rec.outcome = "unknown"
                mutated.append(rec)
            regraded += 1
            continue

        try:
            if rec.harness == "claude-code":
                validate_claude_trajectory(traj, rec.cc_session_uuid)
            result = extract_from_path(traj)
        except Exception as exc:
            click.echo(
                f"  error: extraction failed for {rec.session_id}: {exc}",
                err=True,
            )
            errors += 1
            continue

        # A record corrected to noop by post_session because its only
        # productive evidence belonged to a sibling session must not be
        # flipped back here: the raw re-extraction still sees that commit.
        result = strip_excluded_deliverables(rec.foreign_deliverables, result)
        new_outcome = _regrade_outcome(
            rec.outcome,
            bool(result.get("productive")),
            annotated="outcome" in rec.annotated_fields,
        )
        record_changed = False

        if rec.outcome != new_outcome:
            if dry_run:
                click.echo(
                    f"  would regrade: {rec.session_id}  "
                    f"{rec.outcome} → {new_outcome}  "
                    f"commits={len(result.get('git_commits', []))}  "
                    f"files={len(result.get('file_writes', []))}"
                )
            else:
                rec.outcome = new_outcome
                record_changed = True
            regraded += 1
        else:
            unchanged += 1

        if not dry_run:
            # Backfill deliverables/duration that the old extractor missed.
            # _apply_extract_result_to_record skips outcome when != "unknown",
            # so it is safe to call after we've already set the new outcome.
            if _apply_extract_result_to_record(rec, result):
                record_changed = True
            if record_changed:
                mutated.append(rec)

    if not dry_run and mutated:
        # Extraction happens outside the lock; three-way merge a final
        # locked re-read so no concurrent record mutation is lost.
        # rewrite() has upsert semantics: only mutated candidates are
        # supplied, so untouched records are not rewritten from a stale copy.
        with store.lock():
            _merge_concurrent_record_updates(mutated, store.load_all(), original_records)
            store.rewrite(mutated)

    parts = []
    verb = "Would regrade" if dry_run else "Regraded"
    parts.append(f"{verb} {regraded} record(s)")
    if no_trajectory:
        parts.append(f"{no_trajectory} missing trajectory (reset to unknown)")
    if unchanged:
        parts.append(f"{unchanged} already correct")
    if errors:
        parts.append(f"{errors} extraction error(s)")
    click.echo(", ".join(parts) + ".")


@cli.command("repair-grades")
@click.option("--dry-run", is_flag=True, help="Show what would change without rewriting the store")
@click.pass_context
def repair_grades(ctx: click.Context, dry_run: bool) -> None:
    """Backfill multivariate grade fields from legacy scalar fields."""
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.load_all()
    if not records:
        click.echo("No records in store.")
        return

    repaired = 0
    productivity_added = 0
    alignment_added = 0
    reasons_added = 0

    for rec in records:
        had_productivity = "productivity" in rec.grades
        had_alignment = "alignment" in rec.grades
        had_alignment_reason = "alignment" in rec.grade_reasons

        if rec.sync_grade_fields():
            repaired += 1
            if not had_productivity and "productivity" in rec.grades:
                productivity_added += 1
            if not had_alignment and "alignment" in rec.grades:
                alignment_added += 1
            if not had_alignment_reason and "alignment" in rec.grade_reasons:
                reasons_added += 1

    if repaired and not dry_run:
        store.rewrite(records)

    verb = "Would repair" if dry_run else "Repaired"
    click.echo(
        f"{verb} {repaired} record(s): "
        f"productivity={productivity_added}, "
        f"alignment={alignment_added}, "
        f"alignment_reasons={reasons_added}."
    )


# -- post-session ------------------------------------------------------------


def _load_commit_trailers(path: Path | None) -> dict[str, list[str]] | None:
    """Read a ``{sha: [trailer, ...]}`` JSON file for ``post-session --commit-trailers``."""
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise click.BadParameter(
            f"cannot read JSON from {path}: {e}", param_hint="--commit-trailers"
        )
    if not isinstance(raw, dict) or not all(isinstance(v, list) for v in raw.values()):
        raise click.BadParameter(
            "expected a JSON object mapping SHA to a list of trailer values",
            param_hint="--commit-trailers",
        )
    return {str(k): [str(x) for x in v] for k, v in raw.items()}


@cli.command("post-session")
@click.option(
    "--harness",
    required=True,
    type=click.Choice(POST_SESSION_HARNESS_CHOICES),
    help="Harness name (claude-code, gptme, codex, copilot, pi)",
)
@click.option("--model", default="unknown", help="Model name")
@click.option("--run-type", default="unknown", help="Run type (autonomous, etc.)")
@click.option("--trigger", default=None, help="Session trigger: timer, dispatch, manual, spawn")
@click.option(
    "--parent-session-id",
    default=None,
    help=(
        "session_id of the session that spawned this one "
        "(default: $AGENT_PARENT_SESSION_ID, $BOB_PARENT_SESSION_ID)"
    ),
)
@click.option(
    "--dispatch-kind",
    default=None,
    type=click.Choice(sorted(DISPATCH_KINDS)),
    help=("How this session was spawned (default: $AGENT_DISPATCH_KIND, $BOB_DISPATCH_KIND)"),
)
@click.option(
    "--dispatch-id",
    default=None,
    help="Run-id of the dispatcher (e.g. PM slot unit name; default: $PM_DISPATCH_ID)",
)
@click.option("--category", default=None, help="Work category (code, triage, ...)")
@click.option(
    "--recommended-category",
    default=None,
    help="Category recommended by the selector before the session ran",
)
@click.option(
    "--selector-mode",
    default=None,
    help="Selector strategy used (e.g. scored, llm-context)",
)
@click.option(
    "--exit-code",
    type=int,
    default=0,
    help="Exit code from the agent process (non-zero = failed, 124 = timeout/noop)",
)
@click.option("--duration", type=int, default=0, help="Duration in seconds")
@click.option(
    "--trajectory",
    type=click.Path(path_type=Path),  # type: ignore[type-var]
    default=None,
    help="Path to trajectory .jsonl for signal extraction",
)
@click.option("--start-commit", default=None, help="Git HEAD SHA before session (for NOOP detect)")
@click.option("--end-commit", default=None, help="Git HEAD SHA after session (for NOOP detect)")
@click.option(
    "--deliverables",
    "deliverables_raw",
    multiple=True,
    help="Explicit deliverables (commit SHAs, PR URLs). Omit to extract from trajectory.",
)
@click.option(
    "--commit-trailers",
    "commit_trailers_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    default=None,
    help=(
        "JSON file mapping commit SHA -> list of Git-Session-Id trailer values. "
        "Lets --deliverables SHAs that carry this session's id survive when the "
        "trajectory extractor missed the commit (e.g. output piped through tail)."
    ),
)
@click.option("--journal-path", default=None, help="Path to journal entry for this session")
@click.option("--session-id", default=None, help="Override auto-generated session ID")
@click.option(
    "--context-tier",
    default=None,
    type=click.Choice(sorted(VALID_CONTEXT_TIERS)),
    help="Context tier used in this session (standard, extended, large, massive)",
)
@click.option(
    "--ab-group",
    default=None,
    type=click.Choice(sorted(VALID_AB_GROUPS)),
    help="A/B experiment group (control or treatment)",
)
@click.option("--tier-version", default=None, help="Context tier config version for this session")
@click.option(
    "--reasoning-profile",
    default=None,
    type=click.Choice(sorted(VALID_REASONING_PROFILES)),
    help="Semantic reasoning profile requested for this session (routine, default, deep)",
)
@click.option(
    "--reasoning-effort",
    default=None,
    help=(
        "Backend-native reasoning effort the harness ran with (e.g. low, medium, high, "
        "xhigh, max, ultra). Free-form, stored lowercase; unknown values warn but are "
        "accepted. Omit to fill from the trajectory."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Output result as JSON")
@click.pass_context
def post_session_cmd(
    ctx: click.Context,
    harness: str,
    model: str,
    run_type: str,
    trigger: str | None,
    parent_session_id: str | None,
    dispatch_kind: str | None,
    dispatch_id: str | None,
    category: str | None,
    recommended_category: str | None,
    selector_mode: str | None,
    exit_code: int,
    duration: int,
    trajectory: Path | None,
    start_commit: str | None,
    end_commit: str | None,
    deliverables_raw: tuple[str, ...],
    commit_trailers_path: Path | None,
    journal_path: str | None,
    session_id: str | None,
    context_tier: str | None,
    ab_group: str | None,
    tier_version: str | None,
    reasoning_profile: str | None,
    reasoning_effort: str | None,
    as_json: bool,
) -> None:
    """Record a completed session: extract signals, determine outcome, append record."""
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    deliverables = list(deliverables_raw) if deliverables_raw else None
    commit_trailers = _load_commit_trailers(commit_trailers_path)
    if reasoning_effort is not None:
        reasoning_effort = reasoning_effort.strip().lower() or None
        _effort_warning = check_reasoning_effort(harness, reasoning_effort)
        if _effort_warning:
            click.echo(f"warning: {_effort_warning}", err=True)
    ps = post_session(
        store=store,
        harness=harness,
        model=model,
        run_type=run_type,
        trigger=trigger,
        parent_session_id=parent_session_id,
        dispatch_kind=dispatch_kind,
        dispatch_id=dispatch_id,
        category=category,
        recommended_category=recommended_category,
        selector_mode=selector_mode,
        exit_code=exit_code,
        duration_seconds=duration,
        trajectory_path=trajectory,
        start_commit=start_commit,
        end_commit=end_commit,
        deliverables=deliverables,
        commit_trailers=commit_trailers,
        journal_path=journal_path,
        session_id=session_id,
        context_tier=context_tier,
        ab_group=ab_group,
        tier_version=tier_version,
        reasoning_profile=reasoning_profile,
        reasoning_effort=reasoning_effort,
    )
    if as_json:
        click.echo(
            json.dumps(
                {
                    "session_id": ps.record.session_id,
                    "outcome": ps.record.outcome,
                    "grade": ps.grade,
                    "provider": ps.provider,
                    "model": ps.record.model,
                    "stop_reason": ps.stop_reason,
                    "cost_usd": ps.cost_usd,
                    "token_count": ps.token_count,
                    "reasoning_effort": ps.reasoning_effort,
                    "reasoning_profile": ps.reasoning_profile,
                    "reasoning_tokens": ps.reasoning_tokens,
                }
            )
        )
    else:
        grade_str = f"{ps.grade:.4f}" if ps.grade is not None else "n/a"
        tok_str = f"{ps.token_count:,}" if ps.token_count is not None else "n/a"
        click.echo(
            f"Recorded session {ps.record.session_id}: "
            f"outcome={ps.record.outcome} grade={grade_str} tokens={tok_str}"
        )


# -- judge -------------------------------------------------------------------


@cli.command()
@click.option(
    "--journal-dir",
    type=click.Path(path_type=Path, exists=True),  # type: ignore[type-var]
    default=None,
    help="Path to journal directory (default: ./journal)",
)
@click.option("--last", type=int, default=20, help="Score last N sessions (default: 20)")
@click.option("--goals", default=None, help="Agent goals for LLM judge (default: generic)")
@click.option(
    "--model",
    "judge_model",
    default=None,
    help="Judge model ID. Anthropic IDs (claude-*, anthropic/*) use the anthropic SDK; "
    "other provider-prefixed IDs (openrouter/..., openai-subscription/..., lmstudio/...) "
    "route via gptme.llm.reply. Default: GPTME_SESSIONS_JUDGE_MODEL environment override "
    "or claude-haiku-4-5-20251001.",
)
@click.option(
    "--update-store",
    is_flag=True,
    help="Write scores back to session-records.jsonl (matching by session_id)",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option("--dry-run", is_flag=True, help="Show sessions without scoring")
@click.pass_context
def judge(
    ctx: click.Context,
    journal_dir: Path | None,
    last: int,
    goals: str | None,
    judge_model: str | None,
    update_store: bool,
    as_json: bool,
    dry_run: bool,
) -> None:
    """Score sessions with LLM-as-judge goal-alignment evaluation.

    Reads autonomous session journal entries and evaluates each for strategic
    value. Scores range 0.0-1.0 with a 1-sentence reason.

    With --update-store, writes scores back to session-records.jsonl by matching
    session IDs from journal filenames to stored records.
    """
    from .judge import DEFAULT_GOALS, DEFAULT_JUDGE_MODEL, judge_session

    if dry_run and update_store:
        raise click.UsageError("--dry-run and --update-store are mutually exclusive")

    effective_model = judge_model or DEFAULT_JUDGE_MODEL

    if journal_dir is None:
        journal_dir = Path.cwd() / "journal"
    if not journal_dir.is_dir():
        raise click.BadParameter(f"{journal_dir} is not a directory", param_hint="'--journal-dir'")

    # Discover autonomous session entries
    entries: list[Path] = []
    for day_dir in sorted(journal_dir.iterdir()):
        if day_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_dir.name):
            entries.extend(sorted(day_dir.glob("autonomous-session-*.md")))
    if last <= 0:
        raise click.UsageError("--last must be a positive integer (got 0 or negative)")
    entries = entries[-last:]

    if not entries:
        click.echo("No autonomous session journal entries found.", err=True)
        return

    click.echo(f"Found {len(entries)} session(s) to {'preview' if dry_run else 'score'}", err=True)

    # Parse session ID from filename
    def extract_sid(p: Path) -> str:
        m = re.match(r"autonomous-session-(\w+)", p.stem)
        return m.group(1) if m else p.stem

    # Parse YAML-like metadata from journal code blocks
    def parse_meta(text: str) -> dict[str, str]:
        m = re.search(r"```ya?ml\s*\n(.*?)```", text, re.DOTALL)
        if not m:
            return {}
        meta = {}
        for line in m.group(1).strip().splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                meta[k.strip()] = v.strip()
        return meta

    effective_goals = goals or DEFAULT_GOALS
    results: list[dict] = []

    # Preload store to get per-session subagent_summary (needed for delegation annotation).
    # Loaded once here so --update-store can reuse the same instance below.
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    preloaded_records = store.load_all()
    record_summary_map: dict[str, Any] = {
        rec.session_id: rec.subagent_summary for rec in preloaded_records if rec.subagent_summary
    }

    for entry in entries:
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("Skipping %s: %s", entry, e)
            continue

        try:
            meta = parse_meta(text)
            sid = extract_sid(entry)
            cat = meta.get("category", "unknown")
            outcome = meta.get("outcome", "unknown")
            entry_date = entry.parent.name

            result_row: dict = {
                "session_id": sid,
                "date": entry_date,
                "category": cat,
                "outcome": outcome,
                "journal_path": str(entry),
            }

            if dry_run:
                results.append(result_row)
                if not as_json:
                    click.echo(f"  {sid:<12} {entry_date}  {cat:<14} {outcome}")
                continue

            verdict = judge_session(
                text,
                category=cat,
                goals=effective_goals,
                model=effective_model,
                subagent_summary=record_summary_map.get(sid),
            )
            score = verdict["score"] if verdict else None
            reason = verdict["reason"] if verdict else None

            result_row.update(_judge_fields(score, reason, verdict["model"] if verdict else None))
            results.append(result_row)

            if not as_json and score is not None:
                click.echo(f"  {sid:<12} {entry_date}  {cat:<14} {score:.2f}  {reason}")
        except Exception as e:
            logger.warning("Error processing %s: %s", entry, e)
            continue

    if dry_run:
        if as_json:
            click.echo(json.dumps(results, indent=2))
        else:
            click.echo(f"\n{len(results)} session(s) (dry run)")
        return

    # Write scores back to store if requested
    if update_store:
        records = preloaded_records
        score_map = {r["session_id"]: r for r in results if r.get("llm_judge_score") is not None}
        updated = 0
        for rec in records:
            if rec.session_id in score_map:
                s = score_map[rec.session_id]
                rec.set_alignment_grade(
                    s["llm_judge_score"],
                    reason=s.get("llm_judge_reason"),
                    model=s.get("llm_judge_model"),
                )
                updated += 1
        if updated:
            store.rewrite(records)
            click.echo(f"\nUpdated {updated} record(s) in {store.path}", err=True)
        elif not score_map:
            click.echo(
                "\nNo sessions were scored — check ANTHROPIC_API_KEY and the anthropic package.",
                err=True,
            )
        else:
            click.echo("\nNo matching records found in store to update.", err=True)

    if as_json:
        click.echo(json.dumps(results, indent=2))
    else:
        # Summary stats
        scored = [r for r in results if r.get("llm_judge_score") is not None]
        if scored:
            scores = [r["llm_judge_score"] for r in scored]
            click.echo(
                f"\nScored: {len(scored)}/{len(results)}  "
                f"mean={sum(scores) / len(scores):.2f}  "
                f"min={min(scores):.2f}  max={max(scores):.2f}"
            )
        else:
            click.echo(
                "\nNo sessions scored. Check that ANTHROPIC_API_KEY is set"
                " and the anthropic package is installed.",
                err=True,
            )


@cli.command()
@click.option(
    "--journal-dir",
    type=click.Path(path_type=Path, exists=True),  # type: ignore[type-var]
    default=None,
    help="Path to journal directory (default: ./journal)",
)
@click.option("--last", type=int, default=20, help="Classify last N sessions (default: 20)")
@click.option(
    "--llm/--no-llm", default=True, help="Use LLM classifier (default: yes, keyword fallback)"
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option(
    "--update-store",
    is_flag=True,
    help="Write categories back to session-records.jsonl (matching by session_id)",
)
@click.option(
    "--judge",
    "also_judge",
    is_flag=True,
    help="Also score goal-alignment in same LLM call (requires --llm)",
)
@click.option("--goals", default=None, help="Agent goals for judge scoring (with --judge)")
@click.pass_context
def classify(
    ctx: click.Context,
    journal_dir: Path | None,
    last: int,
    llm: bool,
    as_json: bool,
    update_store: bool,
    also_judge: bool,
    goals: str | None,
) -> None:
    """Classify sessions by work category (code, infrastructure, triage, etc.).

    Reads autonomous session journal entries and classifies each into a
    work category. Uses LLM classification by default with keyword fallback.

    With --judge, also scores goal-alignment in the same LLM call (cheaper
    than separate classify + judge calls).
    """
    from .classification import (
        classify_by_keywords,
        classify_by_llm,
        judge_and_classify,
    )

    if also_judge and not llm:
        raise click.UsageError("--judge requires --llm (cannot judge without LLM)")

    if journal_dir is None:
        journal_dir = Path.cwd() / "journal"
    if not journal_dir.is_dir():
        raise click.BadParameter(f"{journal_dir} is not a directory", param_hint="'--journal-dir'")

    # Discover autonomous session entries
    entries: list[Path] = []
    for day_dir in sorted(journal_dir.iterdir()):
        if day_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_dir.name):
            entries.extend(sorted(day_dir.glob("autonomous-session-*.md")))
    if last <= 0:
        raise click.UsageError("--last must be a positive integer")
    entries = entries[-last:]

    if not entries:
        click.echo("No autonomous session journal entries found.", err=True)
        return

    click.echo(f"Classifying {len(entries)} session(s)...", err=True)

    def extract_sid(p: Path) -> str:
        m = re.match(r"autonomous-session-(\w+)", p.stem)
        return m.group(1) if m else p.stem

    results: list[dict] = []
    for entry in entries:
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("Skipping %s: %s", entry, e)
            continue

        sid = extract_sid(entry)
        entry_date = entry.parent.name

        try:
            if also_judge:
                classification, judge_result = judge_and_classify(text, goals=goals)
                if classification is None:
                    logger.warning(
                        "judge_and_classify failed for %s; falling back to keyword classification",
                        sid,
                    )
                    classification = classify_by_keywords(text)
            elif llm:
                classification = classify_by_llm(text)
                if classification is None:
                    classification = classify_by_keywords(text)
                judge_result = None
            else:
                classification = classify_by_keywords(text)
                judge_result = None

            row: dict = {
                "session_id": sid,
                "date": entry_date,
                **classification.to_dict(),
                "journal_path": str(entry),
            }
            if judge_result:
                row.update(
                    _judge_fields(
                        judge_result["score"],
                        judge_result["reason"],
                        judge_result["model"],
                    )
                )

            results.append(row)

            if not as_json:
                score_str = f"  {judge_result['score']:.2f}" if judge_result else ""
                click.echo(
                    f"  {sid:<12} {entry_date}  {classification.category:<16} "
                    f"conf={classification.confidence:.2f}  "
                    f"[{classification.classifier}]{score_str}"
                )
        except Exception as e:
            logger.warning("Error processing %s: %s", entry, e)
            continue

    # Write categories back to store if requested
    if update_store:
        store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
        records = store.load_all()
        cat_map = {r["session_id"]: r for r in results}
        updated = 0
        for rec in records:
            if rec.session_id in cat_map:
                r = cat_map[rec.session_id]
                rec.category = r["category"]
                if r.get("llm_judge_score") is not None:
                    rec.set_alignment_grade(
                        r["llm_judge_score"],
                        reason=r.get("llm_judge_reason"),
                        model=r.get("llm_judge_model"),
                    )
                updated += 1
        if updated:
            store.rewrite(records)
            click.echo(f"\nUpdated {updated} record(s) in {store.path}", err=True)
        else:
            click.echo("\nNo matching records found in store to update.", err=True)

    if as_json:
        click.echo(json.dumps(results, indent=2))
    else:
        # Summary stats
        from collections import Counter

        cats = Counter(r["category"] for r in results)
        productive = sum(1 for r in results if r.get("productive"))
        click.echo(f"\nClassified: {len(results)} sessions  ({productive} productive)")
        for cat, count in cats.most_common():
            click.echo(f"  {cat:<16} {count}")


def _discover_journal_entries(
    journal_dir: Path,
    last: int,
) -> list[Path]:
    """Discover autonomous session journal entries, sorted chronologically."""
    entries: list[Path] = []
    for day_dir in sorted(journal_dir.iterdir()):
        if day_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_dir.name):
            entries.extend(sorted(day_dir.glob("*autonomous-session-*.md")))
    return entries[-last:] if last > 0 else entries


@cli.command("classify-stats")
@click.option(
    "--journal-dir",
    type=click.Path(path_type=Path, exists=True),  # type: ignore[type-var]
    default=None,
    help="Path to journal directory (default: ./journal)",
)
@click.option("--last", type=int, default=20, help="Number of sessions to analyze (default: 20)")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option(
    "--diversity-window", type=int, default=5, help="Window for diversity check (default: 5)"
)
def classify_stats(
    journal_dir: Path | None,
    last: int,
    as_json: bool,
    diversity_window: int,
) -> None:
    """Show classification stats and session diversity alerts.

    Classifies recent sessions using the fast keyword classifier and shows
    category breakdown, productivity rate, trends, and diversity warnings.
    """
    from collections import Counter

    from .classification import classify_by_keywords

    if journal_dir is None:
        journal_dir = Path.cwd() / "journal"
    if not journal_dir.is_dir():
        raise click.BadParameter(f"{journal_dir} is not a directory", param_hint="'--journal-dir'")

    entries = _discover_journal_entries(journal_dir, last)
    if not entries:
        click.echo("No autonomous session journal entries found.", err=True)
        return

    # Classify all entries (keyword-only for speed)
    results: list[dict] = []
    for entry in entries:
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        result = classify_by_keywords(text)
        row = {
            "date": entry.parent.name,
            **result.to_dict(),
        }
        results.append(row)

    if not results:
        click.echo("No sessions could be classified.", err=True)
        return

    if as_json:
        click.echo(json.dumps(results, indent=2))
        return

    total = len(results)
    productive = sum(1 for r in results if r.get("productive"))
    cats = Counter(r["category"] for r in results)

    # Multi-label counts (primary + secondary)
    cats_multi: Counter[str] = Counter()
    for r in results:
        cats_multi[r["category"]] += 1
        sec = r.get("secondary_category")
        if sec:
            cats_multi[sec] += 1

    click.echo(f"Session Classification Stats (last {total} sessions)")
    click.echo("=" * 50)
    click.echo(f"Productive: {productive}/{total} ({productive * 100 // total}%)")
    click.echo(f"NOOP:       {total - productive}/{total} ({(total - productive) * 100 // total}%)")
    click.echo()
    click.echo("Category Breakdown (primary):")
    for cat, count in cats.most_common():
        pct = count * 100 // total
        bar = "#" * (pct // 2)
        click.echo(f"  {cat:15s} {count:3d} ({pct:2d}%) {bar}")

    # Multi-label view
    has_secondary = any(r.get("secondary_category") for r in results)
    if has_secondary:
        click.echo()
        click.echo("Category Presence (primary + secondary):")
        for cat, count in cats_multi.most_common():
            pct = count * 100 // total
            bar = "#" * (pct // 2)
            primary_count = cats.get(cat, 0)
            secondary_count = count - primary_count
            detail = f"{primary_count}p"
            if secondary_count > 0:
                detail += f"+{secondary_count}s"
            click.echo(f"  {cat:15s} {count:3d} ({pct:2d}%) {bar}  [{detail}]")

    # Missing categories
    productive_cats = {
        "code",
        "infrastructure",
        "triage",
        "strategic",
        "content",
        "cross-repo",
        "research",
    }
    present_cats = set(cats_multi.keys())
    missing = productive_cats - present_cats
    if missing:
        click.echo(f"\n  Missing categories: {', '.join(sorted(missing))}")

    # Trend (last 5 vs previous 5)
    if total >= 10:
        recent = results[-5:]
        earlier = results[-10:-5]
        recent_prod = sum(1 for c in recent if c.get("productive"))
        earlier_prod = sum(1 for c in earlier if c.get("productive"))
        if recent_prod > earlier_prod:
            trend = "improving"
        elif recent_prod < earlier_prod:
            trend = "declining"
        else:
            trend = "stable"
        click.echo(f"\nTrend: {trend} (recent 5: {recent_prod}/5, previous 5: {earlier_prod}/5)")

    # Diversity check
    if len(results) >= diversity_window:
        click.echo()
        click.echo(f"Session Diversity (last {diversity_window}):")
        recent_cats = [r["category"] for r in results[-diversity_window:]]
        alerts: list[str] = []

        if len(recent_cats) >= 3 and len(set(recent_cats[-3:])) == 1:
            alerts.append(f"3+ consecutive '{recent_cats[-1]}' sessions — consider diversifying")

        non_code = sum(1 for c in recent_cats if c in ("triage", "pm-react"))
        if non_code >= 3:
            alerts.append(
                f"{non_code}/{diversity_window} sessions were triage/pm-react — pivot to code or ideas"
            )

        code_sessions = sum(1 for c in recent_cats if c == "code")
        if code_sessions == 0 and diversity_window >= 5:
            alerts.append("No code sessions in last 5 — consider picking up a coding task")

        if alerts:
            for alert in alerts:
                click.echo(f"  ⚠️  {alert}")
        else:
            unique = len(set(recent_cats))
            cats_str = ", ".join(f"{c}({recent_cats.count(c)})" for c in dict.fromkeys(recent_cats))
            click.echo(f"  ✅ Good diversity: {unique}/{diversity_window} categories — {cats_str}")


@cli.command()
@click.option("--days", default=7, show_default=True, help="Include sessions from last N days")
@click.option("--daily", is_flag=True, help="Show day-by-day cost breakdown")
@click.option("--by-model", "by_model", is_flag=True, help="Show per-model cost breakdown")
@click.option("--last-7d", "last_7d", is_flag=True, help="Shorthand for --days 7")
@click.option("--json", "as_json", is_flag=True, help="Output JSON instead of formatted text")
@click.pass_context
def cost(
    ctx: click.Context,
    days: int,
    daily: bool,
    by_model: bool,
    last_7d: bool,
    as_json: bool,
) -> None:
    """Show reported and estimated session costs.

    Harness-reported costs work without optional dependencies. Install
    ``gptme-sessions[cost]`` to estimate records that only contain token usage.
    """
    from .cost import analyze_costs, format_cost_summary

    if last_7d:
        days = 7

    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    summary = analyze_costs(store.iter_all(include_archives=True), days=days)

    if as_json:
        click.echo(
            json.dumps(
                {
                    "session_count": summary.session_count,
                    "priced_count": summary.priced_count,
                    "total_cost": summary.total_cost,
                    "avg_cost": summary.avg_cost,
                    "by_model": {
                        m: {
                            "count": s.count,
                            "total_cost": s.total_cost,
                            "avg_cost": s.avg_cost,
                        }
                        for m, s in summary.by_model.items()
                    },
                    "by_day": {
                        d: {
                            "count": s.count,
                            "total_cost": s.total_cost,
                        }
                        for d, s in summary.by_day.items()
                    },
                },
                indent=2,
            )
        )
    else:
        click.echo(format_cost_summary(summary, daily=daily, by_model=by_model))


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
    scan: bool,
) -> None:
    """Search session transcripts for a query string.

    With an index (see 'gptme-sessions index') this is ranked full-text search
    over all indexed sessions: every word must occur in the same turn, and
    "quoted phrases" match in order. Each excerpt carries a citation
    (<session_id>:<seq>) that 'gptme-sessions read' accepts.

    Without one, or with --scan or --case-sensitive, it is a substring scan of
    the last 30 days, ranked by recency then hit count.

    Use --file to narrow results to sessions that touched a specific file:

        gptme-sessions search "module not found" --days 30
        gptme-sessions search "refactor" --file src/mymodule.py
    """
    from .search import search_sessions, strip_controls
    from .session_index import IndexMissing, search_index

    results = None
    if not (scan or case_sensitive):
        try:
            found = search_index(
                query,
                harness=harness,
                days=days,
                max_results=max_results,
                role=role,
                file_path=file_path,
            )
        except IndexMissing as exc:
            if role:
                raise click.ClickException(str(exc))
            click.echo(f"{exc} (scanning instead)", err=True)
        else:
            results = found.results
            click.echo(
                f"Searched the index for {query!r} (updated {found.updated_at or 'never'})",
                err=True,
            )
            if found.partial:
                click.echo("No turn has every term; showing partial matches.", err=True)
    elif role:
        raise click.UsageError("--role needs the index; drop --scan/--case-sensitive")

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
        click.echo(strip_controls(header))
        if r.summary:
            # Strip terminal control characters to prevent ANSI injection from
            # untrusted session file content (e.g. crafted escape sequences).
            # Summary is shown regardless of --no-snippets; it is a concise
            # session description, not a text excerpt around the search match.
            click.echo(f"    {strip_controls(r.summary)}")
        if not no_snippets:
            for s in r.snippets:
                role_label = s.role.upper()[:4]
                cite = f"{s.citation}  " if s.citation else ""
                click.echo(strip_controls(f"    {cite}[{role_label}] {s.text}"))
        click.echo()


@cli.command()
@click.argument("path_or_ref")
@click.option("--line", type=int, default=None, help="Blame a single line (file path only)")
@click.option(
    "--limit", type=int, default=10, show_default=True, help="Max commits (whole-file mode)"
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option(
    "--records",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to session-records.jsonl (default: auto-detected from git root)",
)
def blame(
    path_or_ref: str,
    line: int | None,
    limit: int,
    as_json: bool,
    records: Path | None,
) -> None:
    """Attribute a file path or GitHub ref (owner/repo#N) to its authoring session(s).

    PATH_OR_REF is either a repo-relative (or absolute) file path, or a GitHub
    PR/issue ref in the form ``owner/repo#123``.

    Examples:

    \b
        gptme-sessions blame scripts/watchdog.py
        gptme-sessions blame scripts/watchdog.py --line 42
        gptme-sessions blame gptme/gptme-contrib#1252
    """
    from .blame import BlameResult, blame as _blame, render_json, render_text

    try:
        result: BlameResult = _blame(path_or_ref, line=line, limit=limit, records=records)
    except (ValueError, RuntimeError) as exc:
        raise click.UsageError(str(exc)) from exc
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(render_json(result) if as_json else render_text(result))


def _parse_iso_date(_ctx: click.Context, _param: click.Parameter, value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise click.BadParameter("expected YYYY-MM-DD") from exc


@cli.command("cost-attribution")
@click.option(
    "--records",
    "records_path",
    type=click.Path(path_type=Path),  # type: ignore[type-var]
    default=attribution.DEFAULT_RECORDS,
    show_default=True,
    help="session-records JSONL path.",
)
@click.option(
    "--tenant-map",
    "tenant_map_path",
    type=click.Path(path_type=Path),  # type: ignore[type-var]
    default=attribution.DEFAULT_TENANT_MAP,
    show_default=True,
    help="tenant/project attribution rules YAML path.",
)
@click.option("--since", callback=_parse_iso_date, help="Inclusive YYYY-MM-DD date window start.")
@click.option("--until", callback=_parse_iso_date, help="Inclusive YYYY-MM-DD date window end.")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["markdown", "jsonl"]),
    default="markdown",
    show_default=True,
    help="Stdout format.",
)
@click.option(
    "--output-jsonl",
    type=click.Path(path_type=Path),  # type: ignore[type-var]
    help="Write derived attribution records as JSONL.",
)
@click.option(
    "--output-markdown",
    type=click.Path(path_type=Path),  # type: ignore[type-var]
    help="Write Markdown summary report.",
)
def cost_attribution(
    records_path: Path,
    tenant_map_path: Path,
    since: date | None,
    until: date | None,
    output_format: str,
    output_jsonl: Path | None,
    output_markdown: Path | None,
) -> None:
    """Derive tenant/billing-aware cost attribution records.

    This is the importable package CLI for the same coverage-aware attribution
    primitive Bob uses in local cost-governance reports. Unknown tenant,
    pricing, and billable-policy coverage remains explicit in the output.
    """
    if since and until and since > until:
        raise click.UsageError("--since must be on or before --until")
    try:
        report = attribution.build_report(
            records_path=records_path,
            tenant_map_path=tenant_map_path,
            since=since,
            until=until,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    if report.malformed_rows:
        click.echo(
            f"warning: skipped {report.malformed_rows} malformed JSONL row(s)",
            err=True,
        )
    if output_jsonl:
        attribution.write_jsonl(output_jsonl, report.records)
    if output_markdown:
        attribution.write_markdown(output_markdown, report)

    if output_format == "jsonl":
        click.echo(attribution.render_jsonl(report.records), nl=False)
    else:
        click.echo(attribution.render_markdown(report), nl=False)


@cli.command("stamp-attempt-kind")
@click.argument("session_id")
@click.argument("attempt_kind", type=click.Choice(sorted(ATTEMPT_KINDS)))
@click.pass_context
def stamp_attempt_kind(ctx: click.Context, session_id: str, attempt_kind: str) -> None:
    """Record the eval attempt classification on an existing session record.

    Called by the session runner after its infra-failure guards have run —
    those guards need the final exit code, tokens and failure_reason, so the
    verdict is only known after post_session() appended the record.

    \b
        gptme-sessions stamp-attempt-kind a1b2 infra_retry
    """
    if not session_id:
        raise click.UsageError("SESSION_ID must not be empty.")
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    records = store.load_all()
    # Deduplicate by unique session_id before checking for ambiguity — the
    # store may hold duplicate rows for the same session_id (e.g. if
    # post_session() ran twice), and stamp_attempt_kind is designed to stamp
    # all of them; resolve_session_record_prefix would falsely raise on those.
    matches = [r for r in records if r.session_id.startswith(session_id)]
    unique_ids = list(dict.fromkeys(r.session_id for r in matches))
    if not unique_ids:
        raise click.ClickException(
            f"No session found matching {session_id!r}. "
            "Run 'gptme-sessions query' to list available session IDs."
        )
    if len(unique_ids) > 1:
        raise click.ClickException(
            f"Ambiguous prefix {session_id!r} matches {len(unique_ids)} sessions: "
            + ", ".join(unique_ids)
            + ". Run 'gptme-sessions query' to list available session IDs."
        )
    full_id = unique_ids[0]
    if store.stamp_attempt_kind(full_id, attempt_kind):
        click.echo(f"stamped attempt_kind={attempt_kind} on session {full_id}")
    else:
        raise click.ClickException(f"no session record found for session_id={full_id!r}")


@cli.command("rotate")
@click.option(
    "--keep-days",
    type=int,
    default=30,
    show_default=True,
    help="Keep records newer than this many days in the active file.",
)
@click.option("--dry-run", is_flag=True, help="Report what would move; change nothing.")
@click.option("--json", "as_json", is_flag=True, help="Emit the counts as JSON.")
@click.pass_context
def rotate(ctx: click.Context, keep_days: int, dry_run: bool, as_json: bool) -> None:
    """Move records older than --keep-days into monthly archive files.

    Every per-session field update rewrites the whole active store, so an
    unbounded ledger turns a ~2 KB update into a multi-megabyte read+write.
    Rotation caps that cost. Records are *moved*, never deleted: archives are
    appended and fsynced before the active file is replaced, and re-running is
    idempotent.

    History consumers should read active + archives together (``load_all(
    include_archives=True)``) — check yours before scheduling this.

    \b
        gptme-sessions rotate --keep-days 30 --dry-run
    """
    store = SessionStore(sessions_dir=ctx.obj["sessions_dir"])
    by_month: dict[str, int] = {}
    result: dict[str, object]
    if dry_run:
        cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
        kept = 0
        if store.path.exists():
            with open(store.path, encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    month = SessionStore._archive_month(raw, cutoff)
                    if month is None:
                        kept += 1
                    else:
                        by_month[month] = by_month.get(month, 0) + 1
        result = {
            "dry_run": True,
            "archived": sum(by_month.values()),
            "kept": kept,
            "by_month": by_month,
        }
    else:
        result = {"dry_run": False, **store.rotate(keep_days=keep_days)}

    if as_json:
        click.echo(json.dumps(result, indent=2, sort_keys=True))
    else:
        prefix = "would archive" if dry_run else "archived"
        click.echo(f"{prefix} {result['archived']} record(s); kept {result['kept']} active")
        if result.get("skipped_duplicate"):
            click.echo(f"skipped {result['skipped_duplicate']} already-archived record(s)")
        for month, count in sorted(by_month.items()):
            click.echo(f"  {month}: {count}")


for _command in index_commands:
    cli.add_command(_command)


from .prompt_cli import prompts_cmd  # noqa: E402
from .reasoning_cli import reasoning_cmd  # noqa: E402
from .wake_summary import wake_signals_cmd  # noqa: E402

cli.add_command(prompts_cmd)
cli.add_command(reasoning_cmd)
cli.add_command(wake_signals_cmd)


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
        return e.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
