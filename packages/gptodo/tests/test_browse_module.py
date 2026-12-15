"""Direct tests for gptodo.browse, independent of the click commands."""

from datetime import datetime
from pathlib import Path

import click
import pytest

from gptodo.browse import (
    BROWSE_DEFAULT_STATES,
    filter_browse_tasks,
    normalize_browse_state,
)
from gptodo.utils import SubtaskCount, TaskInfo


def _task(name: str, state: str | None, project: str | None = None) -> TaskInfo:
    metadata: dict = {"state": state} if state else {}
    if project:
        metadata["project"] = project
    now = datetime.now()
    return TaskInfo(
        path=Path(f"/tmp/{name}.md"),
        name=name,
        state=state,
        priority=None,
        created=now,
        modified=now,
        requires=[],
        tags=[],
        depends=[],
        related=[],
        parent=None,
        discovered_from=[],
        subtasks=SubtaskCount(0, 0),
        issues=[],
        metadata=metadata,
    )


STATES = ["backlog", "someday", "draft", "todo", "active", "waiting", "ready_for_review", "done"]


def _names(tasks: list[TaskInfo]) -> list[str]:
    return [t.name for t in tasks]


class TestNormalizeBrowseState:
    def test_none_passes_through(self):
        assert normalize_browse_state(None) is None

    def test_hyphenated_alias(self):
        assert normalize_browse_state("ready-for-review") == "ready_for_review"

    def test_invalid_state_raises_bad_parameter(self):
        with pytest.raises(click.BadParameter, match="invalid state 'bogus'"):
            normalize_browse_state("bogus")


class TestFilterBrowseTasks:
    @pytest.fixture
    def tasks(self) -> list[TaskInfo]:
        return [_task(s, s, project="p" if s in ("todo", "done") else None) for s in STATES]

    def test_default_keeps_open_states_only(self, tasks):
        assert _names(filter_browse_tasks(tasks)) == [
            s for s in STATES if s in BROWSE_DEFAULT_STATES
        ]

    def test_show_all_keeps_everything(self, tasks):
        assert _names(filter_browse_tasks(tasks, show_all=True)) == STATES

    def test_state_filter_overrides_default_set(self, tasks):
        assert _names(filter_browse_tasks(tasks, state="someday")) == ["someday"]

    def test_project_filter_combines_with_default_states(self, tasks):
        assert _names(filter_browse_tasks(tasks, project="p")) == ["todo"]

    def test_project_filter_with_show_all(self, tasks):
        assert _names(filter_browse_tasks(tasks, project="p", show_all=True)) == ["todo", "done"]
