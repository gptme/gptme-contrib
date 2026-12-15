"""Report-only audit of the waiting stock (``triage(tasks_dir, now=...)``).

Reads ``state: waiting`` tasks and the stored sweep receipts
(``state/gate-receipts.json``, see :mod:`gptodo.gate_sweep`) and reports four
kinds of finding. It never probes, never reaches the network, never writes a
task or receipt, and never releases or cancels anything. Findings are advice
for a human or a later ``gate sweep --apply``.

Reasons (one :class:`TriageFinding` per task and reason):

* ``resolved-ref``: a ``pr``/``issue``/``time`` gate whose stored receipt says
  ``resolved`` **and** whose receipt ``source`` equals the source the sweep
  would write for the *current* gate (``gate:pr <ref> (graphql)``,
  ``gate:issue <ref> (graphql)``, ``gate:time <deadline>``). A receipt for an
  older ref or deadline does not count. The finding reports the stored
  receipt; it does not re-check GitHub.
* ``terminal-dependency``: every effective dependency (nonempty ``requires``,
  otherwise ``depends``, plus a ``task`` gate's ``ref``) resolves to a
  ``done``/``cancelled`` task file, found the way ``gate watch`` finds one (the
  live tree and ``archive/``). A URL dependency is unknown here, so it blocks
  the finding; a missing dependency file is not terminal.
* ``deadline-unevaluated``: the gate deadline has passed and no receipt, of any
  source, was written at or after it. A sweep that never ran past the deadline
  leaves the owner unaware that the deadline passed.
* ``rearmed``: ``waiting_spell_count >= REARM_THRESHOLD``. That field counts
  distinct waiting spells (incremented by the ``state: waiting`` transition in
  :mod:`gptodo.lifecycle`); three or more means the task has been re-parked
  repeatedly. There is no separate "rearm" field in the task schema.

Only ``state: waiting`` tasks are reported. Top-level ``*.md`` files are read,
like ``gate sweep``. Unreadable files are skipped.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gptodo.frontmatter_compat import frontmatter
from gptodo.gate import Gate, GateKind, parse_gate
from gptodo.gate_sweep import load_receipts, receipts_path
from gptodo.gate_watch import TERMINAL_STATES, _depends, find_task_file

REASON_RESOLVED_REF = "resolved-ref"
REASON_TERMINAL_DEPENDENCY = "terminal-dependency"
REASON_DEADLINE_UNEVALUATED = "deadline-unevaluated"
REASON_REARMED = "rearmed"

REARM_THRESHOLD = 3


@dataclass(frozen=True)
class TriageFinding:
    """One audit finding: which task, which reason, and the evidence."""

    task: str
    reason: str
    detail: str


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return _aware(dt).astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_stamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _expected_source(gate: Gate) -> str | None:
    """The receipt ``source`` the sweep writes for *gate* today, or ``None``."""
    if gate.kind in (GateKind.PR, GateKind.ISSUE) and gate.ref:
        return f"gate:{gate.kind.value} {gate.ref} (graphql)"
    if gate.kind is GateKind.TIME and gate.deadline is not None:
        return f"gate:time {_iso(gate.deadline)}"
    return None


def _resolved_by_receipt(gate: Gate, receipt: dict[str, Any]) -> bool:
    expected = _expected_source(gate)
    return (
        expected is not None
        and receipt.get("result") == "resolved"
        and receipt.get("source") == expected
    )


def _is_terminal(tasks_dir: Path, dep: str) -> bool:
    path = find_task_file(tasks_dir, dep)
    if path is None:
        return False
    try:
        state = frontmatter.load(path).metadata.get("state")
    except Exception:
        return False
    return state in TERMINAL_STATES


def _effective_deps(metadata: dict[str, Any], gate: Gate | None) -> list[str]:
    deps = _depends(metadata)
    if gate is not None and gate.kind is GateKind.TASK and gate.ref and gate.ref not in deps:
        deps.append(gate.ref)
    return deps


def _spell_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def triage(tasks_dir: Path, now: datetime | None = None) -> list[TriageFinding]:
    """Audit the waiting tasks in *tasks_dir*. Report only; nothing is written."""
    now = _aware(now or datetime.now(timezone.utc))
    receipts = load_receipts(receipts_path(tasks_dir))
    findings: list[TriageFinding] = []

    for path in sorted(tasks_dir.glob("*.md")):
        try:
            metadata = frontmatter.load(path).metadata
        except Exception:
            continue
        if metadata.get("state") != "waiting":
            continue
        name = path.stem
        gate = parse_gate(metadata)
        receipt = receipts.get(name)

        if gate is not None and receipt is not None and _resolved_by_receipt(gate, receipt):
            findings.append(
                TriageFinding(
                    name,
                    REASON_RESOLVED_REF,
                    f"stored receipt says resolved at {receipt.get('last_checked', '?')} "
                    f"via {receipt.get('source')} (no re-probe)"
                    + (f": {receipt['detail']}" if receipt.get("detail") else ""),
                )
            )

        deps = _effective_deps(metadata, gate)
        if deps and not any(d.startswith(("http://", "https://")) for d in deps):
            if all(_is_terminal(tasks_dir, dep) for dep in deps):
                findings.append(
                    TriageFinding(
                        name,
                        REASON_TERMINAL_DEPENDENCY,
                        "all dependencies terminal: " + ", ".join(deps),
                    )
                )

        if gate is not None and gate.deadline is not None and now >= gate.deadline:
            checked = _parse_stamp(receipt.get("last_checked")) if receipt else None
            if checked is None or checked < gate.deadline:
                findings.append(
                    TriageFinding(
                        name,
                        REASON_DEADLINE_UNEVALUATED,
                        f"deadline {_iso(gate.deadline)} passed at {_iso(now)}; "
                        "no receipt evaluated at or after it",
                    )
                )

        spells = _spell_count(metadata.get("waiting_spell_count"))
        if spells is not None and spells >= REARM_THRESHOLD:
            findings.append(
                TriageFinding(
                    name,
                    REASON_REARMED,
                    f"waiting_spell_count {spells} >= {REARM_THRESHOLD} (re-parked repeatedly)",
                )
            )

    return sorted(findings, key=lambda f: (f.task, f.reason))
