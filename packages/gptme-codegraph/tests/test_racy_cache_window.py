"""Same-size edits that land in the same timestamp tick as the previous write.

Source files are edited in place (same inode) or saved by atomic replace (new
inode), so neither size nor inode closes the hole on its own; the caches use
git's racily-clean rule instead.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from gptme_codegraph import commit_map, core

OLD = "def old_name():\n    return 1\n"
NEW = "def new_name():\n    return 1\n"


def _edit_in_place_same_tick(path: Path) -> None:
    before = path.stat().st_mtime_ns
    with open(path, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(NEW)
    os.utime(path, ns=(before, before))


def _replace_same_tick(path: Path) -> None:
    st = path.stat()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(NEW)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, path)
    assert path.stat().st_ino != st.st_ino


# A wide window keeps "just written" files racy however slow the runner is
# between the write and the check; a 2 s window with a real clock flakes.
WINDOW_S = 3600.0


def _age(path: Path, seconds: float = 2 * WINDOW_S) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - int(seconds * 1e9)))


class TestCommitMapRacyWindow:
    @pytest.fixture(autouse=True)
    def _window(self, monkeypatch):
        monkeypatch.setattr(commit_map, "_RACY_WINDOW_S", WINDOW_S)

    @pytest.fixture
    def repo(self, tmp_path):
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
        (tmp_path / "a.py").write_text(OLD)
        subprocess.run(["git", "add", "a.py"], cwd=tmp_path, env=env, check=True)
        return tmp_path

    @pytest.mark.parametrize("edit", [_edit_in_place_same_tick, _replace_same_tick])
    def test_same_size_same_tick_edit_is_seen(self, repo, edit):
        assert "old_name" in json.dumps(commit_map.generate_map(repo))
        edit(repo / "a.py")
        result = json.dumps(commit_map.generate_map(repo))
        assert "new_name" in result and "old_name" not in result

    def test_old_files_still_hit_the_cache(self, repo, monkeypatch):
        _age(repo / "a.py")
        commit_map.generate_map(repo)

        def boom(*a, **k):
            raise AssertionError("cache miss for unchanged old files")

        monkeypatch.setattr(commit_map, "build_repo_map", boom)
        assert "old_name" in json.dumps(commit_map.generate_map(repo))

    def test_hit_lists_tracked_files_once(self, repo, monkeypatch):
        _age(repo / "a.py")
        commit_map.generate_map(repo)
        calls = []
        real = commit_map._tracked_source_files

        def counting(directory):
            calls.append(directory)
            return real(directory)

        monkeypatch.setattr(commit_map, "_tracked_source_files", counting)
        commit_map.generate_map(repo)
        assert len(calls) == 1  # the fingerprint; the racy verdict was settled at write

    def test_file_removed_after_parse_cannot_hide_racy_timestamp(
        self, repo, monkeypatch
    ):
        real = commit_map.build_repo_map
        source = repo / "a.py"
        timestamp = source.stat()

        def build_then_remove(*args, **kwargs):
            result = real(*args, **kwargs)
            source.unlink()
            return result

        monkeypatch.setattr(commit_map, "build_repo_map", build_then_remove)
        commit_map.generate_map(repo)
        source.write_text(NEW)
        os.utime(source, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
        monkeypatch.setattr(commit_map, "build_repo_map", real)
        result = json.dumps(commit_map.generate_map(repo))
        assert "new_name" in result and "old_name" not in result

    def test_racy_map_is_not_cached(self, repo, monkeypatch):
        commit_map.generate_map(repo)  # a.py was just written
        assert not list(commit_map._CACHE_DIR.glob("*.json"))

    def test_entry_from_before_the_rule_misses_once(self, repo, monkeypatch):
        _age(repo / "a.py")
        commit_map.generate_map(repo)
        (entry_path,) = commit_map._CACHE_DIR.glob("*.json")
        entry = json.loads(entry_path.read_text())
        del entry["_stat_taken_at"]
        entry_path.write_text(json.dumps(entry))
        built = []
        real = commit_map.build_repo_map
        monkeypatch.setattr(
            commit_map,
            "build_repo_map",
            lambda *a, **k: built.append(1) or real(*a, **k),
        )
        commit_map.generate_map(repo)
        commit_map.generate_map(repo)
        assert built == [1]


class TestSqliteIndexRacyWindow:
    @pytest.fixture(autouse=True)
    def _window(self, monkeypatch, tmp_path):
        monkeypatch.setattr(core, "_RACY_WINDOW_S", WINDOW_S)
        state = tmp_path / "state"
        state.mkdir()
        monkeypatch.setattr(core, "_ensure_state_dir", lambda: state)

    @pytest.fixture
    def project(self, tmp_path):
        d = tmp_path / "proj"
        d.mkdir()
        (d / "a.py").write_text(OLD)
        return d

    @pytest.mark.parametrize("edit", [_edit_in_place_same_tick, _replace_same_tick])
    def test_same_size_same_tick_edit_is_seen(self, project, edit):
        cache = core.SqliteIndexCache(str(project))
        cache.save(core.build_index(project))
        # Saved right after the write: the entry is racily clean, so not fresh.
        assert not cache.is_fresh()
        edit(project / "a.py")
        loaded = cache.load()
        assert loaded is None or not loaded.lookup("old_name")

    def test_slow_build_does_not_age_out_racy_sources(self, project, monkeypatch):
        from datetime import datetime, timezone

        src = project / "a.py"
        timestamp = src.stat().st_mtime
        index = core.build_index(project)
        _edit_in_place_same_tick(src)

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(timestamp + 2 * WINDOW_S, timezone.utc)

        monkeypatch.setattr(core, "datetime", Later)
        cache = core.SqliteIndexCache(str(project))
        cache.save(index)
        assert not cache.is_fresh()
        assert cache.load() is None

    def test_append_in_same_tick_is_seen(self, project):
        cache = core.SqliteIndexCache(str(project))
        cache.save(core.build_index(project))
        src = project / "a.py"
        before = src.stat().st_mtime
        with open(src, "a", encoding="utf-8") as fh:
            fh.write("\ndef extra():\n    return 2\n")
        os.utime(src, (before, before))
        assert not cache.is_fresh()

    def test_index_saved_after_window_is_fresh_until_change(self, project):
        src = project / "a.py"
        _age(src)
        cache = core.SqliteIndexCache(str(project))
        cache.save(core.build_index(project))
        assert cache.is_fresh()
        loaded = cache.load()
        assert loaded is not None and loaded.lookup("old_name")
        _edit_in_place_same_tick(src)  # keeps the old mtime, now far from the save
        # mtime preserved on an old file is outside the model (needs a content hash)
        _age(src, -120)  # a normal later edit moves mtime forward
        assert not cache.is_fresh()
