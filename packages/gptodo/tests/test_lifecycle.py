"""Shared lifecycle parity and transactional mutation regressions."""

from pathlib import Path


import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.lifecycle import StaleTaskError, TransitionError, mutate_task, transform_post
from gptodo.unblock import auto_unblock_tasks, check_fan_in_completion
from gptodo.utils import load_tasks


from gptodo.frontmatter_compat import frontmatter
from gptodo.utils import update_task_state

# From Python 3.14 on, Linux no longer forks by default, and a fresh interpreter
# cannot import this test module.
MP_CTX = multiprocessing.get_context(
    "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
)


def test_library_completion_cleans_metadata(tmp_path: Path) -> None:
    path = tmp_path / "task.md"
    path.write_text(
        "---\nstate: todo\ncreated: 2026-01-01\nnext_action: finish\nwaiting_for: old blocker\nwaiting_since: '2026-01-01'\nfirst_waiting_since: '2026-01-01'\nwaiting_spell_count: 2\ntracking_issue: https://github.com/org/repo/issues/1\n---\n# task\nEvidence stays.\n"
    )
    assert update_task_state(path, "done")
    post = frontmatter.load(path)
    assert "next_action" not in post.metadata
    assert "waiting_for" not in post.metadata
    assert "first_waiting_since" not in post.metadata
    assert "completed" in post.metadata
    assert post.metadata["tracking_issue"] == "https://github.com/org/repo/issues/1"
    assert "Evidence stays." in post.content


def write_task(root, name="task", **metadata):
    tasks = root / "tasks"
    tasks.mkdir(exist_ok=True)
    path = tasks / f"{name}.md"
    base = {"state": "todo", "created": "2026-01-01", "tracking_issue": "org/repo#1"}
    base.update(metadata)
    path.write_text(frontmatter.dumps(frontmatter.Post(content="# Task\nEvidence\n", **base)))
    return path


@pytest.mark.parametrize(
    "patch,force",
    [
        ({"state": "waiting", "waiting_for": "review"}, False),
        ({"state": "done"}, False),
        ({"state": "cancelled", "recur": "7d"}, False),
        ({"state": "done", "completed": "2026-02-01T00:00:00"}, False),
        ({"state": "done", "completed": None}, False),
        ({"state": "done", "recur": "weekly"}, False),
        ({"state": "done", "recur": "monthly"}, False),
        ({"state": "done", "recur": "0 9 * * 1"}, False),
        ({"state": "new"}, False),
        ({"state": "paused"}, False),
    ],
)
def test_cli_library_differential(tmp_path, monkeypatch, patch, force):
    path = write_task(tmp_path, state="active", next_action="finish", wait="2099-01-01")
    original = path.read_bytes()
    monkeypatch.chdir(tmp_path)
    args = ["edit", "task"]
    for key, value in patch.items():
        args += ["--set", key, "none" if value is None else str(value)]
    if force:
        args += ["--force"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    cli_post = frontmatter.load(path)
    path.write_bytes(original)
    mutate_task(path, patch=patch, force=force)
    library_post = frontmatter.load(path)
    # Second-resolution timestamps may cross a boundary; compare their shape.
    for key in ("completed", "waiting_since", "first_waiting_since"):
        assert (key in cli_post.metadata) == (key in library_post.metadata)
        if key in cli_post.metadata and key not in patch:
            cli_post.metadata.pop(key)
            library_post.metadata.pop(key)
    assert cli_post.metadata == library_post.metadata
    assert cli_post.content == library_post.content


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_same_state_terminal_is_not_import_backfill(tmp_path, state):
    path = write_task(tmp_path, state=state)
    mutate_task(path, patch={"state": state})
    assert "completed" not in frontmatter.load(path).metadata


@pytest.mark.parametrize("intent", ["operator_reopen", "sync_reopen", "alert_refire"])
def test_exceptional_reopen_clears_completed(tmp_path, intent):
    path = write_task(tmp_path, state="done", completed="2026-01-01")
    result = mutate_task(path, patch={"state": "todo"}, intent=intent)
    assert result.old_state == "done"
    assert result.effective_state == "todo"
    assert "completed" not in result.post.metadata
    assert result.post.metadata["tracking_issue"] == "org/repo#1"


def test_reopen_explicit_completed_wins(tmp_path):
    path = write_task(tmp_path, state="done", completed="2026-01-01")
    result = mutate_task(path, patch={"state": "active", "completed": "2026-02-01"}, force=True)
    assert result.post.metadata["completed"] == "2026-02-01"


@pytest.mark.parametrize("value", [None, "", "invalid"])
def test_state_invalid_rejected_exact_preimage(tmp_path, monkeypatch, value):
    path = write_task(tmp_path)
    before = path.read_bytes()
    with pytest.raises(TransitionError):
        mutate_task(path, patch={"state": value, "priority": "high"})
    assert path.read_bytes() == before
    if value is None:
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "none"])
        assert result.exit_code == 1
        assert path.read_bytes() == before


def test_strict_normal_machine_edges_and_requeue(tmp_path):
    path = write_task(tmp_path, state="backlog")
    mutate_task(path, patch={"state": "active"}, strict=True)
    mutate_task(path, patch={"state": "todo"}, strict=True)
    mutate_task(path, patch={"state": "active"}, strict=True)
    mutate_task(path, patch={"state": "todo"}, strict=True, intent="requeue")
    mutate_task(path, patch={"state": "done"}, strict=True)
    assert not update_task_state(path, "todo")


def test_requeue_returns_active_to_backlog_but_not_elsewhere(tmp_path):
    path = write_task(tmp_path, state="backlog")
    mutate_task(path, patch={"state": "active"}, strict=True)
    mutate_task(path, patch={"state": "backlog"}, strict=True, intent="requeue")
    assert frontmatter.load(path).metadata["state"] == "backlog"
    with pytest.raises(TransitionError):
        mutate_task(path, patch={"state": "ready_for_review"}, strict=True, intent="requeue")


def test_requeue_intent_allows_exactly_what_the_table_allows():
    """The name is kept for old callers; it must not open an edge of its own."""
    from gptodo.checker import VALID_TRANSITIONS
    from gptodo.lifecycle import validate_transition

    for old, targets in VALID_TRANSITIONS.items():
        for new in VALID_TRANSITIONS:
            if new in targets or new == old:
                assert validate_transition(old, new, intent="requeue", strict=True) == new
            else:
                with pytest.raises(TransitionError):
                    validate_transition(old, new, intent="requeue", strict=True)


def test_stale_candidate_does_not_overwrite_terminal(tmp_path):
    path = write_task(tmp_path)
    mutate_task(path, patch={"state": "done"})
    before = path.read_bytes()
    with pytest.raises(StaleTaskError):
        mutate_task(path, patch={"state": "active"}, expected_state="todo")
    assert path.read_bytes() == before


def test_validation_and_dry_run_leave_exact_bytes(tmp_path):
    path = write_task(tmp_path)
    before = path.read_bytes()
    with pytest.raises(TransitionError):
        mutate_task(path, patch={"state": "done", "priority": "nonsense"})
    assert path.read_bytes() == before
    result = mutate_task(path, patch={"state": "done"}, dry_run=True)
    assert not result.written and result.effective_state == "done"
    assert path.read_bytes() == before


def test_missing_state_metadata_edit_uses_backlog_effective_state(tmp_path):
    path = write_task(tmp_path)
    post = frontmatter.load(path)
    post.metadata.pop("state")
    path.write_text(frontmatter.dumps(post))

    result = mutate_task(path, patch={"priority": "high"})

    assert result.written
    assert result.old_state == "backlog"
    assert result.effective_state == "backlog"
    updated = frontmatter.load(path)
    assert updated.metadata["priority"] == "high"
    assert "state" not in updated.metadata


def test_patch_replaces_and_clears_canonical_list_fields(tmp_path):
    path = write_task(tmp_path, requires=["old"], tags=["one"])

    replaced = mutate_task(path, patch={"requires": ["child"], "tags": []})
    assert replaced.post.metadata["requires"] == ["child"]
    assert replaced.post.metadata["tags"] == []

    cleared = mutate_task(path, patch={"requires": None})
    assert "requires" not in cleared.post.metadata


def test_body_replacement_and_subtask_edit_share_the_same_snapshot(tmp_path):
    path = write_task(tmp_path)
    post = frontmatter.load(path)
    post.content = "- [ ] A"
    path.write_text(frontmatter.dumps(post))

    result = mutate_task(
        path,
        changes=[
            ("set_subtask", "A", "done"),
            ("set_body", "", "- [ ] B\n- [ ] A"),
        ],
    )

    assert result.post.content.splitlines() == ["- [ ] B", "- [x] A"]


def test_wait_history_entry_reassertion_repark(tmp_path):
    path = write_task(tmp_path)
    first = datetime(2026, 1, 2, tzinfo=timezone.utc)
    second = datetime(2026, 1, 3, tzinfo=timezone.utc)
    result = mutate_task(path, patch={"state": "waiting", "waiting_for": "review"}, now=first)
    assert result.post.metadata["waiting_spell_count"] == 1
    mutate_task(path, patch={"state": "waiting"}, now=second)
    mutate_task(path, patch={"state": "todo", "waiting_for": None, "waiting_since": None})
    result = mutate_task(path, patch={"state": "waiting", "waiting_for": "review"}, now=second)
    assert result.post.metadata["waiting_spell_count"] == 2
    assert result.post.metadata["first_waiting_since"] == first.isoformat(timespec="seconds")
    assert result.post.metadata["waiting_since"] == second.isoformat(timespec="seconds")


def test_partial_structured_unblock_preserves_other_conditions(tmp_path):
    write_task(tmp_path, "child", state="done")
    path = write_task(
        tmp_path,
        "parent",
        state="waiting",
        waiting_for=[
            {"type": "task", "ref": "child"},
            {"type": "comment", "ref": "operator", "pattern": "approved"},
        ],
        waiting_since="2026-01-01",
        first_waiting_since="2026-01-01",
        waiting_spell_count=2,
    )
    tasks = load_tasks(tmp_path / "tasks")
    auto_unblock_tasks(["child"], tasks, tmp_path / "tasks")
    post = frontmatter.load(path)
    assert post.metadata["state"] == "waiting"
    assert post.metadata["waiting_for"]["ref"] == "operator"
    assert post.metadata["waiting_spell_count"] == 2
    assert "waiting_since" in post.metadata


def test_fan_in_missing_or_reopened_child_fails_closed(tmp_path):
    path = write_task(
        tmp_path, "parent", state="waiting", spawned_tasks=["child", "missing"], next_action="old"
    )
    write_task(tmp_path, "child", state="done", spawned_from="parent")
    tasks = load_tasks(tmp_path / "tasks")
    child = next(t for t in tasks if t.name == "child")
    assert check_fan_in_completion(child, tasks, tmp_path / "tasks") is None
    assert frontmatter.load(path).metadata["state"] == "waiting"
    mutate_task(path, patch={"spawned_tasks": ["child"]})
    mutate_task(child.path, patch={"state": "active"}, force=True)
    assert check_fan_in_completion(child, tasks, tmp_path / "tasks") is None
    mutate_task(child.path, patch={"state": "done"}, completion_effects=False)
    assert check_fan_in_completion(child, tasks, tmp_path / "tasks")
    assert "completed" in frontmatter.load(path).metadata
    assert "next_action" not in frontmatter.load(path).metadata


def test_expired_claim_refused(tmp_path, monkeypatch):
    path = write_task(tmp_path, state="expired")
    before = path.read_bytes()
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["claim", "task", "--agent", "bob"])
    assert result.exit_code == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize("issue_state", ["OPEN", "CLOSED"])
def test_cancelled_sync_sticky(tmp_path, monkeypatch, issue_state):
    from unittest.mock import patch

    path = write_task(tmp_path, state="cancelled", tracking="org/repo#1")
    monkeypatch.chdir(tmp_path)
    before = path.read_bytes()
    with (
        patch("gptodo.cli.fetch_github_issue_state", return_value=issue_state),
        patch("gptodo.cli.fetch_github_issue_details", return_value={}),
    ):
        result = CliRunner().invoke(cli, ["sync", "--update", "--json"])
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before


def test_atomic_replace_failure_preserves_preimage(tmp_path, monkeypatch):
    path = write_task(tmp_path)
    before = path.read_bytes()

    def fail(*args):
        raise OSError("injected replace failure")

    monkeypatch.setattr("gptodo.lifecycle.os.replace", fail)
    with pytest.raises(OSError):
        mutate_task(path, patch={"state": "done"})
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".*.tmp"))


def _increment(path):
    def prepare(post):
        return [
            ("set", "count", post.metadata.get("count", 0) + 1),
            ("set_body", "", post.content.rstrip() + "\none\n"),
        ]

    for _ in range(10):
        mutate_task(Path(path), prepare=prepare)


def test_concurrent_same_state_metadata_and_body_no_lost_updates(tmp_path):
    path = write_task(tmp_path)
    with ProcessPoolExecutor(max_workers=4, mp_context=MP_CTX) as pool:
        list(pool.map(_increment, [str(path)] * 4))
    post = frontmatter.load(path)
    assert post.metadata["count"] == 40
    assert post.content.splitlines().count("one") == 40
    assert post.metadata["tracking_issue"] == "org/repo#1"


def _increment_with_tmpdir(args):
    import tempfile

    path, tmpdir = args
    tempfile.tempdir = tmpdir
    _increment(path)


def test_concurrent_writers_with_different_tmpdirs_lose_no_updates(tmp_path):
    path = write_task(tmp_path)
    jobs = []
    for i in range(4):
        tmpdir = tmp_path / f"tmp{i}"
        tmpdir.mkdir()
        jobs.append((str(path), str(tmpdir)))
    with ProcessPoolExecutor(max_workers=4, mp_context=MP_CTX) as pool:
        list(pool.map(_increment_with_tmpdir, jobs))
    assert frontmatter.load(path).metadata["count"] == 40


def test_mutation_lock_files_are_invisible_to_git_and_task_loading(tmp_path):
    import subprocess

    path = write_task(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "tasks"], check=True)
    mutate_task(path, patch={"priority": "high"})
    status = subprocess.run(
        ["git", "-C", str(tmp_path), "status", "--porcelain", "-uall"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert status.splitlines() == ["AM tasks/task.md"]
    assert [task.name for task in load_tasks(path.parent)] == ["task"]


def test_mutation_lock_is_usable_by_everyone_who_can_write_the_task_dir(tmp_path, monkeypatch):
    import os

    path = write_task(tmp_path)
    path.parent.chmod(0o2775)
    old_umask = os.umask(0o077)
    try:
        mutate_task(path, patch={"priority": "high"})
    finally:
        os.umask(old_umask)
    lock_dir = path.parent / ".gptodo-locks"
    assert lock_dir.stat().st_mode & 0o7777 == path.parent.stat().st_mode & 0o7777
    [lock] = lock_dir.glob("*.lock")
    assert lock.stat().st_mode & 0o777 == 0o664

    # A lock file this user can only read (another user's) still locks, and is
    # not chmod'ed because we do not own it.
    lock.chmod(0o444)
    monkeypatch.setattr("gptodo.lifecycle.os.geteuid", lambda: os.stat(lock).st_uid + 1)
    assert mutate_task(path, patch={"priority": "low"}).written
    assert lock.stat().st_mode & 0o777 == 0o444


def test_mutation_lock_never_follows_or_blocks_on_a_planted_lock_file(tmp_path):
    import os

    path = write_task(tmp_path)
    mutate_task(path, patch={"priority": "high"})
    [lock] = (path.parent / ".gptodo-locks").glob("*.lock")

    # Another group member replaces the lock with a symlink to a private file.
    private = tmp_path / "private_key"
    private.write_text("secret")
    private.chmod(0o600)
    lock.unlink()
    lock.symlink_to(private)
    with pytest.raises(OSError):
        mutate_task(path, patch={"priority": "low"})
    assert private.stat().st_mode & 0o777 == 0o600

    # ... or with a FIFO nobody writes to: refuse, do not hang.
    lock.unlink()
    os.mkfifo(lock)
    with pytest.raises(OSError):
        mutate_task(path, patch={"priority": "low"})

    # A planted lock *directory* symlink must not redirect where we create files.
    elsewhere = tmp_path / "victim_dir"
    elsewhere.mkdir()
    lock_dir = lock.parent
    lock.unlink()
    for entry in lock_dir.iterdir():
        entry.unlink()
    lock_dir.rmdir()
    lock_dir.symlink_to(elsewhere)
    with pytest.raises(OSError):
        mutate_task(path, patch={"priority": "low"})
    assert list(elsewhere.iterdir()) == []


def _enoent_on_dir_fd_create(monkeypatch, failures):
    """Make os.open(..., dir_fd=...) with O_CREAT fail like macOS does (#4482)."""
    import os

    real_open = os.open
    calls: dict[str, int] = {}

    def flaky_open(name, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None and flags & os.O_CREAT:
            calls[name] = calls.get(name, 0) + 1
            if calls[name] <= failures:
                raise FileNotFoundError(2, "No such file or directory", name)
        return real_open(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr("gptodo.lifecycle.os.open", flaky_open)
    return calls


def test_first_edit_survives_spurious_enoent_creating_lock_files(tmp_path, monkeypatch):
    # First edit of a task: neither the lock dir nor its files exist yet.
    path = write_task(tmp_path)
    calls = _enoent_on_dir_fd_create(monkeypatch, failures=3)
    assert mutate_task(path, patch={"priority": "high"}).written
    assert frontmatter.load(path).metadata["priority"] == "high"
    lock_dir = path.parent / ".gptodo-locks"
    assert (lock_dir / ".gitignore").read_text() == "*\n"
    assert len(list(lock_dir.glob("*.lock"))) == 1
    assert calls[".gitignore"] == 4
    assert [c for n, c in calls.items() if n.endswith(".lock")] == [4]


def test_lock_create_gives_up_when_enoent_persists(tmp_path, monkeypatch):
    path = write_task(tmp_path)
    before = path.read_text()
    calls = _enoent_on_dir_fd_create(monkeypatch, failures=10**6)
    with pytest.raises(FileNotFoundError):
        mutate_task(path, patch={"priority": "high"})
    assert path.read_text() == before
    assert calls[".gitignore"] == 10


def test_dry_run_works_in_read_only_task_dir(tmp_path, monkeypatch):
    path = write_task(tmp_path)
    monkeypatch.setattr("gptodo.lifecycle.os.access", lambda *args: False)
    assert mutate_task(path, patch={"priority": "high"}, dry_run=True).changed_fields
    assert [entry.name for entry in path.parent.iterdir()] == ["task.md"]


def test_hook_legacy_reassertion_and_recurrence_skip(tmp_path, monkeypatch):
    from unittest.mock import patch

    path = write_task(tmp_path, state="active")
    monkeypatch.setenv("HOOK_TASK_DONE", "hook")
    with patch("subprocess.run") as hook:
        mutate_task(path, patch={"state": "done"})
        completed = frontmatter.load(path).metadata["completed"]
        mutate_task(path, patch={"state": "done"})
        assert hook.call_count == 2
        assert frontmatter.load(path).metadata["completed"] == completed
        mutate_task(path, patch={"state": "active", "recur": "7d"}, force=True)
        mutate_task(path, patch={"state": "done"})
        assert hook.call_count == 2


def test_effects_recheck_after_unlock_and_hook_reopen(tmp_path, monkeypatch):
    import gptodo.lifecycle as lifecycle
    from unittest.mock import patch

    path = write_task(tmp_path)
    mutate_task(path, patch={"state": "done"}, completion_effects=False)
    mutate_task(path, patch={"state": "todo"}, force=True)
    monkeypatch.setenv("HOOK_TASK_DONE", "hook")
    with (
        patch("subprocess.run") as hook,
        patch("gptodo.unblock.auto_unblock_with_fan_in") as unblock,
    ):
        lifecycle._completion_effects(path)
        hook.assert_not_called()
        unblock.assert_not_called()
        mutate_task(path, patch={"state": "done"}, completion_effects=False)
        hook.side_effect = lambda *a, **kw: mutate_task(path, patch={"state": "todo"}, force=True)
        lifecycle._completion_effects(path)
        assert hook.call_count == 1
        unblock.assert_not_called()


@pytest.mark.parametrize(
    "wait,recur,expected",
    [
        (None, "7d", "2026-01-09"),
        ("2025-01-01", "monthly", "2026-02-01"),
        ("2099-01-01", "7d", "2099-01-08"),
        (None, "6h", "2026-01-02T18:00:00"),
        ("2025-01-01T01:00:00+00:00", "24h", "2026-01-03T12:00:00+00:00"),
        ("2026-01-05T01:00:00", "24h", "2026-01-06T01:00:00"),
    ],
)
def test_frozen_recurrence_clock(wait, recur, expected, monkeypatch):
    import time

    if hasattr(time, "tzset"):
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
    metadata = {"state": "active", "created": "2026-01-01", "recur": recur}
    if wait:
        metadata["wait"] = wait
    now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
    result = transform_post(frontmatter.Post("", **metadata), [("set", "state", "done")], now=now)
    assert result.metadata["wait"] == expected
    assert result.metadata["waiting_since"] == now.isoformat(timespec="seconds")


def test_naive_recurrence_wait_uses_local_wall_clock(monkeypatch):
    import os
    import time

    from gptodo.utils import advance_wait

    if not hasattr(time, "tzset"):
        pytest.skip("requires time.tzset")
    original_tz = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "Europe/Stockholm")
        time.tzset()

        result = advance_wait(
            datetime(2026, 1, 1, 1),
            "6h",
            now=datetime(2026, 1, 2, 12, tzinfo=timezone.utc),
        )

        assert result == datetime(2026, 1, 2, 19)
    finally:
        if original_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_tz)
        time.tzset()


def test_fan_in_fresh_same_state_child_list_and_parent_hooks(tmp_path, monkeypatch):
    from unittest.mock import patch

    parent = write_task(tmp_path, "parent", state="waiting", spawned_tasks=["first"])
    write_task(tmp_path, "first", state="done", spawned_from="parent")
    stale = load_tasks(tmp_path / "tasks")
    child = next(t for t in stale if t.name == "first")
    # Same-state parent metadata changed after enumeration, newly created child
    # absent from candidate lookup. It must block until its fresh state is done.
    mutate_task(parent, patch={"spawned_tasks": ["first", "second"]})
    second = write_task(tmp_path, "second", state="todo", spawned_from="parent")
    assert check_fan_in_completion(child, stale, tmp_path / "tasks") is None
    mutate_task(second, patch={"state": "done"}, completion_effects=False)
    monkeypatch.setenv("HOOK_TASK_DONE", "hook")
    with patch("subprocess.run") as hook:
        assert check_fan_in_completion(child, stale, tmp_path / "tasks")
        assert any(call.args[0][1] == "parent" for call in hook.call_args_list)


def test_recursive_hook_cycle_bounded(tmp_path, monkeypatch):
    from unittest.mock import patch

    path = write_task(tmp_path, state="active")
    monkeypatch.setenv("HOOK_TASK_DONE", "hook")
    with patch("subprocess.run") as hook:
        hook.side_effect = lambda *a, **kw: mutate_task(path, patch={"state": "done"})
        mutate_task(path, patch={"state": "done"})
        assert hook.call_count == 1


def test_fan_in_recurring_parent_remains_waiting(tmp_path, monkeypatch):
    from unittest.mock import patch

    parent = write_task(tmp_path, "parent", state="waiting", spawned_tasks=["child"], recur="7d")
    write_task(tmp_path, "child", state="done", spawned_from="parent")
    tasks = load_tasks(tmp_path / "tasks")
    child = next(t for t in tasks if t.name == "child")
    monkeypatch.setenv("HOOK_TASK_DONE", "hook")
    with patch("subprocess.run") as hook:
        assert check_fan_in_completion(child, tasks, tmp_path / "tasks") is None
        hook.assert_not_called()
    assert frontmatter.load(parent).metadata["state"] == "waiting"


def test_batch_edit_commits_parent_before_child_completion_effects(tmp_path, monkeypatch):
    child = write_task(tmp_path, "child", state="active", spawned_from="parent")
    parent = write_task(
        tmp_path,
        "parent",
        state="waiting",
        spawned_tasks=["child"],
        waiting_for="child",
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "child", "parent", "--set", "state", "done"])

    assert result.exit_code == 0, result.output
    assert frontmatter.load(child).metadata["state"] == "done"
    assert frontmatter.load(parent).metadata["state"] == "done"


def test_malformed_recurrence_closure_legacy_compatible(tmp_path):
    path = write_task(
        tmp_path, state="active", recur="nonsense", next_action="old", wait="2099-01-01"
    )
    result = mutate_task(path, patch={"state": "done"})
    assert result.effective_state == "done"
    assert "completed" in result.post.metadata
    assert "next_action" not in result.post.metadata
    assert "wait" not in result.post.metadata


def test_fresh_claim_same_state_reassignment(tmp_path, monkeypatch):
    import gptodo.lifecycle as lifecycle
    from unittest.mock import patch

    path = write_task(tmp_path, state="active", assigned_to="bob", assigned_at="2026-01-01")
    monkeypatch.chdir(tmp_path)
    original = lifecycle.mutate_task

    def mutate(*args, **kwargs):
        original(path, patch={"assigned_to": "other", "assigned_at": "2026-01-02"})
        return original(*args, **kwargs)

    # The guard reads fresh state: a concurrent owner change is not stolen back.
    with patch("gptodo.lifecycle.mutate_task", side_effect=mutate):
        result = CliRunner().invoke(cli, ["claim", "task", "--agent", "bob"])
    assert result.exit_code != 0, result.output
    assert "owned by 'other'" in result.output
    assert frontmatter.load(path).metadata["assigned_to"] == "other"


def test_fresh_claim_same_state_forced_reassignment(tmp_path, monkeypatch):
    import gptodo.lifecycle as lifecycle
    from unittest.mock import patch

    path = write_task(tmp_path, state="active", assigned_to="bob", assigned_at="2026-01-01")
    monkeypatch.chdir(tmp_path)
    original = lifecycle.mutate_task

    def mutate(*args, **kwargs):
        original(path, patch={"assigned_to": "other", "assigned_at": "2026-01-02"})
        return original(*args, **kwargs)

    with patch("gptodo.lifecycle.mutate_task", side_effect=mutate):
        result = CliRunner().invoke(cli, ["claim", "task", "--agent", "bob", "--force"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path).metadata["assigned_to"] == "bob"
    assert frontmatter.load(path).metadata["assigned_at"] != "2026-01-01"


def test_expire_fresh_same_state_priority_blocks(tmp_path, monkeypatch):
    import gptodo.lifecycle as lifecycle
    from unittest.mock import patch

    path = write_task(tmp_path, state="todo", created="2000-01-01", priority="low")
    monkeypatch.chdir(tmp_path)
    original = lifecycle.mutate_task

    def mutate(*args, **kwargs):
        original(path, patch={"priority": "high"})
        return original(*args, **kwargs)

    with patch("gptodo.lifecycle.mutate_task", side_effect=mutate):
        result = CliRunner().invoke(cli, ["expire", "--days", "90", "--json"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path).metadata["state"] == "todo"
    assert '"count": 0' in result.output


def test_unblock_fresh_same_state_conditions_not_overwritten(tmp_path):
    write_task(tmp_path, "child", state="done")
    path = write_task(tmp_path, "parent", state="waiting", waiting_for="child")
    stale = load_tasks(tmp_path / "tasks")
    mutate_task(path, patch={"waiting_for": "operator approval", "priority": "high"})
    auto_unblock_tasks(["child"], stale, tmp_path / "tasks")
    assert frontmatter.load(path).metadata["waiting_for"] == "operator approval"
    assert frontmatter.load(path).metadata["priority"] == "high"


def _atomic_writer(path):
    for index in range(100):
        mutate_task(Path(path), patch={"counter": index, "payload": str(index) * 1000})


def test_unlocked_readers_never_observe_partial_yaml(tmp_path):
    path = write_task(tmp_path, counter=-1, payload="initial")
    with ProcessPoolExecutor(max_workers=1, mp_context=MP_CTX) as pool:
        writer = pool.submit(_atomic_writer, str(path))
        observations = 0
        while not writer.done():
            post = frontmatter.load(path)
            assert post.metadata["state"] == "todo"
            counter = post.metadata["counter"]
            if counter >= 0:
                assert post.metadata["payload"] == str(counter) * 1000
            observations += 1
        writer.result()
    assert observations > 0


def test_partial_unblock_preserves_unresolved_extensions(tmp_path):
    write_task(tmp_path, "child", state="done")
    condition = {
        "type": "comment",
        "ref": "org/repo#2",
        "pattern": "approved",
        "evidence": "retain",
    }
    path = write_task(
        tmp_path,
        "parent",
        state="waiting",
        waiting_for=[{"type": "task", "ref": "child"}, condition],
    )
    auto_unblock_tasks(["child"], load_tasks(tmp_path / "tasks"), tmp_path / "tasks")
    assert frontmatter.load(path).metadata["waiting_for"] == condition


def test_unblock_revoked_completion_preserves_blocker(tmp_path):
    child = write_task(tmp_path, "child", state="done")
    parent = write_task(tmp_path, "parent", state="waiting", waiting_for="child")
    stale = load_tasks(tmp_path / "tasks")
    mutate_task(child, patch={"state": "todo"}, force=True)
    assert not auto_unblock_tasks(["child"], stale, tmp_path / "tasks")
    assert frontmatter.load(parent).metadata["waiting_for"] == "child"


@pytest.mark.parametrize("missing_from_snapshot", [False, True])
def test_unblock_missing_completion_preserves_blocker(tmp_path, missing_from_snapshot):
    child = write_task(tmp_path, "child", state="done")
    parent = write_task(
        tmp_path, "parent", state="waiting", waiting_for="child", waiting_since="2026-01-01"
    )
    stale = load_tasks(tmp_path / "tasks")
    if missing_from_snapshot:
        stale = [task for task in stale if task.name != "child"]
    child.unlink()
    original = parent.read_bytes()

    assert not auto_unblock_tasks(["child"], stale, tmp_path / "tasks")
    assert parent.read_bytes() == original


@pytest.mark.parametrize(
    "initial,remote,target", [("waiting", "CLOSED", "done"), ("done", "OPEN", "todo")]
)
def test_sync_uses_completion_and_reopen_lifecycle(tmp_path, monkeypatch, initial, remote, target):
    from unittest.mock import patch

    path = write_task(
        tmp_path,
        state=initial,
        tracking="org/repo#1",
        completed="2026-01-01",
        next_action="old",
        waiting_for="review",
    )
    monkeypatch.chdir(tmp_path)
    with (
        patch("gptodo.cli.fetch_github_issue_state", return_value=remote),
        patch("gptodo.cli.fetch_github_issue_details", return_value={}),
    ):
        result = CliRunner().invoke(cli, ["sync", "--update", "--json"])
        rerun = CliRunner().invoke(cli, ["sync", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(rerun.output)["out_of_sync"] == 0, rerun.output
    post = frontmatter.load(path)
    assert post.metadata["state"] == target
    if target == "done":
        assert "next_action" not in post.metadata
        assert post.metadata["completed"] != "2026-01-01"
    else:
        assert "completed" not in post.metadata
    assert post.metadata["tracking"] == "org/repo#1"


def test_sync_closed_issue_does_not_advance_existing_recurrence_gate(tmp_path, monkeypatch):
    from unittest.mock import patch

    path = write_task(
        tmp_path,
        state="waiting",
        tracking="org/repo#1",
        recur="7d",
        wait="2099-01-01",
        wait_kind="machine",
        waiting_since="2026-01-01",
    )
    monkeypatch.chdir(tmp_path)
    before = path.read_bytes()
    with (
        patch("gptodo.cli.fetch_github_issue_state", return_value="CLOSED"),
        patch("gptodo.cli.fetch_github_issue_details", return_value={}),
    ):
        result = CliRunner().invoke(cli, ["sync", "--update", "--json"])

    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before


def test_sync_closed_issue_repairs_missing_recurrence_date(tmp_path, monkeypatch):
    from unittest.mock import patch

    path = write_task(tmp_path, state="waiting", tracking="org/repo#1", recur="7d")
    monkeypatch.chdir(tmp_path)
    with (
        patch("gptodo.cli.fetch_github_issue_state", return_value="CLOSED"),
        patch("gptodo.cli.fetch_github_issue_details", return_value={}),
    ):
        result = CliRunner().invoke(cli, ["sync", "--update", "--json"])
    assert result.exit_code == 0, result.output
    post = frontmatter.load(path)
    assert post.metadata["state"] == "waiting"
    assert post.metadata.get("wait")
    assert post.metadata["wait_kind"] == "machine"
    assert "waiting_for" not in post.metadata
    before = path.read_bytes()
    with (
        patch("gptodo.cli.fetch_github_issue_state", return_value="CLOSED"),
        patch("gptodo.cli.fetch_github_issue_details", return_value={}),
    ):
        result = CliRunner().invoke(cli, ["sync", "--update", "--json"])
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize("reverse_order", [False, True])
def test_removing_recur_keeps_machine_date_releasable(tmp_path, monkeypatch, reverse_order):
    from gptodo.utils import task_has_waiting_blocker, task_is_waiting_for_date

    path = write_task(
        tmp_path,
        state="waiting",
        recur="7d",
        wait="2025-01-01",
        wait_kind="machine",
        waiting_since="2025-01-01",
    )
    monkeypatch.chdir(tmp_path)
    assignments = [("recur", "none"), ("wait", "2025-06-15")]
    if reverse_order:
        assignments.reverse()
    args = ["edit", "task"]
    for field, value in assignments:
        args.extend(["--set", field, value])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    post = frontmatter.load(path)
    assert "recur" not in post.metadata
    assert post.metadata["state"] == "waiting"
    task = load_tasks(tmp_path / "tasks")[0]
    assert not task_is_waiting_for_date(task)
    assert not task_has_waiting_blocker(task)
    assert "waiting_for" not in post.metadata
    assert post.metadata["wait_kind"] == "machine"


def test_terminal_alias_reopen_clears_completed(tmp_path):
    path = write_task(tmp_path, state="done", completed="2026-01-01")
    result = mutate_task(path, patch={"state": "new"}, force=True)
    assert result.effective_state == "backlog"
    assert "completed" not in result.post.metadata


def test_cli_stale_open_snapshot_cannot_reopen_fresh_terminal(tmp_path, monkeypatch):
    import gptodo.lifecycle as lifecycle
    from unittest.mock import patch

    path = write_task(tmp_path)
    monkeypatch.chdir(tmp_path)
    original = lifecycle.mutate_task

    def mutate(*args, **kwargs):
        original(path, patch={"state": "done"})
        return original(*args, **kwargs)

    with patch("gptodo.lifecycle.mutate_task", side_effect=mutate):
        result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "active"])
    assert result.exit_code == 1
    assert frontmatter.load(path).metadata["state"] == "done"


@pytest.mark.parametrize("error", [OSError("replace failed"), FileNotFoundError("gone")])
def test_batch_edit_drains_committed_effects_on_write_error(tmp_path, monkeypatch, error):
    import gptodo.lifecycle as lifecycle

    first = write_task(tmp_path, "first")
    second = write_task(tmp_path, "second")
    monkeypatch.chdir(tmp_path)
    original = lifecycle.mutate_task
    effects = []

    def mutate(path, *args, **kwargs):
        if path == second:
            raise error
        return original(path, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "mutate_task", mutate)
    monkeypatch.setattr(lifecycle, "run_completion_effects", effects.append)
    result = CliRunner().invoke(cli, ["edit", "first", "second", "--set", "state", "done"])
    assert result.exit_code != 0
    assert frontmatter.load(first).metadata["state"] == "done"
    assert frontmatter.load(second).metadata["state"] == "todo"
    assert effects == [first]


@pytest.mark.parametrize("unreadable", ["metadata", "yaml"])
def test_expire_skips_candidate_that_becomes_unreadable(tmp_path, monkeypatch, unreadable):
    import gptodo.lifecycle as lifecycle

    first = write_task(tmp_path, "first", created="2000-01-01", priority="low")
    second = write_task(tmp_path, "second", created="2000-01-02", priority="low")
    import os

    for path in (first, second):
        os.utime(path, (946857600, 946857600))  # last touched in January 2000
    monkeypatch.chdir(tmp_path)
    original = lifecycle.mutate_task
    damaged = "---\nstate: todo\ncreated: 2000-01-01\n---\n# First\n"
    if unreadable == "yaml":
        damaged = "---\nstate: [\n---\n# First\n"
    else:
        import importlib

        cli_module = importlib.import_module("gptodo.cli")
        original_load = cli_module.load_tasks

        def load(*args, **kwargs):
            if kwargs.get("single_file") == first:
                return []
            return original_load(*args, **kwargs)

        monkeypatch.setattr(cli_module, "load_tasks", load)

    def mutate(path, *args, **kwargs):
        if path == first:
            first.write_text(damaged)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "mutate_task", mutate)
    result = CliRunner().invoke(cli, ["expire", "--days", "90", "--json"])
    assert result.exit_code == 0, result.output
    assert first.read_text() == damaged
    assert frontmatter.load(second).metadata["state"] == "expired"
    assert '"count": 1' in result.output


def test_library_bool_failure_contract(tmp_path):
    assert not update_task_state(tmp_path / "missing.md", "done")
    path = write_task(tmp_path)
    before = path.read_bytes()
    assert not update_task_state(path, None)
    assert not update_task_state(path, "invalid")
    assert path.read_bytes() == before


def test_edit_archived_path_never_writes_the_live_namesake(tmp_path, monkeypatch):
    """An archive path is not resolved to the live task of the same name (#3071)."""
    live = write_task(tmp_path, "deploy", priority="low")
    archive = tmp_path / "tasks" / "archive"
    archive.mkdir()
    archived = archive / "deploy.md"
    archived.write_text(live.read_text())
    live_before, archived_before = live.read_text(), archived.read_text()
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        cli, ["edit", "tasks/archive/deploy.md", "--set", "priority", "high"]
    )

    assert result.exit_code != 0
    assert "Task not found" in result.output
    assert live.read_text() == live_before
    assert archived.read_text() == archived_before


@pytest.mark.parametrize("ref", ["deploy.md", "tasks/deploy.md"])
def test_edit_live_task_by_filename_or_path(tmp_path, monkeypatch, ref):
    """A bare filename and a path to the live file both still resolve."""
    live = write_task(tmp_path, "deploy", priority="low")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", ref, "--set", "priority", "high"])

    assert result.exit_code == 0, result.output
    assert frontmatter.load(live).metadata["priority"] == "high"


def test_mutate_bom_task_edits_metadata_in_place(tmp_path):
    """Editing a BOM task keeps its metadata, not a second frontmatter (#3073)."""
    path = tmp_path / "b.md"
    path.write_text(
        "﻿---\nstate: active\ncreated: 2026-12-01\npriority: low\ndepends:\n- a\n---\n# B\n",
        encoding="utf-8",
    )

    mutate_task(path, patch={"priority": "high"})

    text = path.read_text(encoding="utf-8")
    assert text.count("---\n") == 2
    meta = frontmatter.load(path).metadata
    assert meta["state"] == "active"
    assert meta["priority"] == "high"
    assert meta["depends"] == ["a"]
    assert str(meta["created"]) == "2026-12-01"


def test_edit_remove_matches_yaml_typed_list_items(tmp_path, monkeypatch):
    """--remove finds items YAML loaded as int/bool, without True matching 1 (#3080)."""
    path = write_task(tmp_path)
    path.write_text(path.read_text().replace("state: todo", "state: todo\ntags: [2026, on, 1, x]"))
    monkeypatch.chdir(tmp_path)

    for item in ("2026", "on"):
        result = CliRunner().invoke(cli, ["edit", "task", "--remove", "tag", item])
        assert result.exit_code == 0, result.output

    assert frontmatter.load(path).metadata["tags"] == [1, "x"]


def test_edit_add_to_list_of_mappings(tmp_path, monkeypatch):
    """--add appends to a list holding mappings instead of crashing (#3079)."""
    path = write_task(tmp_path)
    path.write_text(
        path.read_text().replace("state: todo", "state: todo\nrelated:\n- url: https://e.x/1")
    )
    monkeypatch.chdir(tmp_path)

    for _ in range(2):
        result = CliRunner().invoke(cli, ["edit", "task", "--add", "related", "y"])
        assert result.exit_code == 0, result.output

    assert frontmatter.load(path).metadata["related"] == [{"url": "https://e.x/1"}, "y"]


@pytest.mark.parametrize("value", ["2026-02-30", "2026-13-01", "["])
def test_edit_remove_invalid_yaml_scalar_is_noop(tmp_path, monkeypatch, value):
    """Invalid YAML/date CLI strings do not crash on non-string list items."""
    path = write_task(tmp_path)
    path.write_text(path.read_text().replace("state: todo", "state: todo\ntags: [2026, infra]"))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "task", "--remove", "tag", value])

    assert result.exit_code == 0, result.output
    assert frontmatter.load(path).metadata["tags"] == [2026, "infra"]


@pytest.mark.parametrize("value", ["2026", "on", "2026-01-01"])
def test_edit_add_deduplicates_yaml_typed_list_items(tmp_path, monkeypatch, value):
    """Adding an existing YAML-typed item uses the same identity as removal."""
    path = write_task(tmp_path)
    path.write_text(path.read_text().replace("state: todo", f"state: todo\ntags: [{value}, infra]"))
    before = frontmatter.load(path).metadata["tags"]
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "task", "--add", "tag", value])

    assert result.exit_code == 0, result.output
    assert frontmatter.load(path).metadata["tags"] == before


@pytest.mark.parametrize("items", ['2026, "2026"', '"2026", 2026'])
def test_edit_add_preserves_distinct_stored_scalar_types(tmp_path, monkeypatch, items):
    """Selector matching must not normalize unrelated existing quoted entries."""
    path = write_task(tmp_path)
    path.write_text(path.read_text().replace("state: todo", f"state: todo\ntags: [{items}]"))
    before = frontmatter.load(path).metadata["tags"]
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "task", "--add", "tag", "infra"])

    assert result.exit_code == 0, result.output
    assert frontmatter.load(path).metadata["tags"] == before + ["infra"]


@pytest.mark.parametrize("op", ["add", "remove"])
def test_edit_yaml_nan_list_item(tmp_path, monkeypatch, op):
    """NaN selectors address existing YAML floats despite NaN != NaN."""
    import math

    path = write_task(tmp_path)
    path.write_text(path.read_text().replace("state: todo", "state: todo\ntags: [.nan, infra]"))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "task", f"--{op}", "tag", ".nan"])

    assert result.exit_code == 0, result.output
    tags = frontmatter.load(path).metadata["tags"]
    if op == "remove":
        assert tags == ["infra"]
    else:
        assert len(tags) == 2
        assert math.isnan(tags[0])
        assert tags[1] == "infra"


@pytest.mark.parametrize("terminal", ["done", "cancelled"])
def test_terminal_dependency_releases_dependent(tmp_path, terminal):
    """Both done and cancelled on a dependency release a waiting dependent.

    Regression for gptme/gptme-contrib#3905: cancelling a dependency left the
    tasks waiting for it stuck, while finishing it released them.
    """
    write_task(tmp_path, name="dep", state="todo")
    dependent = write_task(
        tmp_path,
        name="waiter",
        state="waiting",
        requires=["dep"],
        waiting_for="dep",
        waiting_since="2026-01-01",
    )
    mutate_task(tmp_path / "tasks" / "dep.md", patch={"state": terminal})
    post = frontmatter.load(dependent)
    assert post.metadata["state"] == "todo", f"{terminal} should release the dependent"
    assert "dep" not in str(post.metadata.get("waiting_for") or "")


def test_fan_in_releases_when_one_dep_cancelled_and_other_done(tmp_path):
    """waiting_for [dep, dep2]: cancel dep, finish dep2 -> dependent releases.

    Before the fix, cancelling dep neither released the dependent nor let a
    later completion of dep2 release it (dep stayed an unmet terminal gate).
    """
    write_task(tmp_path, name="dep", state="todo")
    write_task(tmp_path, name="dep2", state="todo")
    dependent = write_task(
        tmp_path,
        name="waiter",
        state="waiting",
        requires=["dep", "dep2"],
        waiting_for=["dep", "dep2"],
        waiting_since="2026-01-01",
    )
    mutate_task(tmp_path / "tasks" / "dep.md", patch={"state": "cancelled"})
    assert frontmatter.load(dependent).metadata["state"] == "waiting"
    mutate_task(tmp_path / "tasks" / "dep2.md", patch={"state": "done"})
    assert frontmatter.load(dependent).metadata["state"] == "todo"


@pytest.mark.parametrize("terminal", ["done", "cancelled"])
def test_edit_command_releases_dependent(tmp_path, monkeypatch, terminal):
    """`gptodo edit` runs the effects itself, so mutate_task's own tests miss it (#3905)."""
    write_task(tmp_path, name="dep", state="todo")
    dependent = write_task(
        tmp_path,
        name="waiter",
        state="waiting",
        requires=["dep"],
        waiting_for="dep",
        waiting_since="2026-01-01",
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["edit", "dep", "--set", "state", terminal])

    assert result.exit_code == 0, result.output
    assert frontmatter.load(dependent).metadata["state"] == "todo"


def test_edit_command_fan_in_with_one_cancelled_dependency(tmp_path, monkeypatch):
    for name in ("dep", "dep2"):
        write_task(tmp_path, name=name, state="todo")
    dependent = write_task(
        tmp_path,
        name="waiter",
        state="waiting",
        requires=["dep", "dep2"],
        waiting_for=["dep", "dep2"],
        waiting_since="2026-01-01",
    )
    monkeypatch.chdir(tmp_path)

    for name, state, expected in (("dep", "cancelled", "waiting"), ("dep2", "done", "todo")):
        result = CliRunner().invoke(cli, ["edit", name, "--set", "state", state])
        assert result.exit_code == 0, result.output
        assert frontmatter.load(dependent).metadata["state"] == expected


@pytest.mark.parametrize("state", ["backlog", "todo", "active", "waiting"])
def test_sync_open_issue_matches_every_queue_state(tmp_path, monkeypatch, state):
    import json
    from unittest.mock import patch

    write_task(tmp_path, state=state, tracking="org/repo#1")
    monkeypatch.chdir(tmp_path)
    with (
        patch("gptodo.cli.fetch_github_issue_state", return_value="OPEN"),
        patch("gptodo.cli.fetch_github_issue_details", return_value={}),
    ):
        result = CliRunner().invoke(cli, ["sync", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["out_of_sync"] == 0, result.stdout
