"""Content identity must not depend on the filesystem's timestamp clock."""

from pathlib import Path

from gptodo import utils
from gptodo.utils import load_tasks

from .test_load_tasks_cache import (
    _enable_cache,
    _freeze_stat,
    _settle,
    _write_task,
    needs_cache,
)


@needs_cache
def test_unchanged_stat_rewrite_after_a_proven_hit(tmp_path: Path, monkeypatch) -> None:
    """An SMB clock behind the observer can make an old stat appear settled."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    original_stat = alpha.stat()
    assert load_tasks(tasks)[0].state == "todo"
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load
    parsed = []

    def counted(source):
        parsed.append(True)
        return real_load(source)

    monkeypatch.setattr(frontmatter, "load", counted)
    assert load_tasks(tasks)[0].state == "todo"
    assert parsed == []  # Prove this is a hit, not a cold/racy miss.
    _write_task(alpha, state="done")
    assert alpha.stat().st_size == original_stat.st_size
    _freeze_stat(monkeypatch, alpha, original_stat)
    assert load_tasks(tasks)[0].state == "done"
    assert parsed == [True]
    parsed.clear()
    assert load_tasks(tasks)[0].state == "done"
    assert parsed == []


@needs_cache
def test_parse_uses_the_hashed_snapshot_not_a_second_read(tmp_path: Path, monkeypatch) -> None:
    """A writer between the content read and YAML parse cannot poison the cache."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load

    def concurrent_write(source):
        _write_task(alpha, state="done")
        return real_load(source)

    monkeypatch.setattr(frontmatter, "load", concurrent_write)
    assert load_tasks(tasks)[0].state == "todo"  # The snapshot actually read.
    monkeypatch.setattr(frontmatter, "load", real_load)
    assert load_tasks(tasks)[0].state == "done"
    assert load_tasks(tasks)[0].state == "done"


@needs_cache
def test_older_writer_cannot_restore_stale_tasks(tmp_path: Path, monkeypatch) -> None:
    """Last-writer-wins can evict a newer entry, but not validate stale content."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    _settle(alpha)
    original_stat = alpha.stat()
    real_write = utils.write_cache

    def delayed_write(cache_path, entries, zone):
        # Process B commits newer metadata before process A's old snapshot.
        _write_task(alpha, state="done")
        _freeze_stat(monkeypatch, alpha, original_stat)
        monkeypatch.setattr(utils, "write_cache", real_write)
        assert load_tasks(tasks)[0].state == "done"
        real_write(cache_path, entries, zone)

    monkeypatch.setattr(utils, "write_cache", delayed_write)
    assert load_tasks(tasks)[0].state == "todo"
    assert load_tasks(tasks)[0].state == "done"
    assert load_tasks(tasks)[0].state == "done"


def test_recursive_and_shallow_scopes_do_not_drop_tasks(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    nested = tasks / "nested"
    nested.mkdir()
    excluded = tasks / "templates"
    excluded.mkdir()
    _write_task(tasks / "alpha.md")
    _write_task(nested / "beta.md", state="done")
    _write_task(excluded / "template.md")
    from gptodo.load_cache import cache_path_for

    assert cache_path_for(tasks, False) != cache_path_for(tasks, True)
    for recursive in (True, False, True, False):
        cached = load_tasks(tasks, recursive=recursive)
        monkeypatch.setenv("GPTODO_NO_CACHE", "1")
        uncached = load_tasks(tasks, recursive=recursive)
        monkeypatch.delenv("GPTODO_NO_CACHE")
        from dataclasses import asdict

        assert [asdict(t) for t in cached] == [asdict(t) for t in uncached]
        assert [t.name for t in cached] == (["alpha", "beta"] if recursive else ["alpha"])


def test_timestamp_only_edit_refreshes_fallback_dates(tmp_path: Path, monkeypatch) -> None:
    """The hash covers bytes; timestamp fallbacks still need their own identity."""
    import os
    from datetime import datetime

    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    before = load_tasks(tasks)[0]
    stats = alpha.stat()
    os.utime(alpha, ns=(stats.st_atime_ns, stats.st_mtime_ns + 5_000_000_000))
    after = load_tasks(tasks)[0]
    assert after.modified != before.modified
    assert after.modified == datetime.fromtimestamp(alpha.stat().st_mtime)


def test_bom_crlf_cached_and_uncached_match(tmp_path: Path, monkeypatch) -> None:
    from dataclasses import asdict

    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "alpha.md").write_bytes(
        b"\xef\xbb\xbf---\r\nstate: todo\r\ncreated: 2027-01-01\r\n---\r\n# Alpha\r\n- [ ] step\r\n"
    )
    first = load_tasks(tasks)
    hit = load_tasks(tasks)
    monkeypatch.setenv("GPTODO_NO_CACHE", "1")
    uncached = load_tasks(tasks)
    assert len(first) == len(hit) == len(uncached) == 1
    assert [asdict(t) for t in first] == [asdict(t) for t in hit] == [asdict(t) for t in uncached]


@needs_cache
def test_lost_cache_entries_recover_once_not_permanently(tmp_path: Path, monkeypatch) -> None:
    """A partial-view writer can cost a reparse, but cannot hide task files."""
    import pickle
    from gptodo.load_cache import cache_path_for

    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for name in ("alpha", "beta"):
        path = tasks / f"{name}.md"
        _write_task(path)
        _settle(path)
    assert len(load_tasks(tasks)) == 2
    cache = cache_path_for(tasks, False)
    payload = pickle.loads(cache.read_bytes())
    del payload["entries"]["alpha.md"]  # The exact result of a partial-view writer.
    cache.write_bytes(pickle.dumps(payload))
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load
    parsed = []

    def counted(source):
        parsed.append(True)
        return real_load(source)

    monkeypatch.setattr(frontmatter, "load", counted)
    assert [t.name for t in load_tasks(tasks)] == ["alpha", "beta"]
    assert parsed == [True]  # Only the evicted alpha is parsed.
    parsed.clear()
    assert [t.name for t in load_tasks(tasks)] == ["alpha", "beta"]
    assert parsed == []  # Both are warm again; there is no permanent eviction.
