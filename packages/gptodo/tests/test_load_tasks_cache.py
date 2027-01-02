"""Tests for the load_tasks metadata cache and its best-effort persistence."""

from __future__ import annotations

import os
import pickle
import time
from pathlib import Path

import pytest

from gptodo import utils
from gptodo.load_cache import cache_path_for
from gptodo.utils import SubtaskCount, load_tasks

# Windows has no uid to check a cache file's owner by, so nothing is cached there.
needs_cache = pytest.mark.skipif(
    not hasattr(os, "getuid"), reason="the cache is off without getuid"
)


def _write_task(
    path: Path, state: str = "todo", body: str = "- [ ] step 1\n- [x] step 2\n"
) -> None:
    path.write_text(
        f"---\nstate: {state}\ncreated: 2027-01-01\npriority: medium\n---\n\n# {path.stem}\n\n{body}",
        encoding="utf-8",
    )


def _settle(path: Path) -> None:
    """Use an old mtime to exercise a hit in the pre-content-hash implementation too."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, time.time_ns() - 10 * 24 * 3600 * 1_000_000_000))


def _enable_cache(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("GPTODO_NO_CACHE", raising=False)


def _freeze_stat(monkeypatch, path: Path, forged) -> None:
    """Report ``forged`` for the task only; cache-file stats stay real."""
    real_stat = Path.stat

    def fake(self: Path, *, follow_symlinks: bool = True):
        if self == path:
            return forged
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", fake)


@needs_cache
def test_load_tasks_cache_hit_skips_reparse(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md")
    _write_task(tasks_dir / "beta.md", state="done")
    first = load_tasks(tasks_dir)
    assert [t.name for t in first] == ["alpha", "beta"]
    assert first[0].subtasks == SubtaskCount(1, 2, 0)

    def unexpected(source):
        pytest.fail("frontmatter.load should not be called on a cache hit")

    monkeypatch.setattr(utils._get_frontmatter(), "load", unexpected)
    second = load_tasks(tasks_dir)
    assert [t.state for t in second] == ["todo", "done"]
    assert second[0].subtasks == SubtaskCount(1, 2, 0)


@needs_cache
def test_load_tasks_cache_invalidation_on_edit_and_delete(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha, beta = tasks_dir / "alpha.md", tasks_dir / "beta.md"
    _write_task(alpha)
    _write_task(beta, state="backlog")
    assert [t.state for t in load_tasks(tasks_dir)] == ["todo", "backlog"]
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load
    parsed = []

    def counted(source):
        parsed.append(True)
        return real_load(source)

    monkeypatch.setattr(frontmatter, "load", counted)
    assert len(load_tasks(tasks_dir)) == 2
    assert parsed == []  # Both initial entries really hit before the edit.
    _write_task(alpha, state="active", body="- [x] step 1\n- [x] step 2\n- [ ] step 3\n")
    updated = load_tasks(tasks_dir)
    assert [(t.name, t.state, t.subtasks) for t in updated] == [
        ("alpha", "active", SubtaskCount(2, 3, 0)),
        ("beta", "backlog", SubtaskCount(1, 2, 0)),
    ]
    assert parsed == [True]  # The unchanged beta was served from cache.
    beta.unlink()
    assert [t.name for t in load_tasks(tasks_dir)] == ["alpha"]
    payload = pickle.loads(cache_path_for(tasks_dir, False).read_bytes())
    assert set(payload["entries"]) == {"alpha.md"}


@needs_cache
def test_load_tasks_cache_include_subtasks_interop(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md")
    assert load_tasks(tasks_dir, include_subtasks=False)[0].subtasks == SubtaskCount(0, 0, 0)
    assert load_tasks(tasks_dir, include_subtasks=True)[0].subtasks == SubtaskCount(1, 2, 0)

    def unexpected(source):
        pytest.fail("include_subtasks=False should reuse the cached entry")

    monkeypatch.setattr(utils._get_frontmatter(), "load", unexpected)
    assert load_tasks(tasks_dir, include_subtasks=False)[0].subtasks == SubtaskCount(0, 0, 0)


def test_load_tasks_corrupt_cache_falls_back(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md")
    cache = cache_path_for(tasks_dir, False)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"not a valid pickle")
    assert [t.state for t in load_tasks(tasks_dir)] == ["todo"]


@pytest.mark.parametrize("single_file", [False, True])
def test_load_tasks_cache_bypass(tmp_path: Path, monkeypatch, single_file) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    alpha = tasks_dir / "alpha.md"
    _write_task(alpha)
    if not single_file:
        monkeypatch.setenv("GPTODO_NO_CACHE", "1")
    assert len(load_tasks(tasks_dir, single_file=alpha if single_file else None)) == 1
    assert not cache_path_for(tasks_dir, False).exists()


@needs_cache
@pytest.mark.parametrize(
    "field,value", [("fingerprint", "old-parser"), ("tz", "old-zone"), ("version", 2)]
)
def test_load_tasks_incompatible_payload_reparses(
    tmp_path: Path, monkeypatch, field, value
) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md")
    assert len(load_tasks(tasks_dir)) == 1
    cache = cache_path_for(tasks_dir, False)
    payload = pickle.loads(cache.read_bytes())
    payload[field] = value
    cache.write_bytes(pickle.dumps(payload))
    frontmatter = utils._get_frontmatter()
    real_load = frontmatter.load
    calls = []

    def counted(source):
        calls.append(True)
        return real_load(source)

    monkeypatch.setattr(frontmatter, "load", counted)
    assert [t.state for t in load_tasks(tasks_dir)] == ["todo"]
    assert calls == [True]


def test_tz_identity_tells_named_zones_apart(monkeypatch) -> None:
    """UTC and Europe/London match in January and differ in July."""
    from gptodo.load_cache import tz_identity

    seen = set()
    for zone in ("UTC", "Europe/London"):
        monkeypatch.setenv("TZ", zone)
        seen.add(tz_identity())
    assert len(seen) == 2 and None not in seen


def test_load_tasks_cache_write_failure_still_returns_tasks(tmp_path: Path, monkeypatch) -> None:
    """A pickle failure must not abort load_tasks or leave a temporary file."""
    from gptodo import load_cache

    _enable_cache(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir / "alpha.md")

    def boom(*args, **kwargs):
        raise pickle.PicklingError("metadata is not picklable")

    monkeypatch.setattr(load_cache.pickle, "dump", boom)
    assert [t.state for t in load_tasks(tasks_dir)] == ["todo"]
    assert list((tmp_path / "cache").rglob(".load-tasks-*.tmp")) == []


def test_parser_fingerprint_covers_modules_outside_utils(tmp_path: Path, monkeypatch) -> None:
    """Editing a helper outside utils must invalidate parsed TaskInfo fields too."""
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
