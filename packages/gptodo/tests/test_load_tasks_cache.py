"""Tests for the (mtime_ns, size, ctime_ns) metadata cache in load_tasks."""

from __future__ import annotations

import os
from pathlib import Path

from gptodo.load_cache import cache_path_for
from gptodo.utils import SubtaskCount, load_tasks


def _write_task(
    path: Path, state: str = "todo", body: str = "- [ ] step 1\n- [x] step 2\n"
) -> None:
    path.write_text(
        f"---\nstate: {state}\ncreated: 2027-01-01\npriority: medium\n---\n\n# {path.stem}\n\n{body}",
        encoding="utf-8",
    )


def test_load_tasks_cache_hit_skips_reparse(tmp_path: Path, monkeypatch) -> None:
    cache_home = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.delenv("GPTODO_NO_CACHE", raising=False)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md", state="todo")
    _write_task(tasks_dir / "beta.md", state="done")

    first = load_tasks(tasks_dir)
    assert [t.name for t in first] == ["alpha", "beta"]
    assert first[0].subtasks == SubtaskCount(1, 2, 0)

    # Second call should hit cache without calling frontmatter.load
    import gptodo.utils as utils_mod

    def _fail_load(_path: Path):
        raise AssertionError("frontmatter.load should not be called on cache hit")

    class _BoomFrontmatter:
        load = staticmethod(_fail_load)

    monkeypatch.setattr(utils_mod, "_get_frontmatter", lambda: _BoomFrontmatter)

    second = load_tasks(tasks_dir)
    assert [t.name for t in second] == ["alpha", "beta"]
    assert second[0].state == "todo"
    assert second[0].subtasks == SubtaskCount(1, 2, 0)
    assert second[1].state == "done"


def test_load_tasks_cache_invalidation_on_edit_and_delete(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("GPTODO_NO_CACHE", raising=False)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    beta = tasks_dir / "beta.md"
    _write_task(alpha, state="todo")
    _write_task(beta, state="backlog")

    assert [t.state for t in load_tasks(tasks_dir)] == ["todo", "backlog"]

    # Edit alpha (different size + bumped mtime)
    _write_task(alpha, state="active", body="- [x] step 1\n- [x] step 2\n- [ ] step 3\n")
    st = alpha.stat()
    os.utime(alpha, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    updated = load_tasks(tasks_dir)
    assert [(t.name, t.state, t.subtasks) for t in updated] == [
        ("alpha", "active", SubtaskCount(2, 3, 0)),
        ("beta", "backlog", SubtaskCount(1, 2, 0)),
    ]

    # Delete beta
    beta.unlink()
    after_delete = load_tasks(tasks_dir)
    assert [t.name for t in after_delete] == ["alpha"]


def test_load_tasks_cache_include_subtasks_interop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("GPTODO_NO_CACHE", raising=False)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md", state="todo")

    # Populate without subtasks first
    no_sub = load_tasks(tasks_dir, include_subtasks=False)
    assert no_sub[0].subtasks == SubtaskCount(0, 0, 0)

    # Requesting subtasks must re-parse and populate them
    with_sub = load_tasks(tasks_dir, include_subtasks=True)
    assert with_sub[0].subtasks == SubtaskCount(1, 2, 0)

    # Subsequent include_subtasks=False reuses the entry and zeroes subtasks
    no_sub_again = load_tasks(tasks_dir, include_subtasks=False)
    assert no_sub_again[0].subtasks == SubtaskCount(0, 0, 0)


def test_load_tasks_corrupt_cache_falls_back(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("GPTODO_NO_CACHE", raising=False)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md", state="todo")

    cache_path = cache_path_for(tasks_dir, recursive=False)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(b"not a valid pickle")

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    assert tasks[0].name == "alpha"
    assert tasks[0].state == "todo"


def test_load_tasks_no_cache_env_bypasses_cache(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GPTODO_NO_CACHE", "1")

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md", state="todo")

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    cache_path = cache_path_for(tasks_dir, recursive=False)
    assert not cache_path.exists()
