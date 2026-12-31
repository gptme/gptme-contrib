"""One row per session for the five behavior counters, appended after each session.

Rows live in ``behavior-counters.jsonl`` next to ``session-records.jsonl``, keyed
on ``session_id`` and only ever appended, the way :mod:`grade_history` keeps
grades. Every counter value carries its version. The newest row per
``(session_id)`` is the current one; a row that repeats it is not written again.

A monitoring controller and its worker share one transcript. Both have a record,
so :func:`one_per_session` drops the controller's row when the reader asks for
counts: the pair is counted once, on the worker.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gptme_sessions.compressed import DecompressorUnavailable, open_session_text
from gptme_sessions.config import BehaviorConfig, load_config
from gptme_sessions.transcript import read_transcript

from .behavior_counters import VERSIONS, BehaviorCounts, BehaviorSettings, count_messages
from .ephemeral_launches import parser_available
from .session_rows import dedupe_monitoring_pairs

if TYPE_CHECKING:
    from .record import SessionRecord

logger = logging.getLogger(__name__)

BEHAVIOR_FILE = "behavior-counters.jsonl"
_COUNTERS = (
    "slow_searches",
    "minutes_left",
    "blocked_waiting",
    "failed_calls",
    "auto_compaction",
    "ephemeral_launches",
)


@dataclass
class BehaviorRow:
    session_id: str
    harness: str | None
    model: str | None
    reasoning_effort: str | None
    counters: dict[str, Any]
    at: str = ""
    versions: dict[str, str] = field(default_factory=dict)
    """Every definition the session was counted under, also of counters without a value."""
    started_at: str | None = None
    """When the session began, so that rows can be put on a time axis without the records.
    ``None`` when neither the transcript nor the record says."""
    run_type: str | None = None
    harness_version: str | None = None
    settings: str | None = None
    """Fingerprint of the agent's own phrases; ``None`` when counted with the defaults."""
    has_start_field: bool = True
    """``False`` for a stored row from before ``started_at`` existed: count it again.
    A row that has the field with ``None`` is finished; its start is unknown. Not stored."""

    def __post_init__(self) -> None:
        if not self.at:
            self.at = datetime.now(timezone.utc).isoformat()

    @classmethod
    def build(
        cls,
        record: SessionRecord,
        counts: BehaviorCounts,
        *,
        started_at: str | None = None,
        harness_version: str | None = None,
        settings: BehaviorSettings | None = None,
    ) -> BehaviorRow:
        """A row whose every counter value names its own version."""
        body = counts.to_dict()
        versions = body.pop("versions")
        if body["ephemeral_launches"] is None and not parser_available():
            # The count is open until the parser is installed: a row that names the
            # version would be skipped by every later backfill. When the parser is
            # there and failed on this transcript, it would only fail again.
            versions.pop("ephemeral_launches", None)
        counters = {
            name: None if body[name] is None else {**body[name], "version": versions[name]}
            for name in _COUNTERS
        }
        return cls(
            session_id=record.session_id,
            harness=record.harness,
            model=(record.served_model or record.model),
            reasoning_effort=record.reasoning_effort,
            counters=counters,
            versions=versions,
            started_at=started_at or record.start_time,
            run_type=record.run_type,
            harness_version=harness_version,
            settings=settings.fingerprint() if settings else None,
        )

    def to_row(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "at": self.at,
            "harness": self.harness,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "counters": self.counters,
            "versions": self.versions,
            "started_at": self.started_at,
            "run_type": self.run_type,
            "harness_version": self.harness_version,
            "settings": self.settings,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> BehaviorRow | None:
        try:
            return cls(
                session_id=str(row["session_id"]),
                harness=row.get("harness"),
                model=row.get("model"),
                reasoning_effort=row.get("reasoning_effort"),
                counters=dict(row["counters"]),
                at=str(row.get("at") or ""),
                versions=dict(row.get("versions") or {}),
                started_at=row.get("started_at"),
                run_type=row.get("run_type"),
                harness_version=row.get("harness_version"),
                settings=row.get("settings"),
                has_start_field="started_at" in row,
            )
        except (KeyError, TypeError, ValueError):
            return None


class BehaviorHistory:
    """Reader/writer for ``behavior-counters.jsonl``."""

    def __init__(self, sessions_dir: Path):
        self.path = Path(sessions_dir) / BEHAVIOR_FILE

    def load(self) -> list[BehaviorRow]:
        if not self.path.exists():
            return []
        rows: list[BehaviorRow] = []
        with open(self.path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                row = BehaviorRow.from_row(raw) if isinstance(raw, dict) else None
                if row is not None:
                    rows.append(row)
        return rows

    def current(self) -> dict[str, BehaviorRow]:
        """Newest row per session; ties go to the row written later."""
        out: dict[str, BehaviorRow] = {}
        for row in self.load():
            held = out.get(row.session_id)
            if held is None or row.at >= held.at:
                out[row.session_id] = row
        return out

    def append(self, rows: Iterable[BehaviorRow]) -> int:
        """Append rows; one that repeats the session's newest row is skipped."""
        have = self.current()
        new: list[BehaviorRow] = []
        for row in rows:
            held = have.get(row.session_id)
            if held is not None and replace(held, at=row.at) == row:
                continue
            have[row.session_id] = row
            new.append(row)
        self.add(new)
        return len(new)

    def add(self, rows: Iterable[BehaviorRow]) -> None:
        """Append rows without reading the history, which grows with every session.

        A repeated row does no harm: readers take the newest one.
        """
        lines = [json.dumps(row.to_row(), sort_keys=True) for row in rows]
        if not lines:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            torn = os.fstat(fd).st_size > 0 and not _ends_with_newline(self.path)
            os.write(fd, (("\n" if torn else "") + "\n".join(lines) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)


def _ends_with_newline(path: Path) -> bool:
    with open(path, "rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) == b"\n"


def recorded_path(record: SessionRecord) -> Path | None:
    """The transcript where the record says it is, if it is still there."""
    if not record.trajectory_path:
        return None
    path = Path(record.trajectory_path).expanduser()
    return path if path.is_file() else None


_GPTME_VERSION = re.compile(r"\bagent running in gptme v([\w.+-]+\w)")
_VERSION_LINES = 50  # the harness names itself near the start


def harness_version(path: Path) -> str | None:
    """The version of the harness that wrote this transcript, where it says so.

    Claude Code puts it on its rows, Codex in the session header and gptme in the
    system prompt. The other formats don't record it.
    """
    try:
        with open_session_text(path) as f:
            for _, line in zip(range(_VERSION_LINES), f):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload")
                if row.get("type") == "session_meta" and isinstance(payload, dict):
                    found = payload.get("cli_version")
                elif row.get("role") == "system" and isinstance(row.get("content"), str):
                    m = _GPTME_VERSION.search(row["content"][:2000])
                    found = m[1] if m else None
                else:
                    found = row.get("version") if "sessionId" in row else None
                if isinstance(found, str) and found:
                    return found
    except (OSError, ValueError, DecompressorUnavailable):
        pass
    return None


def configured_settings(config: BehaviorConfig | None = None) -> BehaviorSettings:
    """The agent's own deadline phrase and queue commands from the config file."""
    if config is None:
        config = load_config().behavior
    own = {
        "deadline_pattern": config.deadline_pattern,
        "queue_pattern": config.queue_pattern,
        "duration_pattern": config.duration_pattern,
    }
    return BehaviorSettings(**{k: re.compile(v) for k, v in own.items() if v is not None})


def count_record(
    record: SessionRecord,
    settings: BehaviorSettings | None = None,
    locate: Callable[[SessionRecord], Path | None] = recorded_path,
) -> BehaviorRow | None:
    """Count a record's transcript. ``None`` when disabled or it has none to read.

    An agent that moves old transcripts elsewhere passes its own ``locate``.
    Without ``settings``, those of the config file apply. Configuration errors
    propagate; only transcript failures are treated as missing data.
    """
    config = load_config().behavior
    if not config.enabled:
        return None
    settings = settings or configured_settings(config)
    path = locate(record)
    if path is None:
        return None
    try:
        transcript = read_transcript(path)
        counts = count_messages(
            transcript.messages,
            record.harness or "unknown",
            path=path,
            settings=settings,
            fallback_end=record.end_time,
        )
    except Exception as exc:  # a broken transcript must not fail the session hook
        logger.warning("behavior counters not written for %s: %s", record.session_id, exc)
        return None
    return BehaviorRow.build(
        record,
        counts,
        started_at=transcript.started_at,
        harness_version=harness_version(path),
        settings=settings,
    )


def one_per_session(rows: Iterable[BehaviorRow], raw_records: Iterable[dict]) -> list[BehaviorRow]:
    """Drop the row of each monitoring controller whose worker's row is present.

    ``raw_records`` are rows of ``session-records.jsonl`` as dicts: the role and
    the child ids are not record fields, only keys of the stored row.
    """
    rows = list(rows)
    present = {r.session_id for r in rows}
    meta = [r for r in raw_records if r.get("session_id") in present]
    kept = {m["session_id"] for m in dedupe_monitoring_pairs(meta, keep="worker")}
    known = {m["session_id"] for m in meta}
    return [r for r in rows if r.session_id in kept or r.session_id not in known]


def _lacks_only_new_counters(held: BehaviorRow | None, settings: BehaviorSettings) -> bool:
    """True when ``held`` was counted under the same settings and differs from
    ``VERSIONS`` only by counters that did not exist yet.

    Its transcript is gone, so it cannot be recounted; that is not a failure to
    report on every later run.
    """
    return (
        held is not None
        and held.settings == settings.fingerprint()
        and bool(held.versions)
        and all(VERSIONS.get(name) == version for name, version in held.versions.items())
    )


def backfill(
    records: Iterable[SessionRecord],
    history: BehaviorHistory,
    settings: BehaviorSettings | None = None,
    locate: Callable[[SessionRecord], Path | None] = recorded_path,
) -> tuple[int, int]:
    """Count every record without a row, or with one from an older counter version,
    from other settings or from before rows had the start field.

    Returns ``(written, no_transcript)``, or ``(0, 0)`` when disabled.
    Invalid configuration raises before any rows are counted or written.
    """
    config = load_config().behavior
    if not config.enabled:
        return 0, 0
    settings = settings or configured_settings(config)
    counted_with = settings.fingerprint()
    have = history.current()
    rows: list[BehaviorRow] = []
    missing = 0
    for record in records:
        held = have.get(record.session_id)
        current = held is not None and held.versions == VERSIONS and held.settings == counted_with
        if current and held is not None and held.has_start_field:
            continue
        row = count_record(record, settings, locate)
        if row is None:
            # A row that only lacks the start field stays as it is, and so does
            # one that only lacks counters added since it was counted.
            if not current and not _lacks_only_new_counters(held, settings):
                missing += 1
        else:
            rows.append(row)
    return history.append(rows), missing
