"""Tests for the `gptodo lint` command and lint_frontmatter_fields helper.

Gordon 2026-07-01 upstream fix: the autonomous loop invents plausible-sounding
frontmatter fields under pressure (e.g. `modified`, an operator-hallucinated
suggestion in a Jul-01 session that Erik correctly rejected as an
anti-design-goal). This exercise verifies:

  1. Known-good frontmatter produces no findings.
  2. `modified` is flagged as deprecated/anti-design-goal with the specific
     alternative (mtime / git log) in the message.
  3. Other deprecated hallucinated fields (last_modified, updated_at) also
     get called out with alternatives.
  4. Truly unknown fields get a "warn-unknown" finding.
  5. `gptodo lint` prints findings, `--json` returns structured output,
     `--strict` sets non-zero exit.
  6. The lint is warn-only: it never rejects the task at load time.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import (
    DEPRECATED_FRONTMATTER_FIELDS,
    KNOWN_FRONTMATTER_FIELDS,
    lint_frontmatter_fields,
    load_tasks,
)


def _write(tasks_dir: Path, name: str, body: str) -> None:
    (tasks_dir / f"{name}.md").write_text(body)


CLEAN_TASK = """\
---
state: todo
created: 2026-06-01T00:00:00+00:00
priority: high
task_type: action
tags: [infra]
---
# Clean Task
"""

TASK_WITH_MODIFIED = """\
---
state: todo
created: 2026-06-01T00:00:00+00:00
modified: 2026-06-15T12:00:00+00:00
---
# Task with modified (anti-design-goal)
"""

TASK_WITH_UNKNOWN = """\
---
state: todo
created: 2026-06-01T00:00:00+00:00
fabricated_field: some-value
---
# Task with unknown field
"""

TASK_WITH_INLINE_HASH = """\
---
state: todo
created: 2026-06-01T00:00:00+00:00
waiting_for: PR #815 review
---
# Task with inline hash
"""

TASK_WITH_MULTIPLE_BAD_FIELDS = """\
---
state: todo
created: 2026-06-01T00:00:00+00:00
modified: 2026-06-15
last_modified: 2026-06-15
updated_at: 2026-06-15
completely_made_up: yes
---
# Task with several hallucinated fields
"""


# -- unit tests on the helper ------------------------------------------------


def test_lint_helper_returns_empty_for_clean_metadata() -> None:
    metadata = {
        "state": "todo",
        "created": "2026-06-01T00:00:00+00:00",
        "priority": "high",
        "tags": ["infra"],
    }
    assert lint_frontmatter_fields(metadata) == []


def test_lint_helper_flags_modified_as_deprecated() -> None:
    metadata = {"state": "todo", "modified": "2026-06-15"}
    findings = lint_frontmatter_fields(metadata)
    assert len(findings) == 1
    severity, field, message = findings[0]
    assert severity == "warn-deprecated"
    assert field == "modified"
    # The message must point at the correct alternatives.
    assert "getmtime" in message or "mtime" in message
    assert "git log" in message
    assert "anti-design" in message.lower()


def test_lint_helper_flags_all_known_deprecated_fields() -> None:
    """Every field in DEPRECATED_FRONTMATTER_FIELDS should get flagged."""
    for field_name in DEPRECATED_FRONTMATTER_FIELDS:
        metadata = {"state": "todo", field_name: "some-value"}
        findings = lint_frontmatter_fields(metadata)
        deprecated = [f for f in findings if f[0] == "warn-deprecated"]
        assert len(deprecated) == 1, f"{field_name} should produce exactly one deprecated warning"
        assert deprecated[0][1] == field_name


def test_lint_helper_flags_unknown_field() -> None:
    metadata = {"state": "todo", "definitely_not_a_real_field": "x"}
    findings = lint_frontmatter_fields(metadata)
    assert len(findings) == 1
    severity, field, message = findings[0]
    assert severity == "warn-unknown"
    assert field == "definitely_not_a_real_field"
    assert "KNOWN_FRONTMATTER_FIELDS" in message


def test_lint_helper_multiple_findings() -> None:
    metadata = {
        "state": "todo",
        "modified": "x",
        "last_modified": "y",
        "some_random_field": "z",
    }
    findings = lint_frontmatter_fields(metadata)
    assert len(findings) == 3
    severities_by_field = {field: sev for sev, field, _ in findings}
    assert severities_by_field["modified"] == "warn-deprecated"
    assert severities_by_field["last_modified"] == "warn-deprecated"
    assert severities_by_field["some_random_field"] == "warn-unknown"


@pytest.mark.parametrize(
    "reference",
    ["dep", "tasks/dep", "tasks/dep.md", "dep.md", "../other-repo/dep", "archive/dep.md"],
)
@pytest.mark.parametrize("as_list", [False, True])
def test_lint_helper_accepts_task_paths_without_lookup(reference: str, as_list: bool) -> None:
    """Public callers without a task tree must not reject path-shaped references."""
    metadata = {"state": "waiting", "waiting_for": [reference] if as_list else reference}
    assert lint_frontmatter_fields(metadata) == []
    # With a lookup, a nonexistent reference must still warn, whatever its shape.
    findings = lint_frontmatter_fields(metadata, task_exists=lambda _: False)
    assert [severity for severity, _, _ in findings] == ["warn-waiting"]


# -- CLI tests ---------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        "---\nstate: [broken\n---\n",
        "---\nstate: []\ncreated: 2026-06-01\n---\n",
    ],
)
def test_lint_explicit_malformed_file_fails(tmp_path: Path, monkeypatch, content: str) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "bad", content)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "tasks/bad.md"])
    assert result.exit_code == 1, result.output
    assert "schema error" in result.output


@pytest.mark.parametrize(
    "waiting_for",
    [
        '{type: pr_ci, ref: "gptme/gptme#1217"}',
        '\n  - type: pr_ci\n    ref: "gptme/gptme#1217"\n'
        '  - type: comment\n    ref: "gptme/gptme#1217"\n    pattern: LGTM',
        '\n  - "maintainer reply"\n  - type: pr_merged\n    ref: "gptme/gptme#1217"',
        "other-task",
    ],
)
def test_lint_accepts_supported_waiting_conditions(
    tmp_path: Path, monkeypatch, waiting_for
) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "other-task", "---\nstate: todo\ncreated: 2026-06-01\n---\n# Other\n")
    _write(
        tasks_dir,
        "waiting",
        "---\nstate: waiting\ncreated: 2026-06-01\n"
        f"waiting_for: {waiting_for}\nwaiting_since: 2026-06-01\n---\n# Waiting\n",
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--strict", "tasks/waiting.md"])
    assert result.exit_code == 0, result.output
    assert "No frontmatter schema violations" in result.output


@pytest.mark.parametrize(
    "reference",
    ["tasks/dep", "tasks/dep.md", "dep.md", "../other-repo/dep", "archive/dep.md"],
)
@pytest.mark.parametrize("dependency_state", ["todo", "done"])
def test_lint_strict_accepts_task_paths_checkable_by_sweep(
    tmp_path: Path, monkeypatch, reference: str, dependency_state: str
) -> None:
    """Use the same path-shaped waiting_for input through both CLI commands."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    archive = tasks_dir / "archive"
    archive.mkdir()
    _write(archive, "dep", f"---\nstate: {dependency_state}\ncreated: 2026-06-01\n---\n")
    _write(
        tasks_dir,
        "waiting",
        "---\nstate: waiting\ncreated: 2026-06-01\n"
        f"waiting_for: {reference}\nwaiting_since: 2026-06-01\n---\n# Waiting\n",
    )
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    swept = runner.invoke(cli, ["gate", "sweep", "--json"])
    assert swept.exit_code == 0, swept.output
    receipts = json.loads(swept.output)
    waiting = next(receipt for receipt in receipts if receipt["task"] == "waiting")
    assert waiting["result"] == ("resolved" if dependency_state == "done" else "waiting")
    linted = runner.invoke(cli, ["lint", "--strict", "tasks/waiting.md"])
    assert linted.exit_code == 0, linted.output
    assert "No frontmatter schema violations" in linted.output


def test_lint_and_sweep_accept_explicit_task_ref_with_no_file(tmp_path: Path, monkeypatch) -> None:
    """``{type: task, ref: missing}`` is checkable by intent in both commands.

    The sweep keeps it ``waiting`` (the file may not exist yet); lint must not
    call it uncheckable, unlike the bare string ``waiting_for: missing``.
    """
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(
        tasks_dir,
        "waiting",
        "---\nstate: waiting\ncreated: 2026-06-01\n"
        "waiting_for:\n- type: task\n  ref: missing\n"
        "waiting_since: 2026-06-01\n---\n# Waiting\n",
    )
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    swept = runner.invoke(cli, ["gate", "sweep", "--json"])
    assert swept.exit_code == 0, swept.output
    waiting = next(r for r in json.loads(swept.output) if r["task"] == "waiting")
    assert waiting["result"] == "waiting"
    linted = runner.invoke(cli, ["lint", "--strict", "tasks/waiting.md"])
    assert linted.exit_code == 0, linted.output
    assert "nothing that ends the wait" not in linted.output


def test_lint_scans_the_task_tree_once_per_run(tmp_path: Path, monkeypatch) -> None:
    """Many waiting tasks naming missing ids share one tree scan."""
    from gptodo.gate_watch import find_task_file, task_exists_lookup

    tasks_dir = tmp_path / "tasks"
    (tasks_dir / "archive").mkdir(parents=True)
    _write(tasks_dir / "archive", "old", "---\nstate: done\n---\n")
    _write(tasks_dir, "live", "---\nstate: todo\n---\n")
    scans = 0
    real_rglob = Path.rglob

    def counting_rglob(self: Path, pattern: str):
        nonlocal scans
        scans += 1
        return real_rglob(self, pattern)

    monkeypatch.setattr(Path, "rglob", counting_rglob)
    exists = task_exists_lookup(tasks_dir)
    ids = ["live", "old", "old.md", "tasks/live", "../other/live", "gone", "nope", "maintainer"]
    for _ in range(3):
        assert [exists(i) for i in ids] == [find_task_file(tasks_dir, i) is not None for i in ids]
    # The comparison above scans through find_task_file for every id without a
    # top-level file; the lookup itself scanned once.
    scans = 0
    exists = task_exists_lookup(tasks_dir)
    for _ in range(5):
        for i in ids:
            exists(i)
    assert scans == 1


def test_task_exists_lookup_matches_top_level_files_like_find_task_file(
    tmp_path: Path, monkeypatch
) -> None:
    """A case-insensitive filesystem resolves ``Foo`` to ``foo.md`` in both."""
    from gptodo.gate_watch import find_task_file, task_exists_lookup

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "foo", "---\nstate: todo\n---\n")
    real_is_file = Path.is_file

    def case_insensitive_is_file(self: Path) -> bool:
        if self.parent == tasks_dir:
            return any(c.name.lower() == self.name.lower() for c in tasks_dir.iterdir())
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", case_insensitive_is_file)
    for task_id in ["Foo", "FOO", "foo", "Foo.md", "bar"]:
        assert task_exists_lookup(tasks_dir)(task_id) == (
            find_task_file(tasks_dir, task_id) is not None
        )
    assert task_exists_lookup(tasks_dir)("Foo")


def test_lint_command_scan_count_does_not_grow_with_waiting_tasks(
    tmp_path: Path, monkeypatch
) -> None:
    """``lint`` over many waiting tasks naming missing refs scans no more than over one."""

    def scans_for(n_waiting: int) -> int:
        root = tmp_path / f"ws{n_waiting}"
        tasks_dir = root / "tasks"
        tasks_dir.mkdir(parents=True)
        for i in range(n_waiting):
            _write(
                tasks_dir,
                f"waiting-{i}",
                f"---\nstate: waiting\ncreated: 2026-06-01\nwaiting_for: missing-{i}\n"
                "waiting_since: 2026-06-01\n---\n# Waiting\n",
            )
        monkeypatch.chdir(root)
        scans = 0
        real_rglob = Path.rglob

        def counting_rglob(self: Path, pattern: str):
            nonlocal scans
            scans += 1
            return real_rglob(self, pattern)

        monkeypatch.setattr(Path, "rglob", counting_rglob)
        try:
            result = CliRunner().invoke(cli, ["lint"])
        finally:
            monkeypatch.setattr(Path, "rglob", real_rglob)
        assert result.exit_code == 0, result.output
        return scans

    assert scans_for(8) == scans_for(1)


def test_lint_strict_flags_prose_only_waiting_task(tmp_path: Path, monkeypatch) -> None:
    """Prose ``waiting_for`` is uncheckable by ``gate sweep``: warn, fail --strict."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(
        tasks_dir,
        "waiting",
        "---\nstate: waiting\ncreated: 2026-06-01\n"
        'waiting_for: ["maintainer reply", "release published"]\n'
        "waiting_since: 2026-06-01\n---\n# Waiting\n",
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--strict", "tasks/waiting.md"])
    assert result.exit_code == 1, result.output
    assert "nothing that ends the wait" in result.output
    assert "checkable wait condition" in result.output


def test_lint_strict_flags_one_word_prose_waiting_for(tmp_path: Path, monkeypatch) -> None:
    """``waiting_for: maintainer`` is id-shaped but names no task file."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(
        tasks_dir,
        "waiting",
        "---\nstate: waiting\ncreated: 2026-06-01\nwaiting_for: maintainer\n"
        "waiting_since: 2026-06-01\n---\n# Waiting\n",
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--strict", "tasks/waiting.md"])
    assert result.exit_code == 1, result.output
    assert "checkable wait condition" in result.output


def test_lint_explicit_file_does_not_scan_unstaged_tasks(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "clean", CLEAN_TASK)
    _write(tasks_dir, "unstaged", "---\nstate: bogus\n---\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "tasks/clean.md"])
    assert result.exit_code == 0, result.output
    assert "1 task(s)" in result.output


def test_lint_cli_clean_workspace(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "clean", CLEAN_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint"])

    assert result.exit_code == 0, result.output
    assert "No frontmatter schema violations" in result.output


def test_lint_cli_flags_modified_with_alternative(tmp_path: Path, monkeypatch) -> None:
    """The specific case Erik flagged: `modified` field with the anti-design rationale."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "bad-task", TASK_WITH_MODIFIED)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint"])

    assert result.exit_code == 0, result.output
    assert "modified" in result.output
    assert "deprecated" in result.output.lower()
    # The specific alternative must be in the output
    assert "git log" in result.output or "getmtime" in result.output


def test_lint_cli_json_output(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "bad-task", TASK_WITH_MODIFIED)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["count"] == 1
    assert payload["findings"][0]["field"] == "modified"
    assert payload["findings"][0]["severity"] == "warn-deprecated"
    assert payload["findings"][0]["task"] == "bad-task"


def test_lint_cli_strict_exits_nonzero(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "bad-task", TASK_WITH_MODIFIED)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--strict"])

    assert result.exit_code == 1


def test_lint_cli_strict_clean_exits_zero(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "clean", CLEAN_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--strict"])

    assert result.exit_code == 0, result.output


def test_lint_cli_renders_schema_warning_as_schema_warning(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "inline-hash", TASK_WITH_INLINE_HASH)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint"])

    assert result.exit_code == 0, result.output
    assert "schema warning" in result.output
    assert "unknown field" not in result.output


def test_lint_cli_does_not_break_task_loading(tmp_path: Path, monkeypatch) -> None:
    """Warn-only nudge: bad fields must not prevent a task from loading."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "still-loadable", TASK_WITH_MULTIPLE_BAD_FIELDS)

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    task = tasks[0]
    # All bad fields must still be present in metadata (we don't strip them)
    assert task.metadata["modified"] is not None
    assert task.metadata["last_modified"] is not None
    # YAML parses "yes" as bool True — the specific value doesn't matter,
    # just that the field survived the load
    assert "completely_made_up" in task.metadata
    # And the state field still works normally
    assert task.state == "todo"


def test_lint_cli_multiple_findings_per_task(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "many-bad", TASK_WITH_MULTIPLE_BAD_FIELDS)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "--json"])

    payload = json.loads(result.output)
    # 3 deprecated (modified, last_modified, updated_at) + 1 unknown = 4
    assert payload["count"] == 4
    field_names = {f["field"] for f in payload["findings"]}
    assert field_names == {
        "modified",
        "last_modified",
        "updated_at",
        "completely_made_up",
    }


def test_known_fields_include_all_documented_ones() -> None:
    """Sanity: KNOWN_FRONTMATTER_FIELDS covers the fields the CLI documents.

    Guards against silent schema drift: if someone adds a new --set field
    to `gptodo edit` without also adding it to KNOWN_FRONTMATTER_FIELDS,
    every task using it will get a spurious warn-unknown lint finding.
    """
    # Fields the edit command explicitly supports via VALID_FIELDS
    expected_in_schema = {
        "state",
        "created",
        "priority",
        "task_type",
        "assigned_to",
        "waiting_since",
        "wait",
        "next_action",
        "waiting_for",
        "recur",
        "parent",
        "success_criterion",
        "tracking_issue",
        "upstream_coordination_id",
        "tags",
        "depends",
        "requires",
        "related",
        "discovered-from",
        "output_types",
        "tracking",
    }
    missing = expected_in_schema - KNOWN_FRONTMATTER_FIELDS
    assert not missing, (
        f"gptodo edit exposes fields not in KNOWN_FRONTMATTER_FIELDS: {missing}. "
        "Add them to gptodo/utils.py to avoid spurious lint warnings."
    )


@pytest.mark.parametrize("env_var", ["GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"])
def test_lint_explicit_path_reads_the_named_file_not_the_env_repo(
    tmp_path: Path, monkeypatch, env_var: str
) -> None:
    """A pre-commit hook passes cwd-relative paths; a same-named task in the
    repo the environment points at must not be linted in their place."""
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    other, here = tmp_path / "other", tmp_path / "here"
    for repo, state in ((other, "active"), (here, "bogus")):
        (repo / "tasks" / "archive").mkdir(parents=True)
        for directory in (repo / "tasks", repo / "tasks" / "archive"):
            _write(directory, "x", f"---\nstate: {state}\ncreated: 2026-11-13\n---\n# T\n")
    monkeypatch.setenv(env_var, str(other / "tasks" if env_var == "GPTODO_TASKS_DIR" else other))
    monkeypatch.chdir(here)

    for name in ("tasks/x.md", "tasks/archive/x.md"):
        result = CliRunner().invoke(cli, ["lint", name])
        assert result.exit_code == 1, result.output
        assert "bogus" in result.output

    # A name that is not a file under cwd still resolves in the configured repo.
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["lint", "tasks/x.md"])
    assert result.exit_code == 0, result.output

    # A bare name means the task even when cwd holds a file of that name. The
    # cwd file is invalid, so linting it would exit 1: exit 0 proves it wasn't.
    (tmp_path / "x.md").write_text("---\nstate: bogus\ncreated: 2026-11-13\n---\n# T\n")
    result = CliRunner().invoke(cli, ["lint", "x.md"])
    assert result.exit_code == 0, result.output
    assert "bogus" not in result.output


@pytest.mark.parametrize("env_var", ["GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"])
def test_lint_nested_archive_reads_fields_from_the_holding_repo(
    tmp_path: Path, monkeypatch, env_var: str
) -> None:
    """The tasks tree nests arbitrarily (tasks/archive/<year>/x.md); the holder
    rebinding must find `tasks` above the archive, not one level up."""
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    other, here = tmp_path / "other", tmp_path / "here"
    for repo in (other, here):
        (repo / "tasks" / "archive" / "2025").mkdir(parents=True)
    # Only `here` registers the extra field the archived task uses.
    (here / "pyproject.toml").write_text(
        '[tool.gptodo]\nextra_frontmatter_fields = ["custom_field"]\n'
    )
    _write(
        here / "tasks" / "archive" / "2025",
        "x",
        "---\nstate: active\ncreated: 2026-11-13\ncustom_field: v\n---\n# T\n",
    )
    monkeypatch.setenv(env_var, str(other / "tasks" if env_var == "GPTODO_TASKS_DIR" else other))
    monkeypatch.chdir(here)

    result = CliRunner().invoke(cli, ["lint", "--strict", "tasks/archive/2025/x.md"])
    assert result.exit_code == 0, result.output
    assert "custom_field" not in result.output


def test_lint_mixed_paths_keep_bare_names_in_the_configured_repo(
    tmp_path: Path, monkeypatch
) -> None:
    """A cwd path must not rebind the repo for the other arguments: a bare name
    still means the configured repo's task, not a missing file under cwd."""
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    other, here = tmp_path / "other", tmp_path / "here"
    (other / "tasks").mkdir(parents=True)
    (here / "tasks").mkdir(parents=True)
    _write(here / "tasks", "x", "---\nstate: active\ncreated: 2026-11-13\n---\n# T\n")
    _write(other / "tasks", "y", "---\nstate: bogus\ncreated: 2026-11-13\n---\n# T\n")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(other / "tasks"))
    monkeypatch.chdir(here)

    result = CliRunner().invoke(cli, ["lint", "tasks/x.md", "y.md"])
    assert result.exit_code == 1, result.output
    assert "bogus" in result.output
    assert "Cannot read file" not in result.output


def test_lint_mixed_repos_resolve_fields_per_holder(tmp_path: Path, monkeypatch) -> None:
    """Each explicit file uses its own repo's schema and sibling ids.

    Resolving them once from ``paths[0]`` makes the result depend on argument
    order: the other repo's custom field is reported unknown and its
    ``waiting_for`` sibling is reported missing. Both orders must pass.
    """
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    other, here = tmp_path / "other", tmp_path / "here"
    for repo, field, sibling in (
        (other, "other_field", "sibling-other"),
        (here, "here_field", "sibling-here"),
    ):
        (repo / "tasks").mkdir(parents=True)
        (repo / "pyproject.toml").write_text(
            f'[tool.gptodo]\nextra_frontmatter_fields = ["{field}"]\n'
        )
        _write(
            repo / "tasks",
            "x",
            "---\nstate: waiting\ncreated: 2026-11-13\n"
            f"waiting_for: [{sibling}]\n{field}: v\n---\n# T\n",
        )
        _write(
            repo / "tasks",
            sibling,
            "---\nstate: active\ncreated: 2026-11-13\n---\n# T\n",
        )
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(other / "tasks"))
    monkeypatch.chdir(here)

    # `tasks/x.md` is here's file; `x.md` is the configured repo's bare name.
    for args in (["tasks/x.md", "x.md"], ["x.md", "tasks/x.md"]):
        result = CliRunner().invoke(cli, ["lint", "--strict", *args])
        assert result.exit_code == 0, (args, result.output)


def test_lint_mixed_repos_report_distinct_paths(tmp_path: Path, monkeypatch) -> None:
    """A --json finding's path must say which repo's file it belongs to."""
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    other, here = tmp_path / "other", tmp_path / "here"
    for repo in (other, here):
        (repo / "tasks").mkdir(parents=True)
        _write(repo / "tasks", "x", "---\nstate: active\ncreated: 2026-11-13\nbogus: v\n---\n# T\n")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(other / "tasks"))
    monkeypatch.chdir(here)

    result = CliRunner().invoke(cli, ["lint", "--json", "tasks/x.md", "x.md"])
    paths = {f["path"] for f in json.loads(result.output)["findings"]}
    # cwd-relative: the file the user named keeps its name, the other repo's
    # file is distinguishable instead of collapsing to the same "tasks/x.md".
    assert paths == {"tasks/x.md", "../other/tasks/x.md"}, paths

    # Human output must keep the two files under separate headings too.
    result = CliRunner().invoke(cli, ["lint", "tasks/x.md", "x.md"])
    assert "(tasks/x.md)" in result.output
    assert "(../other/tasks/x.md)" in result.output


def test_lint_repo_root_named_tasks_keeps_its_pyproject(tmp_path: Path, monkeypatch) -> None:
    """A checkout literally named `tasks` must not rebind to its parent."""
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "tasks"
    (repo / ".git").mkdir(parents=True)
    (repo / "notes").mkdir()
    (repo / "pyproject.toml").write_text(
        '[tool.gptodo]\nextra_frontmatter_fields = ["custom_field"]\n'
    )
    (repo / "notes" / "x.md").write_text(
        "---\nstate: active\ncreated: 2026-11-13\ncustom_field: v\n---\n# T\n"
    )
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(cli, ["lint", "--strict", "notes/x.md"])
    assert result.exit_code == 0, result.output
