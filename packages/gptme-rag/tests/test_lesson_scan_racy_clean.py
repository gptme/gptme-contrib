"""scan_lessons() never caches racily-clean files (git's term).

A file modified within ``_RACY_WINDOW_NS`` of being observed could be rewritten
in the same filesystem timestamp tick, keeping mtime_ns and size unchanged, so
it is parsed but not cached. Mtimes are pinned to model coarse timestamps.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from gptme_rag import lesson_matcher as lesson_matcher_mod
from gptme_rag.lesson_matcher import clear_scan_cache, scan_lessons


@pytest.fixture(autouse=True)
def _memory_only_cache(monkeypatch):
    monkeypatch.setenv("GPTME_LESSON_SCAN_CACHE", "off")
    clear_scan_cache()
    yield
    clear_scan_cache()


@pytest.fixture
def clock_ns(monkeypatch):
    """Control observation time independently of filesystem writes and scheduling."""
    clock = {"now": 1_700_000_000_000_000_000}
    monkeypatch.setattr(lesson_matcher_mod.time, "time_ns", lambda: clock["now"])
    return clock


def _basic_lesson(keywords: list[str]) -> str:
    kw_yaml = "\n".join(f'    - "{k}"' for k in keywords)
    return f"---\nmatch:\n  keywords:\n{kw_yaml}\nstatus: active\n---\n# Rule\nBody text.\n"


def _count_parses(monkeypatch):
    calls = {"n": 0}
    real = lesson_matcher_mod._parse_lesson_file

    def wrapped(path: Path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(lesson_matcher_mod, "_parse_lesson_file", wrapped)
    return calls


def _write_fresh(path: Path, content: str, mtime_ns: int) -> None:
    """Write a lesson and pin its mtime, modelling a coarse-timestamp filesystem."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


class TestScanLessonsRacyClean:
    """Entries modified too close to observation are parsed but never cached."""

    def test_same_tick_same_size_edit_is_seen(self, tmp_path, clock_ns):
        path = tmp_path / "foo.md"
        tick = clock_ns["now"]
        _write_fresh(path, _basic_lesson(["old-keyword"]), tick)
        assert scan_lessons([tmp_path])[0]["keywords"] == ["old-keyword"]
        size = path.stat().st_size
        # Same size, same mtime_ns: invisible to an (mtime_ns, size) key.
        _write_fresh(path, _basic_lesson(["new-keyword"]), tick)
        assert path.stat().st_size == size
        assert scan_lessons([tmp_path])[0]["keywords"] == ["new-keyword"]

    def test_future_mtime_is_never_cached(self, tmp_path, monkeypatch, clock_ns):
        # Clock skew (e.g. a network filesystem ahead of us) must fail safe.
        future = clock_ns["now"] + 3600 * 1_000_000_000
        _write_fresh(tmp_path / "foo.md", _basic_lesson(["skewed"]), future)
        scan_lessons([tmp_path])
        calls = _count_parses(monkeypatch)
        scan_lessons([tmp_path])
        assert calls["n"] == 1

    def test_fresh_file_is_cached_once_it_ages(self, tmp_path, monkeypatch, clock_ns):
        path = tmp_path / "foo.md"
        _write_fresh(path, _basic_lesson(["kw"]), clock_ns["now"])
        calls = _count_parses(monkeypatch)
        scan_lessons([tmp_path])
        scan_lessons([tmp_path])
        assert calls["n"] == 2  # racy: re-parsed, not served from cache
        # Age the unchanged file by advancing observation time, not its mtime.
        clock_ns["now"] += lesson_matcher_mod._RACY_WINDOW_NS
        scan_lessons([tmp_path])
        scan_lessons([tmp_path])
        assert calls["n"] == 3  # parsed once more, then cached
