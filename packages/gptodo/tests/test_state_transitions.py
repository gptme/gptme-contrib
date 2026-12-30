"""Tests for state-transition legality enforcement in `gptodo edit`.

Gordon 2026-07-01 upstream fix: the autonomous loop drifted watch-* tasks
into `active` when they should have been `waiting`; when they were corrected
they should go `active → waiting`, not `active → todo`. This exercise
verifies:

  1. Legal transitions (e.g. todo → active) work silently.
  2. Terminal-state reopens (done/cancelled → anything) are BLOCKED without
     --force (terminal states are sticky by design).
  3. Non-terminal illegal transitions (e.g. draft → active) WARN by default
     but still succeed — real workflows use enough shortcuts that a hard
     block would break more than it fixes.
  4. GPTODO_STRICT_TRANSITIONS=1 promotes non-terminal illegal to BLOCK.
  5. --force bypasses both terminal-reopen block and strict-mode block.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import load_tasks


def _write(tasks_dir: Path, name: str, state: str) -> None:
    (tasks_dir / f"{name}.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-06-01T00:00:00+00:00\n---\n# {name}\n"
    )


def test_legal_transition_succeeds_silently(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "t", "todo")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "t", "--set", "state", "active"])

    assert result.exit_code == 0, result.output
    assert "illegal" not in result.output.lower()
    assert "warning" not in result.output.lower()
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "active"


def test_terminal_state_reopen_blocked_without_force(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "closed", "done")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "closed", "--set", "state", "active"])

    # Should refuse and leave state as done
    assert result.exit_code == 1, result.output
    assert "Refusing to reopen terminal state" in result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "done"


def test_terminal_state_reopen_allowed_with_force(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "closed", "cancelled")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "closed", "--set", "state", "backlog", "--force"])

    assert result.exit_code == 0, result.output
    assert "--force" in result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "backlog"


def test_illegal_nonterminal_transition_warns_but_succeeds(tmp_path: Path, monkeypatch) -> None:
    """draft → active skips the release step. Default behavior: warn, don't block."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "plan", "draft")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "plan", "--set", "state", "active"])

    assert result.exit_code == 0, result.output
    assert "illegal state transition" in result.output.lower()
    # Legal transitions from draft should be hinted
    assert "Legal from 'draft'" in result.output
    # But the edit still applies
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "active"


def test_strict_mode_env_var_blocks_illegal_transition(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "plan", "draft")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_STRICT_TRANSITIONS", "1")
    result = CliRunner().invoke(cli, ["edit", "plan", "--set", "state", "active"])

    assert result.exit_code == 1, result.output
    assert "GPTODO_STRICT_TRANSITIONS" in result.output
    # Not applied
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "draft"


def test_strict_mode_bypassed_by_force(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "plan", "draft")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_STRICT_TRANSITIONS", "1")
    result = CliRunner().invoke(cli, ["edit", "plan", "--set", "state", "active", "--force"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "active"


def test_active_to_waiting_is_legal(tmp_path: Path, monkeypatch) -> None:
    """The specific correction path Gordon needs for watch-* task drift."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "watch-thing", "active")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "edit",
            "watch-thing",
            "--set",
            "state",
            "waiting",
            "--set",
            "waiting_for",
            "some-gate-firing",
        ],
    )

    assert result.exit_code == 0, result.output
    # No warning printed for a legal transition
    assert "illegal" not in result.output.lower()
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "waiting"


def test_noop_state_change_does_not_warn(tmp_path: Path, monkeypatch) -> None:
    """Editing state=active on an already-active task should not warn."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "t", "active")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "t", "--set", "state", "active"])

    assert result.exit_code == 0, result.output
    assert "illegal" not in result.output.lower()


def test_observed_deliberate_transitions_are_on_the_table() -> None:
    """Deliberate edits seen in practice must not need --force or an intent.

    A 30-day census of Bob's task history found these as the bulk of
    off-table transitions: reviving deferred work onto a real blocker,
    closing a someday task found already complete, and review sending work
    back to the queue.
    """
    from gptodo.lifecycle import validate_transition

    for old, new in [("someday", "waiting"), ("someday", "done"), ("ready_for_review", "todo")]:
        assert validate_transition(old, new, strict=True) == new


@pytest.mark.parametrize("strict", ["", "1"])
@pytest.mark.parametrize(
    ("old", "new"),
    [("active", "todo"), ("active", "backlog"), ("draft", "someday"), ("expired", "someday")],
)
def test_requeue_and_defer_edges_are_silent(
    tmp_path: Path, monkeypatch, old: str, new: str, strict: str
) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "t", old)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_STRICT_TRANSITIONS", strict)

    result = CliRunner().invoke(cli, ["edit", "t", "--set", "state", new])

    assert result.exit_code == 0, result.output
    assert "illegal" not in result.output.lower()
    assert "warning" not in result.output.lower()
    assert load_tasks(tasks_dir)[0].metadata["state"] == new


def test_table_has_no_other_new_edges() -> None:
    from gptodo.checker import VALID_TRANSITIONS

    assert sum(map(len, VALID_TRANSITIONS.values())) == 52
    assert "expired" not in VALID_TRANSITIONS["draft"]
    assert not {"waiting", "draft"} & set(VALID_TRANSITIONS["expired"])


def test_docs_diagram_matches_the_table() -> None:
    import re

    from gptodo.checker import VALID_TRANSITIONS

    text = (Path(__file__).parents[1] / "docs" / "state-transitions.md").read_text()
    drawn = re.findall(r"^    (\w+) --> (\w+)", text, re.MULTILINE)
    table = [(old, new) for old, targets in VALID_TRANSITIONS.items() for new in targets]
    assert sorted(drawn) == sorted(table)


GATE = "gate:\n  kind: pr\n  ref: https://github.com/o/r/pull/1\n"


@pytest.mark.parametrize(
    ("extra", "args", "warned"),
    [
        ("waiting_for: Erik\n", [], "waiting_for"),
        (GATE, [], "gate"),
        ("probe: 'true'\n", [], None),
        ("waiting_for: Erik\n", ["--set", "waiting_for", "none"], None),
    ],
    ids=["waiting_for", "gate", "probe-only", "cleared-in-same-edit"],
)
@pytest.mark.parametrize("new", ["todo", "backlog"])
def test_requeue_warns_about_a_blocker_left_behind(
    tmp_path: Path, monkeypatch, new: str, extra: str, args: list[str], warned: str | None
) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "t.md").write_text(
        f"---\nstate: active\ncreated: 2026-06-01T00:00:00+00:00\n{extra}---\n# t\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_STRICT_TRANSITIONS", "1")

    result = CliRunner().invoke(cli, ["edit", "t", "--set", "state", new, *args])

    assert result.exit_code == 0, result.output
    assert load_tasks(tasks_dir)[0].metadata["state"] == new
    if warned:
        assert f"still has {warned}" in " ".join(result.output.split())
    else:
        assert "still has" not in result.output
