"""A waiting task is released exactly when nothing still blocks it.

Regressions for gptme/gptme-contrib#3762, #3766 and #3768.
"""

from pathlib import Path

import frontmatter
import pytest
from gptodo.unblock import auto_unblock_tasks
from gptodo.utils import load_tasks
from gptodo.waiting import clear_resolved_conditions

GATE = (
    "gate:\n  kind: decision\n  actor: erik\n  question: ship?\n  default: 'no'\n"
    "  deadline: 2027-01-01T00:00:00+00:00\n  on_timeout: escalate\n  reversible: false\n"
)
TIME = "waiting_for:\n  - type: time\n    ref: '2026-12-02T00:00:00Z'\n"


def _task(tasks: Path, name: str, state: str, extra: str = "") -> Path:
    path = tasks / f"{name}.md"
    path.write_text(f"---\nstate: {state}\ncreated: 2026-12-01\n{extra}---\n# {name}\n")
    return path


@pytest.fixture
def tasks(tmp_path: Path) -> Path:
    directory = tmp_path / "tasks"
    directory.mkdir()
    return directory


def _clear(path: Path) -> dict:
    assert clear_resolved_conditions(path, frontmatter.load(path).metadata["waiting_for"])
    return frontmatter.load(path).metadata


def test_dependency_completion_respects_typed_gate(tasks: Path) -> None:
    _task(tasks, "prereq", "done")
    gated = _task(tasks, "gated", "waiting", f"depends:\n  - prereq\n{GATE}")

    report = auto_unblock_tasks(["prereq"], load_tasks(tasks), tasks)

    assert frontmatter.load(gated).metadata["state"] == "waiting"
    assert not any("now ready" in action for _, action in report)


def test_clearing_the_last_condition_releases_the_task(tasks: Path) -> None:
    task = _task(tasks, "t", "waiting", f"{TIME}waiting_since: 2026-12-01\nwait_kind: external\n")

    metadata = _clear(task)

    assert metadata["state"] == "todo"
    assert not {"waiting_for", "waiting_since", "wait_kind"} & set(metadata)


@pytest.mark.parametrize(
    "blocker",
    ["probe: 'false'\n", "wait: 2099-01-01\n", GATE, "depends:\n  - open\n"],
    ids=["probe", "wait", "gate", "open-dependency"],
)
def test_clearing_conditions_keeps_a_still_blocked_task_waiting(tasks: Path, blocker: str) -> None:
    _task(tasks, "open", "active")
    task = _task(tasks, "t", "waiting", f"{TIME}{blocker}")

    metadata = _clear(task)

    assert metadata["state"] == "waiting"
    assert "waiting_for" not in metadata


def test_clearing_conditions_releases_when_dependencies_are_already_done(tasks: Path) -> None:
    (tasks / "archive").mkdir()
    _task(tasks / "archive", "old", "done")
    _task(tasks, "prereq", "cancelled")
    task = _task(tasks, "t", "waiting", f"{TIME}depends:\n  - prereq\n  - old\n")

    assert _clear(task)["state"] == "todo"


def test_string_list_entries_clear_as_task_dependencies(tasks: Path) -> None:
    _task(tasks, "dep-a", "done")
    _task(tasks, "dep-b", "active")
    task = _task(tasks, "b", "waiting", "waiting_for:\n  - dep-a\n  - dep-b\n")

    auto_unblock_tasks(["dep-a"], load_tasks(tasks), tasks)
    metadata = frontmatter.load(task).metadata
    assert metadata["state"] == "waiting"
    assert metadata["waiting_for"] == "dep-b"

    _task(tasks, "dep-b", "done")
    auto_unblock_tasks(["dep-b"], load_tasks(tasks), tasks)
    metadata = frontmatter.load(task).metadata
    assert metadata["state"] == "todo"
    assert "waiting_for" not in metadata


def test_clearing_conditions_releases_when_url_requirement_is_closed(
    tasks: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    url = "https://github.com/o/r/issues/1"
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks))
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "issue-cache.json").write_text(json.dumps({url: {"state": "CLOSED"}}))
    path = _task(tasks, "url-gated", "waiting", f"requires:\n  - {url}\n{TIME}")

    assert _clear(path)["state"] == "todo"


def test_clearing_conditions_keeps_waiting_when_url_requirement_is_not_cached(
    tasks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks))
    url = "https://github.com/o/r/issues/1"
    path = _task(tasks, "url-gated", "waiting", f"requires:\n  - {url}\n{TIME}")

    assert _clear(path)["state"] == "waiting"
