"""Public report contracts across rotation, resumes and retries."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.accepted_yield import session_items
from gptme_sessions.cli import cli
from gptme_sessions.session_rows import execution_rows

WORKER = "12345678-aaaa-1234-bbbb-123456789012"
CONTROLLER = {
    "session_id": "abcdf123",
    "execution_role": "controller",
    "child_session_ids": [WORKER],
    "dispatch_cause": {"kind": "monitor", "bound_item": "gptodo:Job.1"},
    "outcome_class": "delivered",
    "cost_usd": 1.5,
}
CHILD = {
    "session_id": WORKER,
    "parent_session_id": "abcdf123",
    "execution_role": "worker",
    "cost_usd": 1.25,
    "served_model": "local/test",
}


@pytest.mark.parametrize("command", ["yield", "cost"])
def test_execution_reports(tmp_path: Path, command: str) -> None:
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    recent = now.isoformat()
    retry = {
        "session_id": "abcdf456",
        "cost_usd": 0.5,
        "dispatch_cause": CONTROLLER["dispatch_cause"],
    }
    archive = [
        CONTROLLER,
        {**CHILD, "cost_usd": 0.25},
        {
            **CONTROLLER,
            "session_id": "abcdf789",
            "dispatch_cause": {"kind": "archived", "task": "Job.1"},
            "timestamp": old,
            "child_session_ids": ["abcdefab"],
        },
        {"session_id": "abcd", "timestamp": old, "cost_usd": 40.0},
    ]
    active = [
        CHILD,
        retry,
        {**retry, "session_id": "bbbbb123", "duplicate_of": "abcdf456"},
        {"session_id": "abcd", "cost_usd": 0.25},
        {"session_id": "abcd", "cost_usd": 0.25},
        {"session_id": "abcdefab", "parent_session_id": "abcdf789"},
    ]
    original = {}
    for filename, rows in [
        ("session-records-archive-01.jsonl", archive),
        ("session-records.jsonl", active),
    ]:
        path = tmp_path / filename
        original[path] = "".join(json.dumps({"timestamp": recent, **r}) + "\n" for r in rows)
        path.write_text(original[path])
    args = ["--sessions-dir", str(tmp_path), command, "--json"]
    if command == "yield":
        outcomes = tmp_path / "outcomes.jsonl"
        outcomes.write_text('{"item":"task:job.1","outcome":"accepted"}\n')
        args.extend(["--outcomes", str(outcomes)])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert all(path.read_text() == raw for path, raw in original.items())
    if command == "yield":
        assert sum(b["sessions"] for b in data.values()) == 5
        assert data["monitor"]["keyed_sessions"] == 2
        assert data["monitor"]["items"] == 1
        assert data["monitor"]["outcomes"] == {"accepted": 1}
        assert data["archived"]["outcomes"] == {"accepted": 1}
        assert data["unknown"]["unkeyed_sessions"] == 2
    else:
        assert data["session_count"] == 5
        assert data["priced_count"] == 4
        assert data["total_cost"] == pytest.approx(2.25)


@pytest.mark.parametrize("key", ["task", "pr"])
def test_execution_identity(key: str) -> None:
    dispatch = {"kind": "monitor", key: "Job.1" if key == "task" else "Org/Repo#7"}
    rows = [
        {**CHILD, "dispatch_cause": {"kind": "worker"}},
        {**CONTROLLER, "dispatch_cause": dispatch},
    ]
    before = deepcopy(rows)
    assert execution_rows(iter(rows)) == [
        {
            **CHILD,
            "controller_session_id": CONTROLLER["session_id"],
            "dispatch_cause": dispatch,
            "outcome_class": "delivered",
        }
    ]
    assert rows == before


def test_roleless_child_with_exact_id() -> None:
    child = {"session_id": WORKER.upper(), "cost_usd": 0.0}
    [joined] = execution_rows([CONTROLLER, child])
    assert joined["session_id"] == WORKER.upper()
    assert joined["cost_usd"] == 0.0
    assert joined["dispatch_cause"] == CONTROLLER["dispatch_cause"]


def test_unresolved_pairs_survive() -> None:
    for rows in [
        [CONTROLLER],
        [CHILD],
        [CONTROLLER, {**CHILD, "parent_session_id": "babababa"}],
        [CONTROLLER, {**CHILD, "controller_session_id": "babababa"}],
        [CONTROLLER, {**CONTROLLER, "session_id": "babababa"}, CHILD],
        [{**CONTROLLER, "child_session_ids": [WORKER, "babababa"]}, CHILD],
        [{**CONTROLLER, "child_session_ids": ["abcd"]}, {**CHILD, "session_id": "abcd"}],
    ]:
        assert execution_rows(rows) == rows


@pytest.mark.parametrize(
    ("bound", "expected"),
    [
        ("task:a-B.2_3", ["task:a-b.2_3"]),
        ("gptodo:Job", ["task:job"]),
        ("pr:Org/Repo#2", ["pr:org/repo#2"]),
        ("task:-job", []),
        ("task:a/b", []),
        ("task:" + "a" * 129, []),
        ("pr:org/repo#0", []),
        ("pr:org/repo#2 tail", []),
        ("task:abc\n", []),
        ("msg:task:a", []),
        ("explore:name", []),
        (123, []),
    ],
)
def test_typed_bound_item(bound: object, expected: list[str]) -> None:
    assert session_items({"dispatch_cause": {"bound_item": bound}}) == expected


def test_typed_bound_item_precedence() -> None:
    for fields, expected in [({"task": "x"}, "task:x"), ({"pr": "a/b#1"}, "pr:a/b#1")]:
        assert session_items({"dispatch_cause": {"bound_item": "task:z", **fields}}) == [expected]
    assert session_items(
        {
            "dispatch_cause": {"bound_item": "msg:x"},
            "deliverables": ["https://github.com/a/b/pull/9"],
        }
    ) == ["pr:a/b#9"]


@pytest.mark.parametrize("command", ["yield", "cost"])
def test_recent_controller_survives_old_worker(tmp_path: Path, command: str) -> None:
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    recent = now.isoformat()
    rows = [
        {**CHILD, "timestamp": old},
        {**CONTROLLER, "timestamp": recent},
        {"session_id": "abcd", "cost_usd": 99, "timestamp": "invalid"},
        {"session_id": "beef", "cost_usd": 99},
    ]
    ledger = tmp_path / "session-records.jsonl"
    original = "".join(json.dumps(row) + "\n" for row in rows)
    ledger.write_text(original)
    result = CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path), command, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert ledger.read_text() == original
    if command == "yield":
        assert set(data) == {"monitor"}
        assert data["monitor"]["sessions"] == 1
    else:
        assert data["session_count"] == 1
        assert data["total_cost"] == CONTROLLER["cost_usd"]


def test_window_uses_record_timestamp_and_includes_exact_cutoff() -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        {**CONTROLLER, "timestamp": "2025-12-01T10:00:00Z"},
        {**CHILD, "start_time": "2025-12-31T23:59:59Z", "timestamp": "2026-01-01T01:00:00+01:00"},
        {"session_id": "beef", "timestamp": None},
        {"session_id": "cafe", "timestamp": 1},
    ]
    [joined] = execution_rows(rows, since=now)
    assert joined["session_id"] == WORKER
    assert joined["cost_usd"] == CHILD["cost_usd"]
    assert joined["controller_session_id"] == CONTROLLER["session_id"]
    assert joined["outcome_class"] == CONTROLLER["outcome_class"]
    assert len(execution_rows(rows)) == 3
