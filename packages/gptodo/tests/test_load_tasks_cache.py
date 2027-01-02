"""Tests for the load_tasks metadata cache.

Freshness is ``(st_dev, st_ino, st_mtime_ns, st_size, st_ctime_ns)`` plus a
coarse-timestamp racy window. ``state: todo`` and ``state: done`` are the same
length, which is what a scripted status flip writes.
"""

from __future__ import annotations

import os
import pickle
import time
from pathlib import Path
from types import SimpleNamespace

from gptodo.load_cache import cache_path_for
from gptodo.utils import SubtaskCount, load_tasks

# Far enough behind the cache file that the 2s FAT/SMB racy window cannot
# explain a hit or a miss.
_SETTLED_NS = 10 * 24 * 60 * 60 * 1_000_000_000


def _write_task(
    path: Path, state: str = "todo", body: str = "- [ ] step 1\n- [x] step 2\n"
) -> None:
    path.write_text(
        f"---\nstate: {state}\ncreated: 2027-01-01\npriority: medium\n---\n\n# {path.stem}\n\n{body}",
        encoding="utf-8",
    )


def _settle(path: Path) -> None:
    """Move mtime outside the coarse-timestamp racy window. ctime follows utime."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, time.time_ns() - _SETTLED_NS))


def _enable_cache(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("GPTODO_NO_CACHE", raising=False)


def _freeze_stat(monkeypatch, path: Path, forged) -> None:
    """Report ``forged`` for ``path.stat()``. Other paths, including the cache file, stay real."""
    real_stat = Path.stat
    target = os.fspath(path)

    def fake(self: Path, *, follow_symlinks: bool = True):
        if os.fspath(self) == target:
            return forged
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", fake)


def _stat_like(st, **overrides):
    names = (
        "st_mode",
        "st_ino",
        "st_dev",
        "st_nlink",
        "st_uid",
        "st_gid",
        "st_size",
        "st_atime",
        "st_mtime",
        "st_ctime",
        "st_atime_ns",
        "st_mtime_ns",
        "st_ctime_ns",
    )
    data = {name: getattr(st, name) for name in names}
    data.update(overrides)
    return SimpleNamespace(**data)


def test_load_tasks_cache_hit_skips_reparse(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    beta = tasks_dir / "beta.md"
    _write_task(alpha, state="todo")
    _write_task(beta, state="done")
    _settle(alpha)
    _settle(beta)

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
    _enable_cache(monkeypatch, tmp_path)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    beta = tasks_dir / "beta.md"
    _write_task(alpha, state="todo")
    _write_task(beta, state="backlog")
    _settle(alpha)
    _settle(beta)

    assert [t.state for t in load_tasks(tasks_dir)] == ["todo", "backlog"]

    import gptodo.utils as utils_mod

    frontmatter = utils_mod._get_frontmatter()
    real_load = frontmatter.load
    parsed = []

    def counted(path):
        parsed.append(path)
        return real_load(path)

    monkeypatch.setattr(frontmatter, "load", counted)
    assert len(load_tasks(tasks_dir)) == 2
    assert parsed == []  # Both initial entries are real hits, not racy misses.

    # Edit alpha (different size + bumped mtime)
    _write_task(alpha, state="active", body="- [x] step 1\n- [x] step 2\n- [ ] step 3\n")
    st = alpha.stat()
    os.utime(alpha, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    updated = load_tasks(tasks_dir)
    assert [(t.name, t.state, t.subtasks) for t in updated] == [
        ("alpha", "active", SubtaskCount(2, 3, 0)),
        ("beta", "backlog", SubtaskCount(1, 2, 0)),
    ]

    assert parsed == [alpha]  # The unchanged beta was served from cache.

    # Delete beta
    beta.unlink()
    after_delete = load_tasks(tasks_dir)
    assert [t.name for t in after_delete] == ["alpha"]
    payload = pickle.loads(cache_path_for(tasks_dir, False).read_bytes())
    assert set(payload["entries"]) == {"alpha.md"}


def test_load_tasks_cache_include_subtasks_interop(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    path = tasks_dir / "alpha.md"
    _write_task(path, state="todo")
    _settle(path)

    # Populate without subtasks first
    no_sub = load_tasks(tasks_dir, include_subtasks=False)
    assert no_sub[0].subtasks == SubtaskCount(0, 0, 0)

    # Requesting subtasks must re-parse and populate them
    with_sub = load_tasks(tasks_dir, include_subtasks=True)
    assert with_sub[0].subtasks == SubtaskCount(1, 2, 0)

    # Subsequent include_subtasks=False reuses the entry and zeroes subtasks
    import gptodo.utils as utils_mod

    def _fail_load(_path: Path):
        raise AssertionError("include_subtasks=False should reuse the cached entry")

    class _BoomFrontmatter:
        load = staticmethod(_fail_load)

    monkeypatch.setattr(utils_mod, "_get_frontmatter", lambda: _BoomFrontmatter)

    no_sub_again = load_tasks(tasks_dir, include_subtasks=False)
    assert no_sub_again[0].subtasks == SubtaskCount(0, 0, 0)


def test_load_tasks_corrupt_cache_falls_back(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)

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


def test_load_tasks_same_tick_same_length_rewrite_rereads(tmp_path: Path, monkeypatch) -> None:
    """In-place ``todo`` → ``done`` with an unchanged stat must not stay ``todo``.

    ``len("todo") == len("done")``. On a coarse tick the kernel reports the
    same mtime, size, ctime and inode for that rewrite. ``gptodo ready`` then
    reloads the dependency and would keep the dependent blocked.
    """
    assert len("todo") == len("done")
    _enable_cache(monkeypatch, tmp_path)

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    cached_stat = alpha.stat()
    assert load_tasks(tasks_dir)[0].state == "todo"

    _write_task(alpha, state="done")
    assert alpha.stat().st_size == cached_stat.st_size
    _freeze_stat(monkeypatch, alpha, cached_stat)

    assert load_tasks(tasks_dir)[0].state == "done"


def test_load_tasks_new_inode_same_coarse_stat_rereads(tmp_path: Path, monkeypatch) -> None:
    """A temp-file rename keeps coarse timestamps and size, and takes a new inode."""
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    _settle(alpha)
    cached_stat = alpha.stat()
    assert load_tasks(tasks_dir)[0].state == "todo"

    _write_task(alpha, state="done")
    assert alpha.stat().st_size == cached_stat.st_size
    _freeze_stat(monkeypatch, alpha, _stat_like(cached_stat, st_ino=cached_stat.st_ino + 1))
    assert load_tasks(tasks_dir)[0].state == "done"


def test_load_tasks_new_device_same_coarse_stat_rereads(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    _settle(alpha)
    cached_stat = alpha.stat()
    assert load_tasks(tasks_dir)[0].state == "todo"

    _write_task(alpha, state="done")
    assert alpha.stat().st_size == cached_stat.st_size
    _freeze_stat(monkeypatch, alpha, _stat_like(cached_stat, st_dev=cached_stat.st_dev + 1))
    assert load_tasks(tasks_dir)[0].state == "done"


def test_load_tasks_reparse_when_parser_fingerprint_changes(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    _settle(alpha)
    assert load_tasks(tasks_dir)[0].state == "todo"

    cache_path = cache_path_for(tasks_dir, recursive=False)
    payload = pickle.loads(cache_path.read_bytes())
    payload["fingerprint"] = "not-this-parser"
    with cache_path.open("wb") as fh:
        pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)

    import gptodo.utils as utils_mod

    calls = {"n": 0}
    real_get = utils_mod._get_frontmatter

    class _Counting:
        @staticmethod
        def load(path: Path):
            calls["n"] += 1
            return real_get().load(path)

    monkeypatch.setattr(utils_mod, "_get_frontmatter", lambda: _Counting)
    again = load_tasks(tasks_dir)
    assert calls["n"] == 1
    assert again[0].state == "todo"


def test_load_tasks_racy_stat_is_not_trusted_when_the_cache_is_written_later(
    tmp_path: Path, monkeypatch
) -> None:
    """A directory load can write the cache seconds after the first stat.

    ``alpha`` is read at the start of a coarse tick and rewritten to ``done``
    before the cache file is created. The cache file's own mtime is then past
    the 2s window, but the entry was observed inside the tick and must not stick.
    """
    assert len("todo") == len("done")
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    observed = time.time_ns() - 3_000_000_000
    st = alpha.stat()
    os.utime(alpha, ns=(st.st_atime_ns, observed))
    cached_stat = alpha.stat()

    import gptodo.load_cache as load_cache

    monkeypatch.setattr(load_cache.time, "time_ns", lambda: observed)
    assert load_tasks(tasks_dir)[0].state == "todo"

    _write_task(alpha, state="done")
    assert alpha.stat().st_size == cached_stat.st_size
    _freeze_stat(monkeypatch, alpha, cached_stat)
    assert load_tasks(tasks_dir)[0].state == "done"


def test_tz_identity_names_the_zone_not_the_current_offset() -> None:
    """UTC and Europe/London match in January and differ in July."""
    from gptodo.load_cache import tz_identity

    old = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "UTC"
        time.tzset()
        assert tz_identity() == "UTC"
        os.environ["TZ"] = "Europe/London"
        time.tzset()
        assert tz_identity() == "Europe/London"
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def test_load_tasks_slow_parse_keeps_the_stat_clock(tmp_path: Path, monkeypatch) -> None:
    """Parsing that outlasts the coarse tick must not settle a racy stat.

    The clock is sampled when the file is stat'd. Advancing it inside
    ``frontmatter.load`` is the slow validate the cache write used to hide.
    """
    assert len("todo") == len("done")
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    observed = time.time_ns()
    st = alpha.stat()
    os.utime(alpha, ns=(st.st_atime_ns, observed))
    cached_stat = alpha.stat()

    import gptodo.load_cache as load_cache
    import gptodo.utils as utils_mod

    clock = {"now": observed}

    def _clock() -> int:
        return clock["now"]

    monkeypatch.setattr(load_cache.time, "time_ns", _clock)
    real_get = utils_mod._get_frontmatter

    class _Slow:
        @staticmethod
        def load(path: Path):
            clock["now"] = observed + 3_000_000_000
            return real_get().load(path)

    monkeypatch.setattr(utils_mod, "_get_frontmatter", lambda: _Slow)
    assert load_tasks(tasks_dir)[0].state == "todo"

    _write_task(alpha, state="done")
    assert alpha.stat().st_size == cached_stat.st_size
    _freeze_stat(monkeypatch, alpha, cached_stat)
    assert load_tasks(tasks_dir)[0].state == "done"


def test_load_tasks_reparse_when_timezone_offset_changes(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    _settle(alpha)

    import gptodo.load_cache as load_cache

    monkeypatch.setattr(load_cache, "tz_identity", lambda: "UTC")
    assert load_tasks(tasks_dir)[0].state == "todo"
    monkeypatch.setattr(load_cache, "tz_identity", lambda: "Europe/London")

    import gptodo.utils as utils_mod

    calls = {"n": 0}
    real_get = utils_mod._get_frontmatter

    class _Counting:
        @staticmethod
        def load(path: Path):
            calls["n"] += 1
            return real_get().load(path)

    monkeypatch.setattr(utils_mod, "_get_frontmatter", lambda: _Counting)
    again = load_tasks(tasks_dir)
    assert calls["n"] == 1
    assert again[0].state == "todo"


def test_load_tasks_cache_write_failure_still_returns_tasks(tmp_path: Path, monkeypatch) -> None:
    """``pickle.dump`` failing must not abort ``load_tasks`` or leave a temp file."""
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md", state="todo")

    import gptodo.load_cache as load_cache

    def _boom(*_args, **_kwargs):
        raise pickle.PicklingError("metadata is not picklable")

    monkeypatch.setattr(load_cache.pickle, "dump", _boom)
    tasks = load_tasks(tasks_dir)
    assert [t.state for t in tasks] == ["todo"]
    assert list((tmp_path / "cache").rglob(".load-tasks-*.tmp")) == []


def test_load_tasks_new_ctime_same_coarse_stat_rereads(tmp_path: Path, monkeypatch) -> None:
    """A rewrite that keeps inode, size and mtime still re-parses.

    Only ``st_ctime_ns`` moves. Real files cannot produce that reliably — this
    filesystem advances ``ctime`` in whole ticks, so a rewrite and its ``utime``
    can land in the same one — so the new ctime is forged. The bytes are
    identical, so the miss cannot be seen in the returned tasks: count the
    parses instead.
    """
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha, state="todo")
    _settle(alpha)
    assert load_tasks(tasks_dir)[0].state == "todo"

    real = alpha.stat()
    _freeze_stat(
        monkeypatch,
        alpha,
        _stat_like(real, st_ctime_ns=real.st_ctime_ns + 1_000_000),
    )

    import gptodo.utils as utils_mod

    calls = {"n": 0}
    real_get = utils_mod._get_frontmatter

    class _Counting:
        @staticmethod
        def load(path: Path):
            calls["n"] += 1
            return real_get().load(path)

    monkeypatch.setattr(utils_mod, "_get_frontmatter", lambda: _Counting)
    # Prove the same entry hits without the forged ctime. A missing cache or
    # failed write must fail this control, not masquerade as invalidation.
    _freeze_stat(monkeypatch, alpha, real)
    assert load_tasks(tasks_dir)[0].state == "todo"
    assert calls["n"] == 0
    _freeze_stat(monkeypatch, alpha, _stat_like(real, st_ctime_ns=real.st_ctime_ns + 1_000_000))
    assert load_tasks(tasks_dir)[0].state == "todo"
    assert calls["n"] == 1


def test_parser_fingerprint_covers_modules_outside_utils(tmp_path: Path, monkeypatch) -> None:
    """A change in any package module invalidates, not only a named handful.

    The fingerprint used to hash source pulled from a list of ``utils`` names,
    so editing ``gate.validate_gate`` — which fills a cached ``TaskInfo`` field
    — kept serving entries parsed by the old rule.
    """
    import gptodo
    from gptodo import load_cache

    pkg = tmp_path / "fakepkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "utils.py").write_text("def count_subtasks():\n    return 0\n")
    (pkg / "gate.py").write_text("def validate_gate():\n    return []\n")
    monkeypatch.setattr(gptodo, "__file__", str(pkg / "__init__.py"))
    try:
        load_cache.parser_fingerprint.cache_clear()
        before = load_cache.parser_fingerprint()
        (pkg / "gate.py").write_text("def validate_gate():\n    return ['needs: erik']\n")
        load_cache.parser_fingerprint.cache_clear()
        assert load_cache.parser_fingerprint() != before
    finally:
        load_cache.parser_fingerprint.cache_clear()
