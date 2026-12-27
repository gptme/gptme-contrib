"""One row per session from ``session-records.jsonl``.

Every project-monitoring dispatch writes two ledger rows: a ``controller`` row
that lists its worker in ``child_session_ids`` and the ``worker`` row for that
child, usually with an identical ``token_count``. Counting sessions or summing
tokens over both roughly doubles the monitoring lane (2026-11-12 audit: ~2x in
October). :func:`execution_rows` combines worker usage and controller attribution.
Use :func:`load_session_rows` for a single side of each pair. Combine with
:class:`gptme_sessions.session_identity.SessionIndex` to resolve ids that
other ledgers store as UUIDs, 8-hex ids or 4-hex labels.

Raw rows (dicts) rather than :class:`~gptme_sessions.record.SessionRecord`
objects, so unknown fields survive. Stdlib only. Not for read-modify-write
cycles: those need every row.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from .session_identity import _parse_ts, id_format

if TYPE_CHECKING:
    from .record import SessionRecord


def dedupe_monitoring_pairs(rows: Iterable[dict], *, keep: str = "controller") -> list[dict]:
    """Return one row per session by collapsing project-monitoring pairs.

    ``keep="controller"`` (default) drops each worker whose controller is in
    *rows*; the controller row carries the dispatch identity (PR/task in
    ``dispatch_cause``) and ``outcome_class``. ``keep="worker"`` drops each
    controller instead; the worker row carries ``cost_usd``, ``served_model``
    and trajectory detail, so cost readers want it.

    The child row is matched by ``session_id`` in the controller's
    ``child_session_ids``, not by ``execution_role == "worker"``: some children
    are recorded as ``run_type: interactive`` with no role (0.2% of rows).

    Only a pair with both sides present is collapsed: a controller without
    children, or a worker whose controller rotated out of the window, stays so
    nothing is lost. Four-character child labels are not unique across history,
    so those pairs are conservatively retained rather than guessing which row
    belongs to the controller. In worker mode, a multi-child controller stays
    until all its children are present; this can retain overlapping coverage in
    a partial window, but does not discard the missing children's coverage.
    Order is preserved; non-monitoring rows pass through.
    """
    if keep not in ("controller", "worker"):
        raise ValueError(f"keep must be 'controller' or 'worker', got {keep!r}")
    rows = list(rows)
    present = {r.get("session_id") for r in rows if id_format(r.get("session_id")) != "label4"}
    if keep == "controller":
        children = {
            c
            for r in rows
            if r.get("execution_role") == "controller"
            for c in (r.get("child_session_ids") or [])
            if id_format(c) != "label4"
        }
        return [
            r
            for r in rows
            if not (r.get("execution_role") != "controller" and r.get("session_id") in children)
        ]
    return [
        r
        for r in rows
        if not (
            r.get("execution_role") == "controller"
            and r.get("child_session_ids")
            and all(c in present for c in r["child_session_ids"])
        )
    ]


def read_jsonl_rows(path: str | Path) -> list[dict]:
    """Read dict rows from a JSONL file, skipping blank and malformed lines."""
    rows: list[dict] = []
    # The store keeps undecodable bytes (e.g. a torn multibyte tail) verbatim;
    # they arrive as lone surrogates, so treat such a row as malformed.
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                line.encode("utf-8")
                row = json.loads(line)
            except (UnicodeEncodeError, json.JSONDecodeError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _collapse_duplicate_rows(rows: list[dict], *, include_duplicates: bool) -> list[dict]:
    """Drop ``duplicate_of`` rows and keep only each UUID/8-hex id's last snapshot.

    Shared by :func:`load_session_rows` and :func:`load_session_rows_all` so the
    dedupe rule is identical whether rows come from one ledger or several.
    """
    if include_duplicates:
        return rows
    rows = [row for row in rows if not row.get("duplicate_of")]
    last = {
        str(row["session_id"]).strip().lower(): i
        for i, row in enumerate(rows)
        if id_format(row.get("session_id")) in ("uuid", "hex8")
    }
    return [
        row
        for i, row in enumerate(rows)
        if id_format(row.get("session_id")) not in ("uuid", "hex8")
        or last[str(row["session_id"]).strip().lower()] == i
    ]


def execution_rows(rows: Iterable[dict], *, since: datetime | None = None) -> list[dict]:
    """Join dispatch identity to worker usage for read-only reports.

    Supply full history in ledger order (archives first). With a cutoff, only
    rows timestamped at or after it count, but an older controller can still
    identify a current worker. Naive times are interpreted as UTC. Resumes
    retain the last cumulative snapshot. Only an unambiguous single-child
    controller can transfer its attribution to a worker. Partial or conflicting
    dispatches stay visible, and retries with distinct IDs remain independent.
    """
    since = _parse_ts(since)
    current: list[dict] = []
    prior_controllers: list[dict] = []
    for row in rows:
        if since is None:
            current.append(row)
            continue
        timestamp = _parse_ts(row.get("timestamp"))
        if timestamp is None:
            continue
        if timestamp >= since:
            current.append(row)
        elif row.get("execution_role") == "controller":
            prior_controllers.append(row)

    # Current snapshots take precedence over older versions of a controller.
    sources = _collapse_duplicate_rows(prior_controllers + current, include_duplicates=False)

    def stable(value: object) -> str | None:
        if isinstance(value, str) and id_format(value) in ("uuid", "hex8"):
            return value.strip().lower()
        return None

    # Count claims even from incomplete dispatches to avoid stealing a child.
    claims: dict[str, list[dict]] = defaultdict(list)
    current = []
    for row in sources:
        children = row.get("child_session_ids")
        if row.get("execution_role") == "controller" and isinstance(children, list):
            for child in children:
                if child_id := stable(child):
                    claims[child_id].append(row)
        if since is None or (ts := _parse_ts(row.get("timestamp"))) is not None and ts >= since:
            current.append(row)

    paired: set[str] = set()
    for i, worker in enumerate(current):
        worker_id = stable(worker.get("session_id"))
        if not worker_id or worker.get("execution_role") not in (None, "worker"):
            continue
        owners = claims.get(worker_id, [])
        if len(owners) != 1 or len(owners[0]["child_session_ids"]) != 1:
            continue
        controller = owners[0]
        controller_id = stable(controller.get("session_id"))
        parents = (worker.get("parent_session_id"), worker.get("controller_session_id"))
        if not controller_id or any(p and stable(p) != controller_id for p in parents):
            continue
        merged = {**worker, "controller_session_id": controller["session_id"]}
        for field in ("dispatch_cause", "outcome_class"):
            if controller.get(field):
                merged[field] = controller[field]
        current[i] = merged
        paired.add(controller_id)
    return [row for row in current if stable(row.get("session_id")) not in paired]


def report_rows(records: Iterable[SessionRecord], *, since_days: float | None) -> list[dict]:
    """Project store records for cost and yield without serializing whole trajectories."""
    since = (
        datetime.now(timezone.utc) - timedelta(days=since_days) if since_days is not None else None
    )

    def project(record: SessionRecord) -> dict:
        # A missing timestamp gets a synthetic "now" on read. It is not
        # evidence that the record falls inside the reporting window.
        timestamp = record.timestamp
        return {
            **record._legacy_fields,
            "session_id": record.session_id,
            "parent_session_id": record.parent_session_id,
            "timestamp": None
            if timestamp == record._store_invented.get("timestamp")
            else timestamp,
            "dispatch_cause": record.dispatch_cause,
            "deliverables": record.deliverables,
            "_record": record,
        }

    return execution_rows((project(r) for r in records), since=since)


def load_session_rows(
    path: str | Path, *, keep: str = "controller", include_duplicates: bool = False
) -> list[dict]:
    """Load ``session-records.jsonl`` as one row per session.

    Rows tagged with a truthy ``duplicate_of`` by ``gptme-sessions dedup`` are
    excluded, and repeated UUID/8-hex ids keep only their last ledger snapshot
    (resumed sessions record cumulative usage). Recurring 4-hex labels, unknown
    id formats and missing ids are retained rather than guessed to be duplicates.
    Surviving rows preserve ledger order. ``include_duplicates=True`` disables
    both duplicate filters. Pair collapsing still applies;
    use :func:`read_jsonl_rows` for read-modify-write cycles that need every row.
    A missing file yields ``[]``. See :func:`dedupe_monitoring_pairs` for ``keep``.

    This reads a single file. For a store whose history is split across
    rotated archives, pass every file to :func:`load_session_rows_all` instead
    so archived sessions are not silently dropped.
    """
    p = Path(path)
    if not p.exists():
        return []
    rows = _collapse_duplicate_rows(read_jsonl_rows(p), include_duplicates=include_duplicates)
    return dedupe_monitoring_pairs(rows, keep=keep)


def load_session_rows_all(
    paths: Iterable[str | Path],
    *,
    keep: str = "controller",
    include_duplicates: bool = False,
    session_ids: Collection[str] | None = None,
) -> list[dict]:
    """Load and dedupe rows across several ledgers (active file plus archives).

    Archives are append-only and hold rotated history, so a window longer than
    the rotation ``--keep-days`` spans multiple files. Reading only the active
    file would shrink the denominator of any share computed over the window
    without saying so. Pass archives **oldest first**, then the active file, to
    match :meth:`SessionStore.load_all` ordering: duplicate-id collapse keeps the
    last snapshot, i.e. the newest file wins. Missing files are skipped.

    ``session_ids`` restricts the result to a time window. It is applied to the
    raw rows **before** duplicate-id collapse and pair collapsing: a monitoring
    worker can finish inside the window while its controller started before it,
    so collapsing first would drop the worker (its controller exists, just not
    in this window) and then filter out the kept controller, silently omitting
    the session.
    """
    wanted = None if session_ids is None else {str(sid).strip().lower() for sid in session_ids}
    rows: list[dict] = []
    for path in paths:
        p = Path(path)
        if p.exists():
            rows.extend(read_jsonl_rows(p))
    if wanted is not None:
        rows = [row for row in rows if str(row.get("session_id")).strip().lower() in wanted]
    rows = _collapse_duplicate_rows(rows, include_duplicates=include_duplicates)
    return dedupe_monitoring_pairs(rows, keep=keep)


def class_share(
    rows: Iterable[dict],
    non_worthwhile: Iterable[str],
    *,
    class_field: str = "outcome_class",
) -> dict:
    """Share of classified sessions whose class the host calls non-worthwhile.

    A label-based ``noop_share`` passes trivially wherever the launcher labels
    every committing session productive, so this counts by the writer's
    outcome class instead. Writers use different vocabularies, so the host
    supplies the class names (e.g. ``maintenance_motion`` and ``noop``).

    ``share`` is over rows that carry a class; ``coverage`` says how many do.
    A share with low coverage describes the classified subset, not the window.
    Pass rows from :func:`load_session_rows` so monitoring pairs count once.
    Returns ``share: None`` when no row is classified.
    """
    names = set(non_worthwhile)
    total = classified = bad = 0
    by_source: dict[str, dict[str, int]] = {}
    for row in rows:
        total += 1
        cls = row.get(class_field)
        if not isinstance(cls, str) or not cls:
            continue
        classified += 1
        cause = row.get("dispatch_cause")
        src = str((cause.get("kind") if isinstance(cause, dict) else None) or "unknown")
        entry = by_source.setdefault(src, {"classified": 0, "non_worthwhile": 0})
        entry["classified"] += 1
        if cls in names:
            bad += 1
            entry["non_worthwhile"] += 1
    return {
        "classes": sorted(names),
        "total": total,
        "classified": classified,
        "coverage": classified / total if total else 0.0,
        "non_worthwhile": bad,
        "share": bad / classified if classified else None,
        "by_dispatch_source": {
            src: {**v, "share": v["non_worthwhile"] / v["classified"]}
            for src, v in sorted(by_source.items())
        },
    }
