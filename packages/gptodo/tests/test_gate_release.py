"""A typed ``gate:`` ends with the waiting spell it was written for."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from gptodo.frontmatter_compat import frontmatter
from gptodo.gate_sweep import sweep
from gptodo.lifecycle import mutate_task

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
PAST = (NOW - timedelta(days=1)).isoformat()


def _write(tasks: Path, name: str, **meta: Any) -> Path:
    tasks.mkdir()
    path = tasks / f"{name}.md"
    meta = {"state": "waiting", "created": "2026-12-01", **meta}
    path.write_text(frontmatter.dumps(frontmatter.Post(f"# {name}\n", **meta)))
    return path


def _meta(path: Path) -> dict[str, Any]:
    return frontmatter.load(path).metadata


@pytest.mark.parametrize("released_by", ["sweep", "edit"])
def test_reparked_task_does_not_rerun_the_old_gate(tmp_path: Path, released_by: str) -> None:
    """A gate ends with its waiting spell, so a later park is not dropped by it (#3761)."""
    tasks = tmp_path / "tasks"
    on_timeout = "default" if released_by == "sweep" else "drop"
    gate = {
        "kind": "decision",
        "actor": "erik",
        "question": "q",
        "default": "go",
        "deadline": PAST,
        "on_timeout": on_timeout,
        "reversible": True,
    }
    path = _write(tasks, "t", waiting_for="erik", gate=gate)
    if released_by == "sweep":
        sweep(tasks, apply=True, now=NOW)
        assert _meta(path)["next_action"] == "Gate timed out; apply default: go"
    else:
        mutate_task(path, [("set", "state", "todo")])
    assert _meta(path)["state"] == "todo"
    assert "gate" not in _meta(path)

    mutate_task(path, [("set", "state", "waiting"), ("set", "waiting_for", "something else")])
    sweep(tasks, apply=True, now=NOW + timedelta(days=2))

    assert _meta(path)["state"] == "waiting"
    assert _meta(path)["waiting_for"] == "something else"


def test_gate_set_in_the_releasing_edit_is_kept(tmp_path: Path) -> None:
    gate = {"kind": "pr", "ref": "o/r#1"}
    path = _write(tmp_path / "tasks", "t", waiting_for="x")
    mutate_task(path, [("set", "state", "todo"), ("set", "gate", gate)])
    assert _meta(path)["gate"] == gate
