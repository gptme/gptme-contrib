"""Regression tests for authored wait floors through the full sweep caller."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gptodo.frontmatter_compat import frontmatter
from gptodo.gate_sweep import load_receipts, receipts_path, sweep

NOW = datetime(2026, 12, 15, 2, tzinfo=timezone.utc)


def _write(tasks: Path, name: str, **meta) -> Path:
    tasks.mkdir(parents=True, exist_ok=True)
    path = tasks / f"{name}.md"
    meta.setdefault("state", "waiting")
    path.write_text(frontmatter.dumps(frontmatter.Post("# Task\n", **meta)))
    return path


@pytest.fixture
def local_timezone(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("changing the process timezone requires tzset")
    original = os.environ.get("TZ")

    def set_timezone(zone: str) -> None:
        monkeypatch.setenv("TZ", zone)
        time.tzset()

    yield set_timezone
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    time.tzset()


@pytest.mark.parametrize(
    "zone,now",
    [("America/New_York", NOW), ("Asia/Tokyo", NOW - timedelta(hours=5))],
)
@pytest.mark.parametrize("wait", ["2026-12-14T23:00", "2026-12-15"])
@pytest.mark.parametrize("state", ["OPEN", "MERGED"])
def test_wait_floor_matches_local_queue_semantics(
    tmp_path: Path, local_timezone, zone: str, now: datetime, wait: str, state: str
) -> None:
    local_timezone(zone)
    tasks = tmp_path / "tasks"
    path = _write(
        tasks,
        "local",
        wait=wait,
        gate={
            "kind": "pr",
            "ref": "o/r#1",
            "deadline": "2026-12-01T00:00Z",
            "on_timeout": "drop",
        },
    )
    [result] = sweep(
        tasks, apply=True, now=now, github_fetcher=lambda keys: {k: state for k in keys}
    )
    floor = datetime.fromisoformat(wait).astimezone(timezone.utc)
    deferred = now < floor
    assert (result.source == "wait") == deferred
    assert result.applied is not deferred
    expected_state = "waiting" if deferred else "todo" if state == "MERGED" else "cancelled"
    assert frontmatter.load(path).metadata["state"] == expected_state
    if deferred:
        assert result.next_eligible == floor.isoformat()


@pytest.mark.parametrize("kind", ["event", "task", "ungated"])
@pytest.mark.parametrize("new_wait", [None, (NOW - timedelta(hours=1)).isoformat()])
def test_removing_or_advancing_floor_does_not_throttle_from_old_receipt(
    tmp_path: Path, kind: str, new_wait: str | None
) -> None:
    tasks = tmp_path / "tasks"
    marker = tmp_path / "ran"
    meta = {"wait": (NOW + timedelta(days=7)).isoformat()}
    if kind == "task":
        meta.update(gate={"kind": "task", "ref": "dependency"}, depends=["dependency"])
        _write(tasks, "dependency", state="done")
    else:
        meta["probe"] = f"touch {marker}"
        if kind == "event":
            meta["gate"] = {
                "kind": "event",
                "deadline": (NOW + timedelta(days=10)).isoformat(),
            }
    path = _write(tasks, "edited", **meta)
    [initial] = sweep(tasks, now=NOW)
    assert initial.source == "wait" and not marker.exists()
    assert load_receipts(receipts_path(tasks))["edited"]["next_eligible"] == meta["wait"]
    post = frontmatter.load(path)
    if new_wait is None:
        post.metadata.pop("wait")
    else:
        post.metadata["wait"] = new_wait
    path.write_text(frontmatter.dumps(post))
    [result] = sweep(tasks, apply=True, now=NOW + timedelta(hours=1))
    assert result.result == "resolved"
    assert load_receipts(receipts_path(tasks))["edited"]["source"] != "wait"
    if kind == "task":
        assert result.applied
    else:
        assert marker.exists()


def test_github_batch_excludes_deferred_pr_and_issue_refs(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    calls = []
    for kind in ("pr", "issue"):
        _write(
            tasks,
            kind,
            wait=(NOW + timedelta(days=7)).isoformat(),
            gate={"kind": kind, "ref": "o/r#1"},
        )
    _write(tasks, "ready", gate={"kind": "pr", "ref": "o/r#2"})
    sweep(tasks, now=NOW, github_fetcher=lambda keys: calls.append(keys) or {})
    assert calls == [[("o", "r", 2, "pr")]]


@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Tokyo"])
@pytest.mark.parametrize("wait", ["0001-01-01", "9999-12-31", "9999-12-31T23:59"])
def test_boundary_year_floor_does_not_abort_other_tasks(
    tmp_path: Path, local_timezone, zone: str, wait: str
) -> None:
    local_timezone(zone)
    tasks = tmp_path / "tasks"
    _write(tasks, "boundary", wait=wait, gate={"kind": "pr", "ref": "o/r#1"})
    ready = _write(tasks, "ready", gate={"kind": "pr", "ref": "o/r#2"})
    receipts = {
        r.task: r
        for r in sweep(
            tasks, apply=True, now=NOW, github_fetcher=lambda keys: {k: "MERGED" for k in keys}
        )
    }
    assert receipts["boundary"].applied == wait.startswith("0001")
    assert receipts["ready"].applied
    assert frontmatter.load(ready).metadata["state"] == "todo"
    assert set(load_receipts(receipts_path(tasks))) == {"boundary", "ready"}
