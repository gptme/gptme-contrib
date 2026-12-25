"""Dependency-only archive loads must avoid unused body scans, not parsing."""

import re
from pathlib import Path

import pytest

from click.testing import CliRunner

from gptodo.cli import cli
from gptodo import utils


def test_dependency_only_load_preserves_metadata_errors_and_default_counts(tmp_path, monkeypatch):
    (tmp_path / "valid.md").write_text(
        "---\nstate: done\ncreated: 2026-01-01\nrequires: [other]\n---\n- [x] Done\n- [ ] Pending\n"
    )
    (tmp_path / "broken.md").write_text("---\nstate: [\n---\n")
    default = utils.load_tasks(tmp_path)
    assert default[0].subtasks.completed == 1
    assert default[0].subtasks.total == 2

    def forbidden_count(content):
        raise AssertionError("dependency-only load scanned checkboxes")

    monkeypatch.setattr(utils, "count_subtasks", forbidden_count)
    errors = []
    tasks = utils.load_tasks(tmp_path, errors_out=errors, include_subtasks=False)
    assert len(tasks) == 1
    assert tasks[0].requires == ["other"]
    assert tasks[0].metadata == default[0].metadata
    assert tasks[0].subtasks.total == 0
    assert [path.name for path, _ in errors] == ["broken.md"]


def test_check_archive_dependency_universe_does_not_scan_body(tmp_path: Path, monkeypatch):
    tasks = tmp_path / "tasks"
    archive = tasks / "archive"
    archive.mkdir(parents=True)
    (tasks / "live.md").write_text(
        "---\nstate: backlog\ncreated: 2026-01-01\nrequires: [old]\n---\n# Live\n"
    )
    (archive / "old.md").write_text(
        "---\nstate: done\ncreated: 2026-01-01\n---\nARCHIVE_BODY\n- [x] Done\n"
    )
    from gptodo import utils as utils_module

    original = utils_module.load_tasks
    archive_calls = []

    def guarded_load(directory, *args, **kwargs):
        if directory == archive:
            archive_calls.append(
                (
                    kwargs.get("recursive", False),
                    kwargs.get("single_file"),
                    kwargs.get("include_subtasks", True),
                )
            )
        return original(directory, *args, **kwargs)

    monkeypatch.setattr(utils_module, "load_tasks", guarded_load)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/live.md"])
    assert result.exit_code == 0, result.output
    assert "All 1 tasks verified successfully" in result.output
    # The archive is never enumerated: only the required file is parsed, and
    # without the body subtask scan.
    assert archive_calls == [(False, archive / "old.md", False)]


def test_dependency_only_archive_still_rejects_cycle(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    archive = tasks / "archive"
    archive.mkdir(parents=True)
    (tasks / "live.md").write_text(
        "---\nstate: backlog\ncreated: 2026-01-01\nrequires: [old]\n---\n# Live\n"
    )
    (archive / "old.md").write_text(
        "---\nstate: done\ncreated: 2026-01-01\nrequires: [live]\n---\n- [x] Done\n"
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/live.md"])
    assert result.exit_code != 0
    assert "Circular dependency" in result.output


def test_scoped_archived_target_keeps_full_counts(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    archive = tasks / "archive"
    archive.mkdir(parents=True)
    (tasks / "live.md").write_text("---\nstate: backlog\ncreated: 2026-01-01\n---\n# Live\n")
    (archive / "old.md").write_text("---\nstate: done\ncreated: 2026-01-01\n---\n- [x] Done\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/archive/old.md"])
    assert result.exit_code == 0, result.output
    assert "All 1 tasks verified successfully! (1 with subtasks)" in result.output


def test_missing_dependency_still_fails(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    (tasks / "archive").mkdir(parents=True)
    (tasks / "live.md").write_text(
        "---\nstate: backlog\ncreated: 2026-01-01\nrequires: [missing]\n---\n# Live\n"
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/live.md"])
    assert result.exit_code != 0
    assert "Dependency 'missing' not found" in result.output


# Single-task commands load every task only to resolve ids, states and
# ``requires``; counting the checkboxes of all of them was ~36% of a
# ``check FILE`` on a 2,900-task store. These tests pin that skipping the
# count changes nothing a user sees.

_STORE = {
    "alpha.md": (
        "---\nstate: todo\ncreated: 2026-01-01\npriority: medium\nrequires: [beta, gamma]\n"
        "---\n# Alpha\n\n- [x] One\n- [ ] Two\n- [-] Three (declined: not needed)\n"
        "See [beta](beta.md).\n"
    ),
    "beta.md": "---\nstate: done\ncreated: 2026-01-01\n---\n# Beta\n\n- [x] Done\n- [ ] Left\n",
    "gamma.md": (
        "---\nstate: backlog\ncreated: 2026-01-01\nrequires: [beta]\n---\n# Gamma\n\n- [ ] Open\n"
    ),
    "broken.md": "---\nstate: [\n---\n# Broken\n",
}

_COMMANDS = [
    ["check", "tasks/alpha.md"],
    ["check", "tasks/alpha.md", "tasks/gamma.md"],
    ["check"],
    ["check", "--done-unresolved"],
    ["check", "--done-unresolved", "tasks/alpha.md"],
    ["effective", "alpha"],
    ["explain", "alpha"],
    ["edit", "alpha", "--set", "priority", "high"],
    ["edit", "gamma", "--set-subtask", "Open", "done"],
    ["edit", "beta", "--set", "state", "todo"],
    ["claim", "gamma", "--agent", "tester"],
]


def _run_in_fresh_store(root: Path, argv: list[str], monkeypatch) -> tuple[int, str, dict]:
    tasks = root / "tasks"
    tasks.mkdir(parents=True)
    for name, text in _STORE.items():
        (tasks / name).write_text(text)
    monkeypatch.chdir(root)
    result = CliRunner().invoke(cli, argv)
    output = result.output.replace(str(root), "<ROOT>")
    # ``claim`` stamps assigned_at from the wall clock; two runs can straddle a second.
    files = {
        p.name: re.sub(r"(?m)^(assigned_at:).*$", r"\1 <NOW>", p.read_text())
        for p in sorted(tasks.glob("*.md"))
    }
    return result.exit_code, output, files


@pytest.mark.parametrize("argv", _COMMANDS, ids=lambda argv: " ".join(argv))
def test_single_task_commands_match_full_subtask_loading(tmp_path, monkeypatch, argv):
    import gptodo.cli as cli_module

    shipped = _run_in_fresh_store(tmp_path / "shipped", argv, monkeypatch)

    original = cli_module.load_tasks

    def always_count(*args, **kwargs):
        kwargs["include_subtasks"] = True
        return original(*args, **kwargs)

    monkeypatch.setattr(cli_module, "load_tasks", always_count)
    counted = _run_in_fresh_store(tmp_path / "counted", argv, monkeypatch)

    assert shipped == counted


@pytest.mark.parametrize(
    "argv",
    [
        ["check", "tasks/alpha.md"],
        ["effective", "alpha"],
        ["explain", "alpha"],
        ["edit", "alpha", "--set", "priority", "high"],
        ["claim", "gamma", "--agent", "tester"],
    ],
    ids=lambda argv: argv[0],
)
def test_single_task_commands_count_only_their_own_file(tmp_path, monkeypatch, argv):
    counted = []
    original = utils.count_subtasks

    def counting(content, **kwargs):
        counted.append(content.splitlines()[0] if content else "")
        return original(content, **kwargs)

    monkeypatch.setattr(utils, "count_subtasks", counting)
    exit_code, output, _ = _run_in_fresh_store(tmp_path, argv, monkeypatch)
    assert exit_code == 0, output
    # A scoped check counts the file it validates; the rest count nothing.
    assert counted == (["# Alpha"] if argv[0] == "check" else [])
