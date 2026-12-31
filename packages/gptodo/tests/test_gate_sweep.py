"""Tests for ``gptodo gate sweep``."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from gptodo import gate_sweep, gate_watch
from gptodo.cli import cli
from gptodo.frontmatter_compat import frontmatter
from gptodo.gate import validate_value
from gptodo.gate_sweep import (
    build_graphql_query,
    fetch_github_states,
    load_receipts,
    receipts_path,
    sweep,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
PAST = (NOW - timedelta(days=1)).isoformat()
FUTURE = (NOW + timedelta(days=1)).isoformat()


def _write(tasks: Path, name: str, **meta: Any) -> Path:
    tasks.mkdir(parents=True, exist_ok=True)
    meta.setdefault("state", "waiting")
    meta.setdefault("created", "2026-12-01")
    path = tasks / f"{name}.md"
    path.write_text(frontmatter.dumps(frontmatter.Post(f"# {name}\n", **meta)))
    return path


def _meta(path: Path) -> dict[str, Any]:
    return frontmatter.load(path).metadata


def _fetcher(states: dict[tuple[str, str, int, str], str | None], calls: list | None = None):
    def fetch(keys):
        if calls is not None:
            calls.append(list(keys))
        return {k: states.get(k) for k in keys}

    return fetch


def test_pr_and_issue_refs_batched_into_one_call(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "a", gate={"kind": "pr", "ref": "o/r#1"})
    _write(tasks, "b", gate={"kind": "issue", "ref": "https://github.com/O/R/issues/2"})
    _write(tasks, "c", gate={"kind": "pr", "ref": "o/r#3"})
    calls: list = []
    states = {
        ("o", "r", 1, "pr"): "MERGED",
        ("o", "r", 2, "issue"): "OPEN",
        ("o", "r", 3, "pr"): None,
    }
    receipts = {r.task: r for r in sweep(tasks, now=NOW, github_fetcher=_fetcher(states, calls))}
    assert len(calls) == 1 and len(calls[0]) == 3
    assert receipts["a"].result == "resolved" and receipts["a"].action == "release"
    assert receipts["b"].result == "waiting"
    # Unknown state is fail-safe: still waiting, never resolved.
    assert receipts["c"].result == "error" and receipts["c"].action is None
    # Dry run writes receipts but never touches the tasks.
    assert _meta(tasks / "a.md")["state"] == "waiting"
    stored = load_receipts(receipts_path(tasks))
    assert stored["a"]["result"] == "resolved" and stored["a"]["applied"] is False
    assert stored["a"]["last_checked"] == NOW.isoformat()


def test_apply_releases_resolved_gate(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "a", gate={"kind": "pr", "ref": "o/r#1"}, waiting_for="PR merge")
    [r] = sweep(
        tasks, apply=True, now=NOW, github_fetcher=_fetcher({("o", "r", 1, "pr"): "CLOSED"})
    )
    assert r.applied
    meta = _meta(tasks / "a.md")
    assert meta["state"] == "todo"
    assert "waiting_for" not in meta


def test_time_gate_and_task_gate(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "dep", state="done")
    _write(tasks, "open-dep", state="active")
    _write(tasks, "t1", gate={"kind": "time", "deadline": PAST})
    _write(tasks, "t2", gate={"kind": "time", "deadline": FUTURE})
    _write(tasks, "k1", gate={"kind": "task", "ref": "dep"}, depends=["dep"])
    _write(tasks, "k2", gate={"kind": "task", "ref": "open-dep"}, depends=["open-dep"])
    receipts = {r.task: r for r in sweep(tasks, apply=True, now=NOW)}
    assert receipts["t1"].result == "resolved"
    assert receipts["t2"].result == "waiting"
    assert receipts["k1"].result == "resolved"
    assert receipts["k2"].result == "waiting"
    assert _meta(tasks / "t1.md")["state"] == "todo"
    assert _meta(tasks / "k1.md")["state"] == "todo"
    assert _meta(tasks / "k2.md")["state"] == "waiting"


def test_event_probe_respects_min_interval(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    marker = tmp_path / "count"
    probe = f"echo x >> {marker}; exit 1"
    _write(tasks, "e", gate={"kind": "event", "deadline": FUTURE}, probe=probe)
    [first] = sweep(tasks, now=NOW)
    assert first.result == "waiting"
    assert first.next_eligible == (NOW + timedelta(minutes=15)).isoformat()
    [second] = sweep(tasks, now=NOW + timedelta(minutes=5))
    assert second.result == "skipped"
    # A skipped evaluation keeps the previous receipt.
    assert load_receipts(receipts_path(tasks))["e"]["last_checked"] == NOW.isoformat()
    [third] = sweep(tasks, now=NOW + timedelta(minutes=16))
    assert third.result == "waiting"
    sweep(tasks, now=NOW + timedelta(minutes=17), force=True)
    assert marker.read_text().count("x") == 3


def _decision(**overrides: Any) -> dict[str, Any]:
    gate = {
        "kind": "decision",
        "actor": "erik",
        "question": "Ship it?",
        "default": "ship on the deadline",
        "deadline": PAST,
        "on_timeout": "default",
        "reversible": True,
    }
    gate.update(overrides)
    return gate


def test_timeout_default_applies_for_reversible_gate(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "d", gate=_decision())
    [r] = sweep(tasks, apply=True, now=NOW)
    assert r.result == "timeout" and r.action == "default" and r.applied
    meta = _meta(tasks / "d.md")
    assert meta["state"] == "todo"
    assert "ship on the deadline" in meta["next_action"]


@pytest.mark.parametrize(
    "dependencies",
    [
        {"depends": ["prereq"]},
        {"requires": ["prereq"]},
        {"requires": "prereq"},
        {"requires": [], "depends": ["prereq"]},
        {"requires": ["prereq"], "depends": ["done-task"]},
    ],
)
def test_timeout_default_held_while_a_dependency_is_open(
    tmp_path: Path, dependencies: dict[str, Any]
) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "prereq", state="active")
    _write(tasks, "done-task", state="done")
    _write(tasks, "d", gate=_decision(), **dependencies)
    [r] = sweep(tasks, apply=True, now=NOW)
    assert r.result == "timeout" and r.action is None and not r.applied
    assert "on_timeout default held: waiting on task(s): prereq=active" in r.detail
    assert _meta(tasks / "d.md")["state"] == "waiting"

    _write(tasks, "prereq", state="done")
    [r] = sweep(tasks, apply=True, now=NOW + timedelta(hours=1))
    assert r.action == "default" and r.applied
    assert _meta(tasks / "d.md")["state"] == "todo"


def test_timeout_default_requires_overrides_stale_depends(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "done-task", state="done")
    _write(tasks, "open-task", state="active")
    path = _write(tasks, "d", gate=_decision(), requires=["done-task"], depends=["open-task"])
    [r] = sweep(tasks, apply=True, now=NOW)
    assert r.result == "timeout" and r.action == "default" and r.applied
    assert _meta(path)["state"] == "todo"
    assert "ship on the deadline" in _meta(path)["next_action"]


def test_decision_before_deadline_waits(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "d", gate=_decision(deadline=FUTURE))
    [r] = sweep(tasks, apply=True, now=NOW)
    assert r.result == "waiting" and r.action is None
    assert "Ship it?" in r.detail


def test_timeout_escalates_once(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "d", gate=_decision(on_timeout="escalate", reversible=False))
    [first] = sweep(tasks, apply=True, now=NOW)
    assert first.action == "escalate" and first.applied
    meta = _meta(tasks / "d.md")
    assert meta["state"] == "waiting"
    assert meta["gate"]["escalated"] == NOW.isoformat()
    [second] = sweep(tasks, apply=True, now=NOW + timedelta(hours=1))
    assert second.result == "timeout" and second.action is None
    assert "already escalated" in second.detail


def test_timeout_drop_cancels_with_notice(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "x", gate={"kind": "pr", "ref": "o/r#9", "deadline": PAST, "on_timeout": "drop"})
    [r] = sweep(tasks, apply=True, now=NOW, github_fetcher=_fetcher({("o", "r", 9, "pr"): "OPEN"}))
    assert r.result == "timeout" and r.action == "drop" and r.applied
    post = frontmatter.load(tasks / "x.md")
    assert post.metadata["state"] == "cancelled"
    assert "Dropped by `gptodo gate sweep`" in post.content


def test_timeout_action_filter_holds_unlisted_actions(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "d", gate=_decision())
    _write(tasks, "x", gate={"kind": "pr", "ref": "o/r#9", "deadline": PAST, "on_timeout": "drop"})
    _write(tasks, "e", gate=_decision(on_timeout="escalate", reversible=False))
    receipts = {
        r.task: r
        for r in sweep(
            tasks,
            apply=True,
            now=NOW,
            github_fetcher=_fetcher({("o", "r", 9, "pr"): "OPEN"}),
            timeout_actions=frozenset({"escalate"}),
        )
    }
    for held in ("d", "x"):
        r = receipts[held]
        assert r.result == "timeout" and r.action is None and not r.applied
        assert "held: not enabled for this sweep" in r.detail
        assert _meta(tasks / f"{held}.md")["state"] == "waiting"
    assert receipts["e"].action == "escalate" and receipts["e"].applied
    assert _meta(tasks / "e.md")["gate"]["escalated"] == NOW.isoformat()


def test_cli_timeout_action_option_reaches_sweep(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def fake_sweep(tasks_dir, **kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr("gptodo.gate_sweep.sweep", fake_sweep)
    (tmp_path / "tasks").mkdir()
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli, ["gate", "sweep", "--timeout-action", "escalate", "--timeout-action", "default"]
    )
    assert result.exit_code == 0, result.output
    assert seen["timeout_actions"] == frozenset({"escalate", "default"})
    CliRunner().invoke(cli, ["gate", "sweep"])
    assert seen["timeout_actions"] is None


def test_unparseable_wait_floor_fails_closed(tmp_path: Path) -> None:
    """A floor the sweep cannot read must not let the gate release or time out."""
    tasks = tmp_path / "tasks"
    for name, wait in (("words", "next tuesday"), ("number", 20261220)):
        _write(
            tasks,
            name,
            wait=wait,
            gate={"kind": "pr", "ref": "o/r#9", "deadline": PAST, "on_timeout": "drop"},
        )
    calls: list = []
    receipts = {
        r.task: r
        for r in sweep(
            tasks,
            apply=True,
            now=NOW,
            github_fetcher=_fetcher({("o", "r", 9, "pr"): "MERGED"}, calls),
        )
    }
    for name in ("words", "number"):
        r = receipts[name]
        assert r.result == "waiting" and r.source == "wait" and r.action is None
        assert "unparseable wait" in r.detail
        assert _meta(tasks / f"{name}.md")["state"] == "waiting"
    assert calls == []  # held tasks are not even queried


def test_empty_wait_is_no_floor(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "e", wait="", gate={"kind": "pr", "ref": "o/r#9"})
    [r] = sweep(
        tasks, apply=True, now=NOW, github_fetcher=_fetcher({("o", "r", 9, "pr"): "MERGED"})
    )
    assert r.result == "resolved" and r.applied


def test_ungated_task_is_reported_never_released(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "p", probe="true")
    _write(tasks, "n", waiting_for="someone, eventually")
    receipts = {r.task: r for r in sweep(tasks, apply=True, now=NOW)}
    assert receipts["p"].result == "resolved" and receipts["p"].action is None
    assert receipts["n"].result == "uncheckable"
    assert _meta(tasks / "p.md")["state"] == "waiting"


def test_future_wait_floor_defers_probe_and_release(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    marker = tmp_path / "probe-ran"
    _write(tasks, "g", gate={"kind": "pr", "ref": "o/r#1"}, wait=FUTURE)
    _write(tasks, "p", probe=f"touch {marker}", wait=FUTURE)
    # An overdue drop-on-timeout gate must not be cancelled before the floor.
    _write(
        tasks,
        "d",
        gate={"kind": "pr", "ref": "o/r#9", "deadline": PAST, "on_timeout": "drop"},
        wait=FUTURE,
    )
    merged = _fetcher({("o", "r", 1, "pr"): "MERGED", ("o", "r", 9, "pr"): "OPEN"})
    receipts = {r.task: r for r in sweep(tasks, apply=True, now=NOW, github_fetcher=merged)}
    for name in ("g", "p", "d"):
        assert receipts[name].result == "waiting", receipts[name]
        assert receipts[name].source == "wait" and receipts[name].action is None
        assert receipts[name].next_eligible == FUTURE
        assert _meta(tasks / f"{name}.md")["state"] == "waiting"
    assert not marker.exists(), "probe ran before the wait floor"


def test_past_or_date_only_wait_floor(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "past", gate={"kind": "pr", "ref": "o/r#1"}, wait=PAST)
    tomorrow = NOW.astimezone().date() + timedelta(days=1)
    _write(tasks, "tomorrow", probe="true", wait=tomorrow.isoformat())
    merged = _fetcher({("o", "r", 1, "pr"): "MERGED"})
    receipts = {r.task: r for r in sweep(tasks, apply=True, now=NOW, github_fetcher=merged)}
    assert receipts["past"].applied and _meta(tasks / "past.md")["state"] == "todo"
    assert receipts["tomorrow"].source == "wait"
    floor = datetime(tomorrow.year, tomorrow.month, tomorrow.day).astimezone(timezone.utc)
    assert receipts["tomorrow"].next_eligible == floor.isoformat()


def test_non_waiting_tasks_are_ignored(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "a", state="todo", gate={"kind": "time", "deadline": PAST})
    assert sweep(tasks, apply=True, now=NOW) == []


def test_graphql_query_and_partial_errors() -> None:
    keys = [("o", "r", 1, "pr"), ("o", "gone", 2, "pr")]
    query = build_graphql_query(keys)
    assert 'r0: repository(owner: "o", name: "r")' in query
    assert "issueOrPullRequest(number: 2)" in query
    payload = {
        "data": {
            "r0": {"issueOrPullRequest": {"__typename": "PullRequest", "state": "MERGED"}},
            "r1": None,
        },
        "errors": [{"message": "Could not resolve to a Repository"}],
    }

    def runner(*args: Any, **kwargs: Any):
        return subprocess.CompletedProcess(args[0], 1, json.dumps(payload), "")

    assert fetch_github_states(keys, runner=runner) == {
        ("o", "r", 1, "pr"): "MERGED",
        ("o", "gone", 2, "pr"): None,
    }

    def broken(*args: Any, **kwargs: Any):
        raise OSError("no gh")

    assert fetch_github_states(keys, runner=broken) == {
        ("o", "r", 1, "pr"): None,
        ("o", "gone", 2, "pr"): None,
    }


def test_graphql_typename_mismatch_stays_unknown() -> None:
    """A closed Issue must not resolve a ``pr`` gate (and vice versa)."""
    keys = [("o", "r", 1, "pr"), ("o", "r", 2, "issue")]
    payload = {
        "data": {
            "r0": {"issueOrPullRequest": {"__typename": "Issue", "state": "CLOSED"}},
            "r1": {"issueOrPullRequest": {"__typename": "PullRequest", "state": "MERGED"}},
        }
    }

    def runner(*args: Any, **kwargs: Any):
        return subprocess.CompletedProcess(args[0], 0, json.dumps(payload), "")

    assert fetch_github_states(keys, runner=runner) == {
        ("o", "r", 1, "pr"): None,
        ("o", "r", 2, "issue"): None,
    }


def test_cli_sweep_and_show_receipt(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "t", gate={"kind": "time", "deadline": PAST})
    env = {"GPTODO_TASKS_DIR": str(tasks)}
    result = CliRunner().invoke(cli, ["gate", "sweep"], env=env)
    assert result.exit_code == 0, result.output
    assert "resolved" in result.output and "(dry run)" in result.output
    shown = CliRunner().invoke(cli, ["show", "t"], env=env)
    assert shown.exit_code == 0, shown.output
    assert "Gate check" in shown.output and "resolved" in shown.output
    applied = CliRunner().invoke(cli, ["gate", "sweep", "--apply", "--json"], env=env)
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output)[0]["applied"] is True
    assert _meta(tasks / "t.md")["state"] == "todo"


def test_validate_value_field() -> None:
    assert validate_value({}) == []
    assert validate_value({"value": {"kind": "revenue", "note": "renewal"}}) == []
    assert validate_value({"value": "high"})
    assert validate_value({"value": {"kind": "vibes"}})
    assert validate_value({"value": {"kind": "risk", "extra": 1}})


def test_apply_preserves_concurrent_gate_edits(tmp_path: Path) -> None:
    """The fetch can take minutes; a waiting-state check alone is not a CAS."""
    from gptodo.lifecycle import mutate_task

    tasks = tmp_path / "tasks"
    path = _write(
        tasks, "d", gate={"kind": "pr", "ref": "o/r#1", "deadline": PAST, "on_timeout": "drop"}
    )

    def fetch(keys):
        mutate_task(
            path,
            patch={
                "gate": {"kind": "pr", "ref": "o/r#2", "deadline": FUTURE, "on_timeout": "escalate"}
            },
        )
        return {("o", "r", 1, "pr"): "CLOSED"}

    [result] = sweep(tasks, apply=True, now=NOW, github_fetcher=fetch)
    assert _meta(path)["state"] == "waiting"
    assert _meta(path)["gate"]["ref"] == "o/r#2"
    assert not result.applied
    assert result.result == "error"


def test_legacy_and_task_checks_obey_minimum_interval(tmp_path: Path, monkeypatch) -> None:
    from gptodo.gate_watch import Watch

    tasks = tmp_path / "tasks"
    _write(tasks, "legacy", waiting_for=[{"type": "pr_merged", "ref": "o/r#1"}])
    _write(
        tasks,
        "dep",
        gate={"kind": "task", "ref": "https://github.com/o/r/issues/2"},
        depends=["https://github.com/o/r/issues/2"],
    )
    calls = []

    def resolve(path, tasks_dir):
        calls.append(path.stem)
        return Watch(source="test", check=lambda: (False, "waiting"))

    monkeypatch.setattr("gptodo.gate_sweep.resolve_watch", resolve)
    sweep(tasks, now=NOW)
    second = sweep(tasks, now=NOW + timedelta(minutes=1))
    assert len(calls) == 2
    assert all(r.result == "skipped" for r in second)


def test_waiting_lint_warns_on_missing_condition_and_unread_review_by() -> None:
    from gptodo.utils import lint_frontmatter_fields

    findings = lint_frontmatter_fields({"state": "waiting", "review_by": "2026-12-01"})
    assert any(
        field == "waiting_for" and severity == "warn-waiting" for severity, field, _ in findings
    )
    assert any(
        field == "review_by" and severity == "warn-unread" for severity, field, _ in findings
    )
    for condition in (
        {"gate": {"kind": "time", "deadline": FUTURE}},
        {"probe": "true"},
        {"depends": ["other"]},
        {"waiting_for": "other-task"},
        {"waiting_for": {"type": "pr_merged", "ref": "o/r#1"}},
        {"waiting_for": ["maintainer reply", {"type": "time", "ref": FUTURE}]},
    ):
        assert not any(
            field == "waiting_for"
            for _, field, _ in lint_frontmatter_fields({"state": "waiting", **condition})
        )
    # A top-level ``ref``/``deadline`` is not read by ``gate sweep`` and is an
    # unknown field, so it must not silence the missing-condition warning.
    # Neither does prose ``waiting_for``, which the sweep reports uncheckable,
    # nor a structured condition with no ref or an unknown type.
    for orphan in (
        {"ref": "o/r#1"},
        {"deadline": FUTURE},
        {"waiting_for": "PR merge"},
        {"waiting_for": "PR #815 review"},
        {"waiting_for": ["maintainer reply", "release published"]},
        {"waiting_for": {"type": "pr_merged"}},
        {"waiting_for": {"type": "pr_mreged", "ref": "o/r#1"}},
    ):
        assert any(
            field == "waiting_for" and severity == "warn-waiting"
            for severity, field, _ in lint_frontmatter_fields({"state": "waiting", **orphan})
        )
    assert not any(
        severity in {"warn-unread", "warn-waiting"}
        for severity, _, _ in lint_frontmatter_fields({"state": "todo", "review_by": "2026-12-01"})
    )


def test_concurrent_timeout_change_never_applies_old_policy(tmp_path: Path) -> None:
    from gptodo.lifecycle import mutate_task

    tasks = tmp_path / "tasks"
    for policy in ("drop", "escalate", "default"):
        raw = {
            "kind": "pr",
            "ref": "o/r#1",
            "deadline": PAST,
            "on_timeout": policy,
            "reversible": True,
            "default": "old action",
        }
        path = _write(tasks, policy, gate=raw)

    def fetch(keys):
        for path in tasks.glob("*.md"):
            raw = dict(_meta(path)["gate"])
            raw.update(ref="o/r#2", deadline=FUTURE, default="new action")
            mutate_task(path, patch={"gate": raw})
        return {("o", "r", 1, "pr"): "OPEN"}

    results = sweep(tasks, apply=True, now=NOW, github_fetcher=fetch)
    assert len(results) == 3
    assert all(r.result == "error" and not r.applied for r in results)
    for path in tasks.glob("*.md"):
        meta = _meta(path)
        assert meta["state"] == "waiting"
        assert meta["gate"]["ref"] == "o/r#2"
        assert meta["gate"]["default"] == "new action"
        assert "escalated" not in meta["gate"]
        assert "Dropped by" not in path.read_text()


def test_drop_preserves_concurrent_body_only_edit(tmp_path: Path) -> None:
    from gptodo.lifecycle import mutate_task

    tasks = tmp_path / "tasks"
    path = _write(
        tasks, "d", gate={"kind": "pr", "ref": "o/r#1", "deadline": PAST, "on_timeout": "drop"}
    )

    def fetch(keys):
        mutate_task(path, changes=[("set_body", "", "Fresh human note")])
        return {("o", "r", 1, "pr"): "OPEN"}

    [result] = sweep(tasks, apply=True, now=NOW, github_fetcher=fetch)
    assert result.applied
    assert "Fresh human note" in path.read_text()
    assert "Dropped by" in path.read_text()


def test_triage_cli_is_report_only(tmp_path: Path, monkeypatch) -> None:
    tasks = tmp_path / "tasks"
    path = _write(tasks, "stale", gate={"kind": "time", "deadline": PAST})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("gptodo.cli.find_repo_root", lambda _: tmp_path)
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["triage", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)[0]["reason"] == "deadline-unevaluated"
    assert path.read_bytes() == before
    result = CliRunner().invoke(cli, ["triage"])
    assert result.exit_code == 0, result.output
    assert "report only" in result.output


def test_throttled_probe_cannot_drop_task_at_deadline(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    deadline = NOW + timedelta(seconds=10)
    path = _write(
        tasks,
        "e",
        gate={"kind": "event", "deadline": deadline.isoformat(), "on_timeout": "drop"},
        probe="exit 1",
    )
    sweep(tasks, now=NOW)
    [result] = sweep(tasks, apply=True, now=NOW + timedelta(minutes=1))
    assert result.result == "skipped"
    assert not result.applied
    assert _meta(path)["state"] == "waiting"
    [result] = sweep(tasks, apply=True, now=NOW + timedelta(minutes=16))
    assert result.result == "timeout"
    assert result.applied
    assert _meta(path)["state"] == "cancelled"


def test_archived_task_shows_original_sweep_receipt(tmp_path: Path) -> None:
    from gptodo.cli import _gate_receipt_line
    from gptodo.utils import load_tasks

    tasks = tmp_path / "tasks"
    path = _write(tasks, "archived", gate={"kind": "time", "deadline": PAST})
    sweep(tasks, now=NOW)
    archive = tasks / "archive" / "2026"
    archive.mkdir(parents=True)
    archived = archive / path.name
    path.rename(archived)
    [task] = load_tasks(archive)
    assert "resolved" in (_gate_receipt_line(task) or "")


def test_named_store_archive_uses_its_own_receipt(tmp_path: Path, monkeypatch) -> None:
    from gptodo.cli import _gate_receipt_line
    from gptodo.utils import load_tasks

    tasks = tmp_path / "agent" / "work"
    path = _write(tasks, "named", gate={"kind": "time", "deadline": PAST})
    sweep(tasks, now=NOW)
    archive = tasks / "archive"
    archive.mkdir()
    path.rename(archive / path.name)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"agent={tasks}")
    [task] = load_tasks(archive)
    assert "resolved" in (_gate_receipt_line(task) or "")


def test_unknown_remote_state_never_applies_timeout_policy(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    for policy in ("drop", "default", "escalate"):
        _write(
            tasks,
            policy,
            gate={
                "kind": "pr",
                "ref": "o/r#1",
                "deadline": PAST,
                "on_timeout": policy,
                "reversible": True,
                "default": "proceed",
            },
        )
    results = sweep(tasks, apply=True, now=NOW, github_fetcher=lambda _: {})
    assert len(results) == 3
    assert all(r.result == "error" and not r.applied and r.action is None for r in results)
    assert all(_meta(path)["state"] == "waiting" for path in tasks.glob("*.md"))


def test_uncheckable_event_never_applies_timeout_policy(tmp_path: Path, monkeypatch) -> None:
    tasks = tmp_path / "tasks"
    path = _write(
        tasks,
        "no-probe",
        gate={"kind": "event", "deadline": PAST, "on_timeout": "drop"},
        probe="true",
    )
    monkeypatch.setattr("gptodo.gate_sweep.resolve_watch", lambda *args: None)
    [result] = sweep(tasks, apply=True, now=NOW)
    assert result.result == "uncheckable"
    assert not result.applied
    assert _meta(path)["state"] == "waiting"


def test_pr_gate_pointing_at_issue_stays_waiting(tmp_path: Path) -> None:
    """End-to-end: the real GraphQL path rejects a type mismatch, not just fetch."""
    tasks = tmp_path / "tasks"
    path = _write(tasks, "wrong-type", gate={"kind": "pr", "ref": "o/r#1"})
    payload = {
        "data": {
            "r0": {"issueOrPullRequest": {"__typename": "Issue", "state": "CLOSED"}},
        }
    }

    def runner(*args: Any, **kwargs: Any):
        return subprocess.CompletedProcess(args[0], 0, json.dumps(payload), "")

    [result] = sweep(
        tasks,
        apply=True,
        now=NOW,
        github_fetcher=lambda keys: fetch_github_states(keys, runner=runner),
    )
    assert result.result == "error"
    assert not result.applied
    assert _meta(path)["state"] == "waiting"


def test_gate_sweep_imports_without_fcntl() -> None:
    """``import fcntl`` is POSIX-only; the module must import on Windows."""
    import os
    import sys

    import gptodo

    src_dir = Path(gptodo.__file__).resolve().parents[1]
    # Pre-load the dependencies that still import fcntl themselves, then block
    # fcntl and import gate_sweep: its own guard must catch the ImportError.
    code = (
        "import sys, types\n"
        "stub = types.ModuleType('fcntl')\n"
        "stub.LOCK_EX, stub.LOCK_UN = 2, 8\n"
        "stub.flock = lambda *a, **k: None\n"
        "sys.modules['fcntl'] = stub\n"
        "import gptodo.lifecycle, gptodo.gate_watch, gptodo.utils\n"
        "del sys.modules['fcntl']\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'fcntl':\n"
        "            raise ImportError('blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Block())\n"
        "import gptodo.gate_sweep as gs\n"
        "assert gs._HAVE_FLOCK is False, gs._HAVE_FLOCK\n"
        "with gs._locked(__import__('pathlib').Path('scratch-lock')):\n"
        "    pass\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(src_dir), env.get("PYTHONPATH", "")] if env.get("PYTHONPATH") else [str(src_dir)]
    )
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=tmp, env=env, capture_output=True, text=True
        )
    assert proc.returncode == 0, proc.stderr


def test_long_prose_wait_does_not_abort_sweep_receipts(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "a-prose", waiting_for="time_gate: " + "later " * 100)
    _write(tasks, "z-time", gate={"kind": "time", "deadline": PAST})
    receipts = sweep(tasks, now=NOW)
    by_task = {r.task: r for r in receipts}
    assert by_task["a-prose"].result == "uncheckable"
    assert by_task["z-time"].result == "resolved"
    assert set(load_receipts(receipts_path(tasks))) == {"a-prose", "z-time"}


def test_prose_waiting_for_warning_matches_sweep_uncheckable(tmp_path: Path) -> None:
    """The lint warning and the sweep agree on what is checkable."""
    from gptodo.utils import lint_frontmatter_fields

    tasks = tmp_path / "tasks"
    _write(tasks, "dep", state="todo")
    _write(tasks, "prose", waiting_for="maintainer reply")
    _write(tasks, "slug", waiting_for="dep")
    results = {r.task: r for r in sweep(tasks, now=NOW, write_receipts=False)}
    assert results["prose"].result == "uncheckable"
    assert results["slug"].result == "waiting"
    _write(tasks, "one-word", waiting_for="maintainer")
    results = {r.task: r for r in sweep(tasks, now=NOW, write_receipts=False)}
    assert results["one-word"].result == "uncheckable"

    def exists(task_id: str) -> bool:
        return (tasks / f"{task_id}.md").is_file()

    def warns(waiting_for: str) -> bool:
        findings = lint_frontmatter_fields(
            {"state": "waiting", "waiting_for": waiting_for}, task_exists=exists
        )
        return any(sev == "warn-waiting" for sev, _, _ in findings)

    assert warns("maintainer reply")
    # A one-word prose wait is id-shaped but names no task: the sweep cannot
    # check it, so the lint must not accept it when it can see the task tree.
    assert warns("maintainer")
    assert not warns("dep")


def test_value_field_is_known_to_lint(tmp_path: Path) -> None:
    """``value:`` is a schema field: lint must not tell users to delete it."""
    from gptodo.utils import KNOWN_FRONTMATTER_FIELDS, lint_frontmatter_fields

    assert "value" in KNOWN_FRONTMATTER_FIELDS
    findings = lint_frontmatter_fields(
        {"state": "todo", "value": {"kind": "revenue", "note": "renewal"}}
    )
    assert findings == []


def test_ungated_interval_throttles_only_report_only_probes(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    legacy, event = tmp_path / "legacy", tmp_path / "event"
    _write(tasks, "legacy", probe=f"echo x >> {legacy}; exit 1")
    _write(
        tasks,
        "event",
        gate={"kind": "event", "deadline": FUTURE},
        probe=f"echo x >> {event}; exit 1",
    )
    hourly = timedelta(hours=1)
    first = {r.task: r for r in sweep(tasks, now=NOW, ungated_interval=hourly)}
    assert first["legacy"].next_eligible == (NOW + hourly).isoformat()
    assert first["event"].next_eligible == (NOW + timedelta(minutes=15)).isoformat()
    later = {
        r.task: r for r in sweep(tasks, now=NOW + timedelta(minutes=16), ungated_interval=hourly)
    }
    assert later["legacy"].result == "skipped"
    assert later["event"].result == "waiting"
    assert legacy.read_text().count("x") == 1
    assert event.read_text().count("x") == 2


def test_sweep_cli_passes_ungated_interval(tmp_path: Path, monkeypatch) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "legacy", probe="exit 1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("gptodo.cli.find_repo_root", lambda _: tmp_path)
    result = CliRunner().invoke(cli, ["gate", "sweep", "--ungated-interval", "2h", "--json"])
    assert result.exit_code == 0, result.output
    [receipt] = json.loads(result.output)
    checked = datetime.fromisoformat(receipt["last_checked"])
    # Both stamps are truncated to whole seconds, so a second boundary between
    # them can shave one second off the difference.
    assert datetime.fromisoformat(receipt["next_eligible"]) - checked in (
        timedelta(hours=2),
        timedelta(hours=2) - timedelta(seconds=1),
    )


def test_gate_added_after_ungated_probe_is_not_held_by_long_interval(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    marker = tmp_path / "count"
    path = _write(tasks, "t", probe=f"echo x >> {marker}; exit 1")
    sweep(tasks, now=NOW, ungated_interval=timedelta(days=1))
    post = frontmatter.load(path)
    post.metadata["gate"] = {"kind": "event", "deadline": FUTURE}
    path.write_text(frontmatter.dumps(post))
    [r] = sweep(tasks, now=NOW + timedelta(minutes=16), ungated_interval=timedelta(days=1))
    assert r.result == "waiting", r
    assert marker.read_text().count("x") == 2


def test_gated_receipt_keeps_its_longer_next_eligible_across_callers(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    marker = tmp_path / "count"
    _write(
        tasks,
        "t",
        gate={"kind": "event", "deadline": FUTURE},
        probe=f"echo x >> {marker}; exit 1",
    )
    sweep(tasks, now=NOW, event_interval=timedelta(hours=1))
    [r] = sweep(tasks, now=NOW + timedelta(minutes=20))  # default 15m caller
    assert r.result == "skipped", r
    assert marker.read_text().count("x") == 1


def test_sweep_cli_rejects_empty_ungated_interval(tmp_path: Path, monkeypatch) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "legacy", probe="exit 1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("gptodo.cli.find_repo_root", lambda _: tmp_path)
    result = CliRunner().invoke(cli, ["gate", "sweep", "--ungated-interval", "", "--json"])
    assert result.exit_code != 0
    assert "invalid duration" in result.output


def test_sweep_cli_rejects_overflowing_ungated_interval(tmp_path: Path, monkeypatch) -> None:
    """``9999999d`` is a valid timedelta but ``now + interval`` overflows datetime."""
    tasks = tmp_path / "tasks"
    _write(tasks, "legacy", probe="exit 1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("gptodo.cli.find_repo_root", lambda _: tmp_path)
    result = CliRunner().invoke(cli, ["gate", "sweep", "--ungated-interval", "9999999d", "--json"])
    assert result.exit_code != 0
    assert "too large" in result.output
    assert not isinstance(result.exception, OverflowError)


def test_sweep_rejects_overflowing_intervals_at_the_library_boundary(tmp_path: Path) -> None:
    """The CLI bound is not enough: ``sweep()`` callers pass timedeltas directly."""
    tasks = tmp_path / "tasks"
    _write(tasks, "legacy", probe="exit 1")
    huge = timedelta(days=9999999)  # valid timedelta; now + interval overflows
    with pytest.raises(ValueError, match="ungated_interval"):
        sweep(tasks, now=NOW, ungated_interval=huge)
    with pytest.raises(ValueError, match="event_interval"):
        sweep(tasks, now=NOW, event_interval=huge)
    with pytest.raises(ValueError, match="event_interval"):
        sweep(tasks, now=NOW, event_interval=timedelta(seconds=-1))
    # Zero keeps its old meaning of "no throttle".
    [r] = sweep(tasks, now=NOW, event_interval=timedelta(0))
    assert r.result == "waiting", r


def test_ungated_receipt_carries_a_structured_flag(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "legacy", probe="exit 1")
    sweep(tasks, now=NOW)
    [receipt] = load_receipts(receipts_path(tasks)).values()
    assert receipt["ungated"] is True


def test_legacy_ungated_receipt_without_flag_still_caps_gated_probe(tmp_path: Path) -> None:
    """Receipts written before the flag exist only with the note in ``detail``."""
    tasks = tmp_path / "tasks"
    marker = tmp_path / "count"
    path = _write(tasks, "t", probe=f"echo x >> {marker}; exit 1")
    store = receipts_path(tasks)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps(
            {
                "t": {
                    "last_checked": NOW.isoformat(),
                    "result": "resolved",
                    "source": "probe",
                    "detail": "probe exited 0 (no gate: report only)",
                    "next_eligible": (NOW + timedelta(days=1)).isoformat(),
                    "action": None,
                    "applied": False,
                }
            }
        )
    )
    post = frontmatter.load(path)
    post.metadata["gate"] = {"kind": "event", "deadline": FUTURE}
    path.write_text(frontmatter.dumps(post))
    [r] = sweep(tasks, now=NOW + timedelta(minutes=16), ungated_interval=timedelta(days=1))
    assert r.result == "waiting", r
    assert marker.read_text().count("x") == 1


def test_ungated_receipt_without_last_checked_keeps_stored_schedule(tmp_path: Path) -> None:
    """No timestamp means no cap; a hand-edited receipt's schedule stands."""
    tasks = tmp_path / "tasks"
    marker = tmp_path / "count"
    path = _write(tasks, "t", probe=f"echo x >> {marker}; exit 1")
    store = receipts_path(tasks)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps(
            {
                "t": {
                    "result": "resolved",
                    "source": "probe",
                    "detail": "probe exited 0 (no gate: report only)",
                    "ungated": True,
                    "next_eligible": (NOW + timedelta(days=1)).isoformat(),
                }
            }
        )
    )
    post = frontmatter.load(path)
    post.metadata["gate"] = {"kind": "event", "deadline": FUTURE}
    path.write_text(frontmatter.dumps(post))
    [r] = sweep(tasks, now=NOW + timedelta(minutes=16))
    assert r.result == "skipped", r
    assert not marker.exists()


def test_force_ignores_the_ungated_interval_too(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    marker = tmp_path / "count"
    _write(tasks, "legacy", probe=f"echo x >> {marker}; exit 1")
    sweep(tasks, now=NOW, ungated_interval=timedelta(hours=1))
    later = NOW + timedelta(minutes=1)
    [r] = sweep(tasks, now=later, ungated_interval=timedelta(hours=1), force=True)
    assert r.result == "waiting", r
    assert marker.read_text().count("x") == 2
    # The forced probe recomputed the throttle from the new ``now``.
    assert r.next_eligible == (later + timedelta(hours=1)).isoformat()


def test_near_max_receipt_timestamp_does_not_abort_sweep(tmp_path: Path) -> None:
    """A near-max ``last_checked`` in an ungated receipt must not overflow ``last + cap``."""
    tasks = tmp_path / "tasks"
    _write(tasks, "a-corrupt", gate={"kind": "event", "deadline": FUTURE}, probe="exit 1")
    _write(tasks, "b-valid", gate={"kind": "event", "deadline": FUTURE}, probe="exit 1")
    store = receipts_path(tasks)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps(
            {
                "a-corrupt": {
                    "last_checked": "9999-12-31T23:59:00+00:00",
                    "next_eligible": "9999-12-31T23:59:59+00:00",
                    "ungated": True,
                    "source": "probe",
                    "result": "waiting",
                }
            }
        )
    )

    results = sweep(tasks, now=NOW)
    by_task = {r.task: r for r in results}
    assert set(by_task) == {"a-corrupt", "b-valid"}
    assert by_task["a-corrupt"].result == "skipped"
    assert by_task["b-valid"].result == "waiting"

    saved = load_receipts(store)
    assert set(saved) == {"a-corrupt", "b-valid"}
    assert saved["a-corrupt"]["result"] == "waiting"
    assert saved["b-valid"]["result"] == "waiting"


@pytest.mark.parametrize("field", ["next_eligible", "last_checked"])
@pytest.mark.parametrize("value", ["9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"])
def test_receipt_timestamp_past_the_utc_range_does_not_abort_sweep(
    tmp_path: Path, field: str, value: str
) -> None:
    """A stored offset can push a receipt timestamp out of datetime's range in UTC."""
    tasks = tmp_path / "tasks"
    _write(tasks, "a-corrupt", gate={"kind": "event", "deadline": FUTURE}, probe="exit 1")
    _write(tasks, "b-valid", gate={"kind": "event", "deadline": FUTURE}, probe="exit 1")
    store = receipts_path(tasks)
    store.parent.mkdir(parents=True, exist_ok=True)
    prior = {
        "last_checked": NOW.isoformat(),
        "next_eligible": FUTURE,
        "ungated": False,
        "source": "probe",
        "result": "waiting",
    }
    store.write_text(json.dumps({"a-corrupt": {**prior, field: value}}))

    by_task = {r.task: r.result for r in sweep(tasks, now=NOW)}
    assert set(by_task) == {"a-corrupt", "b-valid"}
    assert by_task["b-valid"] == "waiting"


@pytest.mark.parametrize("kind", ["event", "time"])
@pytest.mark.parametrize("value", ["9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"])
def test_deadline_past_the_utc_range_does_not_abort_sweep(
    tmp_path: Path, kind: str, value: str
) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "a-odd", gate={"kind": kind, "deadline": value})
    _write(tasks, "b-valid", gate={"kind": "event", "deadline": FUTURE}, probe="exit 1")
    by_task = {r.task: r.result for r in sweep(tasks, now=NOW)}
    assert set(by_task) == {"a-odd", "b-valid"}
    assert by_task["b-valid"] == "waiting"
    # ``triage`` reports on the same deadlines.
    triaged = CliRunner().invoke(cli, ["triage"], env={"GPTODO_TASKS_DIR": str(tasks)})
    assert triaged.exit_code == 0, triaged.exception


@pytest.mark.parametrize("args", [["show", "t"], ["explain", "t"], ["check-waiting"]])
def test_receipt_display_keeps_markup_in_probe_text(
    tmp_path: Path, monkeypatch, args: list[str]
) -> None:
    """Probe text is data: ``[/]`` must not crash Rich and ``[a-z]`` must not vanish."""
    (tmp_path / ".git").mkdir()
    tasks = tmp_path / "tasks"
    _write(tasks, "t", gate={"kind": "event", "deadline": FUTURE}, probe="ls [/]x[a-z]; false")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "400")
    sweep(tasks, now=NOW)

    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.exception
    assert "ls [/]x[a-z]; false" in result.output


@pytest.mark.parametrize(
    ("args", "meta"),
    [
        (["show", "t"], {"success_criterion": "ls [/]x[a-z]"}),
        (["show", "t"], {"tags": ["ls [/]x[a-z]"]}),
        (["show", "t"], {"requires": ["ls [/]x[a-z]"]}),
        (["show", "t"], {"gate": {"kind": "event", "ref": "ls [/]x[a-z]", "deadline": FUTURE}}),
        (["explain", "t"], {"waiting_for": "ls [/]x[a-z]"}),
        (["check-waiting"], {"waiting_for": {"type": "ls [/]x[a-z]", "ref": "o/r#1"}}),
    ],
)
def test_task_metadata_display_keeps_markup(
    tmp_path: Path, monkeypatch, args: list[str], meta: dict[str, Any]
) -> None:
    (tmp_path / ".git").mkdir()
    _write(tmp_path / "tasks", "t", **meta)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "400")

    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.exception
    # ``show`` also prints the raw body, so look at the metadata part only.
    assert "ls [/]x[a-z]" in result.output.split("Content:")[0]


@pytest.mark.parametrize(
    "args",
    [["status"], ["status", "--compact"], ["status", "--issues"], ["list"], ["check"]]
    + [["lint"], ["tags"], ["effective", "odd-task"], ["plan", "odd-task"]]
    + [["show", "odd-task"], ["explain", "odd-task"]],
    ids=" ".join,
)
def test_one_task_with_markup_does_not_break_store_commands(
    tmp_path: Path, monkeypatch, args: list[str]
) -> None:
    """``[/]`` in one task file must not take down every store-wide command."""
    (tmp_path / ".git").mkdir()
    _write(tmp_path / "tasks", "ok", state="todo")
    _write(
        tmp_path / "tasks",
        "odd-task",
        state="st[/]x",
        priority="pr[/]x",
        tags=["tag[/]x"],
        requires=["req[/]x"],
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "400")

    result = CliRunner().invoke(cli, args)
    # check and lint exit 1 because they report the invalid task.
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert "[/]x" in result.output.split("Content:")[0]


def test_edit_reports_a_change_to_a_value_with_markup(tmp_path: Path, monkeypatch) -> None:
    """The file is already written here, so a crash would report a landed edit as failed."""
    (tmp_path / ".git").mkdir()
    path = _write(tmp_path / "tasks", "t", success_criterion="ls [/]x")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "t", "--set", "success_criterion", "ls [a-z]"])
    assert result.exit_code == 0, result.exception
    assert "ls [/]x -> ls [a-z]" in result.output
    assert _meta(path)["success_criterion"] == "ls [a-z]"


def test_edit_can_repair_a_state_with_markup(tmp_path: Path, monkeypatch) -> None:
    """edit is how such a task gets fixed, so it must explain the refusal and accept --force."""
    (tmp_path / ".git").mkdir()
    path = _write(tmp_path / "tasks", "t", state="st[/]x")
    monkeypatch.chdir(tmp_path)

    refused = CliRunner().invoke(cli, ["edit", "t", "--set", "state", "todo"])
    assert isinstance(refused.exception, SystemExit), refused.exception
    assert "st[/]x → todo. Terminal states are sticky" in refused.output

    forced = CliRunner().invoke(cli, ["edit", "t", "--set", "state", "todo", "--force"])
    assert forced.exit_code == 0, forced.exception
    assert _meta(path)["state"] == "todo"


@pytest.mark.parametrize(
    ("tracking", "issue_state"),
    [("ref[/]x", "OPEN"), ("o/r#1", "OPEN"), ("o/r#1", "CLOSED")],
    ids=["bad-ref", "open-issue", "out-of-sync"],
)
def test_sync_table_keeps_markup_from_task_files(
    tmp_path: Path, monkeypatch, tracking: str, issue_state: str
) -> None:
    (tmp_path / ".git").mkdir()
    _write(tmp_path / "tasks", "t", state="st[/]x", tracking=tracking, waiting_since="on[/]x")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.setattr("gptodo.cli.fetch_github_issue_state", lambda *a, **k: issue_state)
    monkeypatch.setattr("gptodo.cli.fetch_github_issue_details", lambda *a, **k: {})

    result = CliRunner().invoke(cli, ["sync"])
    assert result.exit_code == 0, result.exception
    assert tracking in result.output
    assert "st[/]x" in result.output
    if tracking == "o/r#1":
        assert "since on[/]x" in result.output
    if issue_state == "CLOSED":
        assert "expected: done" in result.output


@pytest.mark.parametrize(
    "args",
    [["ready"], ["next"], ["ready", "--state", "both"], ["stale", "--days", "1"], ["plan", "dep"]],
    ids=" ".join,
)
def test_markup_in_a_workable_tasks_priority_does_not_break_the_queue(
    tmp_path: Path, monkeypatch, args: list[str]
) -> None:
    (tmp_path / ".git").mkdir()
    _write(tmp_path / "tasks", "dep", state="active", priority="pr[/]x")
    _write(tmp_path / "tasks", "user", state="active", priority="pr[/]x", requires=["dep"])
    for path in (tmp_path / "tasks").iterdir():
        os.utime(path, (0, 0))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "400")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.exception
    assert "pr[/]x" in result.output.split("Content:")[0]


@pytest.mark.parametrize("command", ["effective", "show", "plan"])
@pytest.mark.parametrize("meta", [{"state": None}, {"state": 5}, {"priority": 3}], ids=str)
def test_non_string_state_or_priority_still_displays(
    tmp_path: Path, monkeypatch, command: str, meta: dict[str, Any]
) -> None:
    (tmp_path / ".git").mkdir()
    _write(tmp_path / "tasks", "odd-task", **{"state": "todo", **meta})
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, [command, "odd-task"])
    assert result.exit_code == 0, result.exception
    assert "not found" not in result.output.lower()


@pytest.mark.parametrize("apply_fails", [False, True], ids=["dry-run", "failed-apply"])
def test_unapplied_release_does_not_throttle_the_next_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, apply_fails: bool
) -> None:
    """gptme/gptme-contrib#3759."""
    tasks = tmp_path / "tasks"
    path = _write(tasks, "t", gate={"kind": "event", "deadline": FUTURE}, probe="true")
    with monkeypatch.context() as patch:
        if apply_fails:

            def stale(*args: Any, **kwargs: Any) -> None:
                raise gate_sweep.StaleTaskError("edited during probe")

            patch.setattr(gate_sweep, "_apply", stale)
        sweep(tasks, apply=apply_fails, now=NOW)

    [r] = sweep(tasks, apply=True, now=NOW + timedelta(minutes=1))
    assert r.applied
    assert _meta(path)["state"] == "todo"


def test_dry_run_sweeps_stay_throttled_and_apply_acts(tmp_path: Path) -> None:
    """Report-only sweeps keep the probe throttle; the next --apply bypasses it."""
    marker = tmp_path / "probe-runs"
    tasks = tmp_path / "tasks"
    path = _write(
        tasks, "t", gate={"kind": "event", "deadline": FUTURE}, probe=f"echo x >> {marker}"
    )

    [first] = sweep(tasks, apply=False, now=NOW)
    assert first.action == "release" and not first.applied
    for minutes in (1, 2):
        [r] = sweep(tasks, apply=False, now=NOW + timedelta(minutes=minutes))
        assert r.result == "skipped"
    assert len(marker.read_text().splitlines()) == 1

    [r] = sweep(tasks, apply=True, now=NOW + timedelta(minutes=3))
    assert r.applied
    assert _meta(path)["state"] == "todo"


@pytest.mark.parametrize("url_state", ["CLOSED", "OPEN"])
def test_timeout_default_checks_url_dependencies_as_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url_state: str
) -> None:
    """gptme/gptme-contrib#3760."""
    monkeypatch.setattr(gate_watch, "fetch_url_state", lambda url: {"state": url_state})
    tasks = tmp_path / "tasks"
    _write(tasks, "prereq", state="done")
    url = "https://github.com/o/r/issues/5"
    path = _write(tasks, "d", gate=_decision(), depends=["prereq", url])

    [r] = sweep(tasks, apply=True, now=NOW)

    if url_state == "CLOSED":
        assert r.action == "default" and r.applied
    else:
        assert r.action is None and f"waiting on URL(s): {url}=OPEN" in r.detail
        assert _meta(path)["state"] == "waiting"


def test_timeout_default_url_lookup_is_throttled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups: list[str] = []

    def still_open(url: str) -> dict[str, str]:
        lookups.append(url)
        return {"state": "OPEN"}

    monkeypatch.setattr(gate_watch, "fetch_url_state", still_open)
    tasks = tmp_path / "tasks"
    _write(tasks, "d", gate=_decision(), depends=["https://github.com/o/r/issues/5"])

    for minutes in (0, 5, 10):
        [r] = sweep(tasks, apply=True, now=NOW + timedelta(minutes=minutes))
        assert r.result == "timeout" and r.action is None and "default held" in r.detail
    assert len(lookups) == 1

    sweep(tasks, apply=True, now=NOW + timedelta(minutes=16))
    assert len(lookups) == 2


def test_timeout_default_hold_on_task_dep_keeps_the_probe_throttle(tmp_path: Path) -> None:
    """A held default on a local task dependency must not re-run the probe every sweep."""
    marker = tmp_path / "probe-runs"
    tasks = tmp_path / "tasks"
    _write(tasks, "prereq", state="active")
    _write(
        tasks,
        "d",
        gate=_decision(kind="event"),
        probe=f"echo x >> {marker}; exit 1",
        depends=["prereq"],
    )

    for minutes in (0, 1, 2, 3):
        sweep(tasks, apply=True, now=NOW + timedelta(minutes=minutes))
    assert len(marker.read_text().splitlines()) == 1


def test_apply_after_a_planned_default_ignores_the_probe_throttle_for_url_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry-run planned the default; the next --apply must look the URLs up, not skip them."""
    monkeypatch.setattr(gate_watch, "fetch_url_state", lambda url: {"state": "CLOSED"})
    tasks = tmp_path / "tasks"
    path = _write(
        tasks,
        "d",
        gate=_decision(kind="event"),
        probe="exit 1",
        depends=["https://github.com/o/r/issues/5"],
    )

    [planned] = sweep(tasks, apply=False, now=NOW)
    assert planned.action == "default" and not planned.applied

    [r] = sweep(tasks, apply=True, now=NOW + timedelta(minutes=1))
    assert r.action == "default" and r.applied
    assert _meta(path)["state"] == "todo"
