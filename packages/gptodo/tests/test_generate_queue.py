"""Tests for generate_queue dependency filtering and unblocking power."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.generate_queue import QueueGenerator, Task, generate_queue


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Create a workspace with task files for testing."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()
    return tmp_path


def write_task(tasks_dir: Path, name: str, **metadata: object) -> None:
    """Write a task file with frontmatter."""
    lines = ["---"]
    for key, value in metadata.items():
        if isinstance(value, list):
            lines.append(f"{key}:")
            for item in value:
                lines.append(f"  - {item}")
        else:
            lines.append(f"{key}: {value}")
    lines.append("---")
    lines.append(f"# {name}")
    (tasks_dir / f"{name}.md").write_text("\n".join(lines))


def queued(workspace: Path) -> list[str]:
    return sorted(task.id for task in QueueGenerator(workspace).get_file_tasks())


class TestFileTasks:
    """The queue offers what `gptodo ready` offers, limited to high and urgent."""

    @pytest.mark.parametrize("state", ["backlog", "new", "todo", "active"])
    def test_selectable_states_are_queued(self, workspace: Path, state: str) -> None:
        write_task(workspace / "tasks", "task-a", state=state, priority="high")
        assert queued(workspace) == ["task-a"]

    @pytest.mark.parametrize("state", ["done", "cancelled", "someday", "draft", "waiting"])
    def test_other_states_are_not(self, workspace: Path, state: str) -> None:
        write_task(workspace / "tasks", "task-a", state=state, priority="high")
        assert queued(workspace) == []

    def test_recurring_task_is_queued_once_it_is_due(self, workspace: Path) -> None:
        for name, wait in (("due", "2020-01-01"), ("later", "2999-01-01")):
            write_task(
                workspace / "tasks", name, state="waiting", priority="high", recur="7d", wait=wait
            )
        assert queued(workspace) == ["due"]

    @pytest.mark.parametrize("field", ["requires", "depends"])
    @pytest.mark.parametrize(
        ("dep_state", "ready"), [("done", True), ("cancelled", True), ("active", False)]
    )
    def test_dependency_state_decides(
        self, workspace: Path, field: str, dep_state: str, ready: bool
    ) -> None:
        write_task(workspace / "tasks", "dep", state=dep_state, priority="medium")
        url = "https://github.com/org/repo/issues/1"  # unknown without a cache: not blocking
        write_task(
            workspace / "tasks", "task-a", state="active", priority="high", **{field: ["dep", url]}
        )
        assert queued(workspace) == (["task-a"] if ready else [])

    def test_archived_dependency_is_resolved(self, workspace: Path) -> None:
        archive_dir = workspace / "tasks" / "archive"
        archive_dir.mkdir()
        write_task(archive_dir, "dep", state="done", priority="medium")
        write_task(workspace / "tasks", "task-a", state="active", priority="high", requires=["dep"])
        assert queued(workspace) == ["task-a"]

    def test_waiting_for_blocks_an_active_task(self, workspace: Path) -> None:
        write_task(
            workspace / "tasks", "task-a", state="active", priority="high", waiting_for="Erik"
        )
        assert queued(workspace) == []


def test_a_file_that_moves_away_while_queueing_does_not_stop_the_queue(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_task(workspace / "tasks", "task-a", state="active", priority="high")
    gen = QueueGenerator(workspace)
    live = gen._load_live_tasks()
    (workspace / "tasks" / "task-a.md").unlink()
    monkeypatch.setattr(gen, "_load_live_tasks", lambda: live)
    assert [task.title for task in gen.get_file_tasks()] == ["task-a"]


def test_github_issues_are_asked_for_by_label(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old urgent issue counts, however many newer issues are open."""
    labels = {"priority:urgent": [1, 7], "priority:high": [9, 7]}

    def run(args: list[str]) -> str:
        if args[1] == "repo":
            return json.dumps({"nameWithOwner": "o/r"})
        numbers = labels[args[args.index("--label") + 1]]
        return json.dumps([{"number": n, "title": f"issue {n}", "assignees": []} for n in numbers])

    gen = QueueGenerator(workspace)
    monkeypatch.setattr(gen, "run_command", run)
    found = [(task.id, task.priority) for task in gen.get_github_issues()]
    assert found == [("issue-1", "urgent"), ("issue-7", "urgent"), ("issue-9", "high")]


class TestComputeUnblockingPower:
    def test_no_dependents(self, workspace: Path) -> None:
        """Tasks that nothing depends on should have 0 unblocking power."""
        write_task(workspace / "tasks", "task-a", state="active", priority="high")

        gen = QueueGenerator(workspace)
        tasks = [Task(id="task-a", title="A", priority="high", state="active", source="tasks")]
        gen.compute_unblocking_power(tasks)
        assert tasks[0].unblocking_power == 0

    def test_direct_dependent(self, workspace: Path) -> None:
        """Tasks with one direct dependent should have unblocking power 1."""
        write_task(workspace / "tasks", "task-a", state="active", priority="high")
        write_task(
            workspace / "tasks", "task-b", state="new", priority="medium", requires=["task-a"]
        )

        gen = QueueGenerator(workspace)
        tasks = [Task(id="task-a", title="A", priority="high", state="active", source="tasks")]
        gen.compute_unblocking_power(tasks)
        assert tasks[0].unblocking_power == 1

    def test_transitive_dependents(self, workspace: Path) -> None:
        """Transitive dependents should be counted."""
        write_task(workspace / "tasks", "task-a", state="active", priority="high")
        write_task(
            workspace / "tasks", "task-b", state="new", priority="medium", requires=["task-a"]
        )
        write_task(
            workspace / "tasks", "task-c", state="new", priority="medium", requires=["task-b"]
        )

        gen = QueueGenerator(workspace)
        tasks = [Task(id="task-a", title="A", priority="high", state="active", source="tasks")]
        gen.compute_unblocking_power(tasks)
        assert tasks[0].unblocking_power == 2

    def test_diamond_dependency_graph(self, workspace: Path) -> None:
        """Diamond graph: A→B→D and A→C→D. D should be counted once, not twice."""
        write_task(workspace / "tasks", "task-a", state="active", priority="high")
        write_task(
            workspace / "tasks", "task-b", state="new", priority="medium", requires=["task-a"]
        )
        write_task(
            workspace / "tasks", "task-c", state="new", priority="medium", requires=["task-a"]
        )
        write_task(
            workspace / "tasks",
            "task-d",
            state="new",
            priority="medium",
            requires=["task-b", "task-c"],
        )

        gen = QueueGenerator(workspace)
        tasks = [Task(id="task-a", title="A", priority="high", state="active", source="tasks")]
        gen.compute_unblocking_power(tasks)
        # B, C, D = 3 unique dependents (D counted once via visited set dedup)
        assert tasks[0].unblocking_power == 3

    def test_done_tasks_not_counted(self, workspace: Path) -> None:
        """Done tasks should not count as dependents."""
        write_task(workspace / "tasks", "task-a", state="active", priority="high")
        write_task(
            workspace / "tasks", "task-b", state="done", priority="medium", requires=["task-a"]
        )

        gen = QueueGenerator(workspace)
        tasks = [Task(id="task-a", title="A", priority="high", state="active", source="tasks")]
        gen.compute_unblocking_power(tasks)
        assert tasks[0].unblocking_power == 0

    def test_github_tasks_skipped(self, workspace: Path) -> None:
        """GitHub-sourced tasks should not have unblocking power computed."""
        gen = QueueGenerator(workspace)
        tasks = [Task(id="issue-1", title="GH", priority="high", state="active", source="github")]
        gen.compute_unblocking_power(tasks)
        assert tasks[0].unblocking_power == 0


class TestPriorityScoreWithUnblocking:
    def test_unblocking_boosts_priority(self) -> None:
        """Tasks with higher unblocking power should score higher."""
        task_a = Task(id="a", title="A", priority="medium", state="active", source="tasks")
        task_b = Task(id="b", title="B", priority="medium", state="active", source="tasks")
        task_a.unblocking_power = 3
        task_b.unblocking_power = 0

        assert task_a.priority_score() > task_b.priority_score()

    def test_unblocking_can_outrank_priority(self) -> None:
        """A medium-priority task unblocking 3 should outrank a high-priority task unblocking 0."""
        task_medium = Task(id="m", title="M", priority="medium", state="active", source="tasks")
        task_high = Task(id="h", title="H", priority="high", state="active", source="tasks")
        task_medium.unblocking_power = 3
        task_high.unblocking_power = 0

        # medium (2) + 3 = 5 > high (3) + 0 = 3
        assert task_medium.priority_score() > task_high.priority_score()


class TestClickCLI:
    def test_help(self) -> None:
        """generate-queue --help should show Click-formatted help."""
        runner = CliRunner()
        result = runner.invoke(generate_queue, ["--help"])
        assert result.exit_code == 0
        assert "Generate work queue" in result.output
        assert "--workspace" in result.output
        assert "--github-username" in result.output

    def test_generate_with_workspace(self, workspace: Path) -> None:
        """generate-queue should run with a valid workspace."""
        write_task(workspace / "tasks", "task-a", state="active", priority="high")

        runner = CliRunner()
        result = runner.invoke(generate_queue, ["--workspace", str(workspace)])
        assert result.exit_code == 0
        assert "Work queue generated" in result.output

        # Verify output file was created
        queue_file = workspace / "state" / "queue-generated.md"
        assert queue_file.exists()
        content = queue_file.read_text()
        assert "task-a" in content.lower() or "Work Queue" in content

    def test_generate_with_user_filter(self, workspace: Path) -> None:
        """generate-queue --user should filter tasks by assigned_to."""
        write_task(
            workspace / "tasks", "bob-task", state="active", priority="medium", assigned_to="bob"
        )
        write_task(
            workspace / "tasks", "erik-task", state="active", priority="medium", assigned_to="erik"
        )

        runner = CliRunner()
        result = runner.invoke(generate_queue, ["--workspace", str(workspace), "--user", "bob"])
        assert result.exit_code == 0

        queue_file = workspace / "state" / "queue-generated-bob.md"
        assert queue_file.exists()
        content = queue_file.read_text()
        assert "bob-task" in content
        assert "erik-task" not in content
