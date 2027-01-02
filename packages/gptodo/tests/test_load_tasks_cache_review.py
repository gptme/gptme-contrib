"""Regressions for review findings on cache fallback and caller path spelling."""

from datetime import datetime
from pathlib import Path
import pickle

import pytest

from gptodo import utils
from gptodo.load_cache import cache_path_for
from gptodo.utils import load_tasks

from .test_load_tasks_cache import _enable_cache, _settle, _write_task


@pytest.mark.parametrize("field,value", [(6, "not a task"), (7, "not a boolean")])
def test_malformed_entry_reparses_instead_of_dropping_task(
    tmp_path: Path, monkeypatch, field, value
) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    assert len(load_tasks(tasks)) == 1
    cache = cache_path_for(tasks, False)
    payload = pickle.loads(cache.read_bytes())
    key, entry = next(iter(payload["entries"].items()))
    changed = list(entry)
    changed[field] = value
    payload["entries"][key] = tuple(changed)
    cache.write_bytes(pickle.dumps(payload))

    calls = []
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load

    def counted(path):
        calls.append(path)
        return real_load(path)

    monkeypatch.setattr(frontmatter, "load", counted)
    errors = []
    result = load_tasks(tasks, errors_out=errors)
    assert [(t.name, t.state) for t in result] == [("alpha", "todo")]
    assert errors == []
    assert calls == [alpha]


def test_alternate_directory_spellings_hit_and_preserve_task_paths(
    tmp_path: Path, monkeypatch
) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    alias = tmp_path / "alias"
    alias.symlink_to(tasks, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    assert load_tasks(Path("tasks"))[0].path == Path("tasks/alpha.md")

    frontmatter = utils._get_frontmatter()

    def unexpected(path):
        pytest.fail(f"cache miss for alternate spelling: {path}")

    monkeypatch.setattr(frontmatter, "load", unexpected)
    for directory in (tasks, alias, Path("tasks"), Path("alias")):
        result = load_tasks(directory)
        assert len(result) == 1
        assert result[0].path == directory / "alpha.md"
        assert result[0].path.read_text() == alpha.read_text()
        assert result[0].state == "todo"


@pytest.mark.parametrize("cached", [False, True])
def test_fallback_modified_uses_post_parse_stat(tmp_path: Path, monkeypatch, cached) -> None:
    _enable_cache(monkeypatch, tmp_path)
    if not cached:
        monkeypatch.setenv("GPTODO_NO_CACHE", "1")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    old_mtime = alpha.stat().st_mtime
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load

    def concurrent_write(path):
        # The real reader sees an edit made after the initial cache stat.
        _write_task(path, state="done")
        return real_load(path)

    monkeypatch.setattr(frontmatter, "load", concurrent_write)
    result = load_tasks(tasks)
    assert result[0].state == "done"
    assert alpha.stat().st_mtime != old_mtime
    assert result[0].modified == datetime.fromtimestamp(alpha.stat().st_mtime)
    if cached:
        # Never tag the pre-read data with a newer identity: that would hide a
        # write made after reading. Keep the pre-read observation in the entry.
        payload = pickle.loads(cache_path_for(tasks, False).read_bytes())
        entry = next(iter(payload["entries"].values()))
        assert entry[2] != alpha.stat().st_mtime_ns


@pytest.mark.parametrize("count_subtasks", [False, True])
def test_caller_mutation_after_return_does_not_rewrite_cache(
    tmp_path: Path, monkeypatch, count_subtasks
) -> None:
    """The cache is written before load_store_tasks or a command mutates tasks."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    load_tasks(tasks, include_subtasks=False)
    # Alpha hits while a new beta causes the same invocation to write a cache.
    _write_task(tasks / "beta.md")
    loaded = load_tasks(tasks, include_subtasks=False)
    loaded[0].store = "caller-specific"
    loaded[0].tags.append("caller-specific")
    loaded[0].metadata["caller-specific"] = True
    if count_subtasks:
        utils.fill_subtask_counts(loaded)
        assert loaded[0].subtasks.total == 2
    again = load_tasks(tasks, include_subtasks=False)
    assert all(t.store is None and t.subtasks.total == 0 for t in again)
    assert all(
        "caller-specific" not in t.tags and "caller-specific" not in t.metadata for t in again
    )


def test_recent_entry_is_reparsed_once_after_settling(tmp_path: Path, monkeypatch) -> None:
    """A frozen racy observation cannot age into trust; the next parse can."""
    from gptodo import load_cache

    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    observed = alpha.stat().st_mtime_ns
    monkeypatch.setattr(load_cache.time, "time_ns", lambda: observed)
    assert len(load_tasks(tasks)) == 1
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load
    calls = []

    def counted(path):
        calls.append(path)
        return real_load(path)

    monkeypatch.setattr(frontmatter, "load", counted)
    monkeypatch.setattr(load_cache.time, "time_ns", lambda: observed + 3_000_000_000)
    assert len(load_tasks(tasks)) == 1
    assert calls == [alpha]  # Intentional reparse of the original racy snapshot.
    calls.clear()
    assert len(load_tasks(tasks)) == 1
    assert calls == []  # Not an every-other-invocation reparse loop.


def test_cache_is_bypassed_without_uid_ownership_checks(tmp_path: Path, monkeypatch) -> None:
    """Platforms without getuid cannot establish the pickle's trust boundary."""
    from gptodo import load_cache

    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    assert len(load_tasks(tasks)) == 1
    cache = cache_path_for(tasks, False)
    original = cache.read_bytes()
    monkeypatch.delattr(load_cache.os, "getuid")
    deserialized = []
    real_loads = load_cache.pickle.loads

    def counted(data):
        deserialized.append(True)
        return real_loads(data)

    monkeypatch.setattr(load_cache.pickle, "loads", counted)
    assert load_cache.read_cache(cache) == {}
    _write_task(alpha, state="done")
    assert load_tasks(tasks)[0].state == "done"
    assert deserialized == []
    assert cache.read_bytes() == original  # No useless cache write either.


def test_group_writable_cache_is_not_deserialized(tmp_path: Path, monkeypatch) -> None:
    from gptodo import load_cache

    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    assert len(load_tasks(tasks)) == 1
    cache = cache_path_for(tasks, False)
    cache.chmod(0o660)
    deserialized = []

    def unexpected(data):
        deserialized.append(True)
        return {}

    monkeypatch.setattr(load_cache.pickle, "loads", unexpected)
    assert load_cache.read_cache(cache) == {}
    assert deserialized == []
    assert load_tasks(tasks)[0].state == "todo"
    assert deserialized == []
