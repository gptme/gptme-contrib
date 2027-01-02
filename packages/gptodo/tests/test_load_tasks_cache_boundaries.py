"""The parse cache at its edges: odd paths, zones, planted files and clean-up."""

from __future__ import annotations

import os
import json
import pickle
import shutil
import subprocess
import sys
import time
import zoneinfo
from dataclasses import asdict
from pathlib import Path

import pytest

from gptodo import load_cache
from gptodo.load_cache import cache_path_for, read_cache, tz_identity
from gptodo.utils import load_tasks

from .test_load_tasks_cache import _enable_cache, _write_task, needs_cache


@pytest.fixture
def set_zone():
    """Make the C library load a zone, and load the real one again afterwards."""
    if not hasattr(time, "tzset"):
        pytest.skip("cannot switch zones in-process")
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("TZDIR", raising=False)

        def load(name: str) -> None:
            # glibc needs a changed TZ string to read the same file again.
            for value in ("UTC", name):
                patch.setenv("TZ", value)
                time.tzset()

        yield load
    time.tzset()


def _tasks_dir(tmp_path: Path) -> Path:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    return tasks


def _zone_file(name: str) -> Path:
    for root in zoneinfo.TZPATH:
        if (path := Path(root) / name).is_file():
            return path
    pytest.skip(f"no zone file for {name}")


def _uncached(tasks: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    with monkeypatch.context() as patch:
        patch.setenv("GPTODO_NO_CACHE", "1")
        return [asdict(t) for t in load_tasks(tasks)]


def test_directory_name_that_is_not_utf8(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = tmp_path / os.fsdecode(b"tasks-\xff")
    try:
        tasks.mkdir()
    except (OSError, UnicodeError):
        pytest.skip("this filesystem only takes UTF-8 names")
    _write_task(tasks / "alpha.md")
    expected = _uncached(tasks, monkeypatch)
    assert len(expected) == 1
    for _ in ("cold", "warm"):
        assert [asdict(t) for t in load_tasks(tasks)] == expected


def test_no_home_directory_loads_without_a_cache(tmp_path: Path, monkeypatch) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", no_home)
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")
    assert cache_path_for(tasks, False) is None
    assert [t.state for t in load_tasks(tasks)] == ["todo"]


def test_no_cache_file_without_uid_ownership_checks(tmp_path: Path, monkeypatch) -> None:
    """Windows; runs on every platform, unlike the cases marked ``needs_cache``."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    alpha = tasks / "alpha.md"
    _write_task(alpha)
    monkeypatch.delattr(os, "getuid", raising=False)
    assert [t.state for t in load_tasks(tasks)] == ["todo"]
    _write_task(alpha, state="done")
    assert [t.state for t in load_tasks(tasks)] == ["done"]
    assert list((tmp_path / "cache").rglob("*")) == []


JULY_TASK = (
    "---\nstate: todo\ncreated: 2026-07-01T12:00:00+00:00\n"
    "assigned_at: 2026-07-01T12:00:00+00:00\n---\n# A\n"
)


@needs_cache
@pytest.mark.parametrize("reload_rules", [False, True])
def test_cached_dates_follow_the_loaded_zone_rules(
    tmp_path: Path, monkeypatch, set_zone, reload_rules: bool
) -> None:
    """Abidjan and London are both GMT in January and an hour apart in July.

    Replacing the zone file changes nothing until the C library reads it again.
    """
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    alpha = tasks / "alpha.md"
    alpha.write_text(JULY_TASK)
    os.utime(alpha, (1782907200, 1782907200))  # 2026-07-01 12:00 UTC
    localtime = tmp_path / "localtime"
    hours = []
    for zone in ("Africa/Abidjan", "Europe/London", "Africa/Abidjan"):
        shutil.copyfile(_zone_file(zone), localtime)
        if reload_rules or not hours:
            set_zone(f":{localtime}")
        expected = _uncached(tasks, monkeypatch)
        assert [asdict(t) for t in load_tasks(tasks)] == expected
        cache = cache_path_for(tasks, False)
        assert cache is not None
        assert set(read_cache(cache, tz_identity())) == {"alpha.md"}  # Cached each time.
        assert [asdict(t) for t in load_tasks(tasks)] == expected
        hours.append((expected[0]["created"].hour, expected[0]["modified"].hour))
    if reload_rules:
        assert hours == [(12, 12), (13, 13), (12, 12)]
    else:
        assert hours == [(12, 12)] * 3


@needs_cache
def test_zone_file_replaced_before_the_first_load(tmp_path: Path, monkeypatch) -> None:
    """A process that still uses the old rules must not fill the new zone's cache.

    The zone file changes after Python started and before gptodo first looks, so
    nothing in the file says that this process converts dates by the old rules.
    """
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    (tasks / "alpha.md").write_text(JULY_TASK)
    localtime = tmp_path / "localtime"
    shutil.copyfile(_zone_file("Africa/Abidjan"), localtime)
    monkeypatch.setenv("TZ", f":{localtime}")
    script = """
import json, os, shutil, sys, time
from pathlib import Path
time.localtime()
if len(sys.argv) > 2:
    shutil.copyfile(sys.argv[2], sys.argv[3])
from gptodo.utils import load_tasks
cached = load_tasks(Path(sys.argv[1]))[0].created.hour
os.environ["GPTODO_NO_CACHE"] = "1"
uncached = load_tasks(Path(sys.argv[1]))[0].created.hour
print(json.dumps([cached, uncached]))
"""
    replace = [str(_zone_file("Europe/London")), str(localtime)]
    for extra, hour in ((replace, 12), ([], 13)):
        result = subprocess.run(
            [sys.executable, "-c", script, str(tasks), *extra],
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(result.stdout) == [hour, hour]


@needs_cache
@pytest.mark.skipif(not hasattr(time, "tzset"), reason="cannot switch zones in-process")
def test_changed_tzdir_refreshes_local_dates(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    alpha = tasks / "alpha.md"
    alpha.write_text("---\nstate: todo\ncreated: 2026-07-01T12:00:00+00:00\n---\n# A\n")
    os.utime(alpha, (1782907200, 1782907200))
    hours = []
    try:
        with monkeypatch.context() as patch:
            for index, zone in enumerate(("Africa/Abidjan", "Europe/London")):
                root = tmp_path / str(index)
                root.mkdir()
                shutil.copyfile(_zone_file(zone), root / "localtime")
                patch.setenv("TZDIR", str(root))
                for value in ("UTC", "localtime"):
                    patch.setenv("TZ", value)
                    time.tzset()
                expected = _uncached(tasks, monkeypatch)
                assert [asdict(t) for t in load_tasks(tasks)] == expected
                hours.append(expected[0]["created"].hour)
    finally:
        time.tzset()
    assert hours == [12, 13]


@needs_cache
@pytest.mark.skipif(not hasattr(time, "tzset"), reason="cannot switch zones in-process")
@pytest.mark.parametrize("change_setting", [False, True])
def test_zone_change_during_cold_parse_is_not_cached(
    tmp_path: Path, monkeypatch, change_setting: bool
) -> None:
    from gptodo import utils

    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    alpha = tasks / "alpha.md"
    alpha.write_text("---\nstate: todo\ncreated: 2026-07-01T12:00:00+00:00\n---\n# A\n")
    zone_file = tmp_path / "zone"
    shutil.copyfile(_zone_file("Africa/Abidjan"), zone_file)
    make_entry = utils.make_entry
    try:
        with monkeypatch.context() as patch:

            def reload_rules() -> None:
                for value in ("UTC", f":{zone_file}"):
                    patch.setenv("TZ", value)
                    time.tzset()

            def change_zone_after_conversion(*args, **kwargs):
                # Called by load_tasks after it has converted the task's dates.
                if change_setting:
                    patch.setenv("TZ", "Europe/London")
                    time.tzset()
                else:
                    shutil.copyfile(_zone_file("Europe/London"), zone_file)
                    reload_rules()
                return make_entry(*args, **kwargs)

            reload_rules()
            patch.setattr(utils, "make_entry", change_zone_after_conversion)
            assert load_tasks(tasks)[0].created.hour == 12
            cache = cache_path_for(tasks, False)
            assert cache is not None and not cache.exists()
            patch.setattr(utils, "make_entry", make_entry)
            expected = _uncached(tasks, monkeypatch)
            assert expected[0]["created"].hour == 13
            assert [asdict(t) for t in load_tasks(tasks)] == expected
    finally:
        time.tzset()


@needs_cache
@pytest.mark.skipif(not hasattr(time, "tzset"), reason="cannot switch zones in-process")
def test_unsetting_tzdir_does_not_contaminate_other_processes(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    (tasks / "alpha.md").write_text(
        "---\nstate: todo\ncreated: 2026-07-01T12:00:00+00:00\n---\n# A\n"
    )
    zone_root = tmp_path / "zones"
    (zone_root / "Europe").mkdir(parents=True)
    shutil.copyfile(_zone_file("Africa/Abidjan"), zone_root / "Europe" / "London")
    monkeypatch.setenv("TZDIR", str(zone_root))
    _zone_file("Europe/London")  # The default database must contain the real London.
    script = """
import json, os, sys, time
from pathlib import Path
from gptodo.utils import load_tasks
if sys.argv[2] == "unset":
    os.environ.pop("TZDIR")
for value in ("UTC", "Europe/London"):
    os.environ["TZ"] = value
    time.tzset()
cached = load_tasks(Path(sys.argv[1]))[0].created.hour
os.environ["GPTODO_NO_CACHE"] = "1"
uncached = load_tasks(Path(sys.argv[1]))[0].created.hour
print(json.dumps([cached, uncached]))
"""
    for setting, hour in (("unset", 13), ("keep", 12)):
        result = subprocess.run(
            [sys.executable, "-c", script, str(tasks), setting],
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(result.stdout) == [hour, hour]


def test_tz_identity_tells_rules_apart(set_zone) -> None:
    """Same offset in January, a different date for a change, a different hour for it."""
    seen = {}
    for zone in (
        "UTC",
        "Europe/London",
        "Africa/Abidjan",
        "GMT0BST,M3.5.0/1,M10.4.0",
        "GMT0BST,M3.5.0/1,M10.5.0",
        "GMT0BST,M3.5.0/1,M10.5.0/3",
        # Summer time for two hours: no weekly sample lands in it.
        "GMT0BST,M3.5.0/1,M3.5.0/3",
    ):
        set_zone(zone)
        seen[zone] = tz_identity()
    assert None not in seen.values()
    # Abidjan has been on GMT since 1912: its dates are the same as UTC's.
    assert seen.pop("Africa/Abidjan") == seen["UTC"]
    assert len(set(seen.values())) == len(seen)


@needs_cache
def test_reading_a_cache_keeps_it_from_getting_old(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")
    load_tasks(tasks)
    cache = cache_path_for(tasks, False)
    assert cache is not None
    old = time.time() - 40 * 24 * 3600
    os.utime(cache, (old, old))
    load_tasks(tasks)  # A hit: nothing is written.
    load_tasks(tasks, recursive=True)  # Another cache file, so old ones go.
    assert cache.exists()


@needs_cache
def test_use_is_marked_on_the_file_that_was_read(tmp_path: Path, monkeypatch) -> None:
    """Another process may replace the cache between the read and the mark."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")
    load_tasks(tasks)
    cache = cache_path_for(tasks, False)
    assert cache is not None
    old = time.time() - 40 * 24 * 3600
    os.utime(cache, (old, old))
    read = tmp_path / "read"
    fingerprint = load_cache.parser_fingerprint()

    def replace_cache() -> str:
        cache.rename(read)
        cache.write_bytes(b"replaced")
        os.utime(cache, (old, old))
        return fingerprint

    monkeypatch.setattr(load_cache, "parser_fingerprint", replace_cache)
    assert set(read_cache(cache, tz_identity())) == {"alpha.md"}
    assert cache.stat().st_mtime == pytest.approx(old)
    assert read.stat().st_mtime > old + 24 * 3600


@needs_cache
def test_unknown_zone_is_not_cached(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")

    def fail(*_args):
        raise OverflowError("timestamp out of range for platform time_t")

    with monkeypatch.context() as patch:
        patch.setattr(load_cache.time, "localtime", fail)
        assert tz_identity() is None
    monkeypatch.setattr("gptodo.utils.tz_identity", lambda: None)
    assert [t.state for t in load_tasks(tasks)] == ["todo"]
    cache = cache_path_for(tasks, False)
    assert cache is not None and not cache.exists()


class _Planted:
    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def __reduce__(self):
        return os.mkdir, (str(self.marker),)


@needs_cache
def test_planted_cache_file_cannot_run_code(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    monkeypatch.setenv("TZ", "UTC")  # A known zone, or the file is never opened.
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")
    cache = cache_path_for(tasks, False)
    assert cache is not None
    cache.parent.mkdir(parents=True)
    marker = tmp_path / "ran"
    planted = pickle.dumps(_Planted(marker))
    cache.write_bytes(planted)
    cache.chmod(0o600)
    assert [t.state for t in load_tasks(tasks)] == ["todo"]
    assert not marker.exists()
    pickle.loads(planted)
    assert marker.exists()  # The file was a working attack.


@needs_cache
def test_every_frontmatter_type_survives_the_cache(tmp_path: Path, monkeypatch) -> None:
    """A type missing from the allow-list would turn the whole cache off."""
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    (tasks / "alpha.md").write_text(
        "---\nstate: todo\ncreated: 2026-07-01T12:00:00+02:00\nmodified: 2026-07-02 08:00:00\n"
        "wait: 2026-07-03\nassigned_at: 2026-07-01T12:00:00Z\ntags: [a, b]\n"
        "extra: {1: 2.5, nested: [null, true, 99999999999999999999]}\n"
        "blob: !!binary aGVsbG8=\nnames: !!set {x, y}\npairs: !!omap [a: 1]\n---\n# A\n\n- [x] one\n"
    )
    expected = _uncached(tasks, monkeypatch)
    assert len(expected) == 1
    assert [asdict(t) for t in load_tasks(tasks)] == expected
    cache = cache_path_for(tasks, False)
    assert cache is not None
    assert set(read_cache(cache, tz_identity())) == {"alpha.md"}
    assert [asdict(t) for t in load_tasks(tasks)] == expected


@needs_cache
def test_old_cache_files_are_dropped_when_a_new_directory_is_cached(
    tmp_path: Path, monkeypatch
) -> None:
    _enable_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(load_cache, "MAX_CACHE_FILES", 3)
    root = tmp_path / "cache" / "gptodo"
    root.mkdir(parents=True)
    now = time.time()
    day = 24 * 3600

    def add(name: str, age: float) -> None:
        (root / name).write_bytes(b"x")
        os.utime(root / name, (now - age, now - age))

    for name, age in (
        ("load-tasks-v3-a.pkl", 10),
        ("load-tasks-v2-b.pkl", 20),
        ("load-tasks-v3-over-the-limit.pkl", 30),
        (".load-tasks-killed.tmp", 2 * day),
        (".load-tasks-running.tmp", 5),
        ("someone-elses-file", 400 * day),
    ):
        add(name, age)
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")
    load_tasks(tasks)
    own = cache_path_for(tasks, False)
    assert own is not None
    kept = {
        own.name,
        "load-tasks-v3-a.pkl",
        "load-tasks-v2-b.pkl",
        ".load-tasks-running.tmp",
        "someone-elses-file",
    }
    assert {p.name for p in root.iterdir()} == kept

    # Rewriting an existing cache doesn't look for old files.
    add("load-tasks-v1-old.pkl", 31 * day)
    _write_task(tasks / "alpha.md", state="done")
    load_tasks(tasks)
    assert {p.name for p in root.iterdir()} == kept | {"load-tasks-v1-old.pkl"}
    # The age limit applies below the file limit too.
    monkeypatch.setattr(load_cache, "MAX_CACHE_FILES", 50)
    load_tasks(tasks, recursive=True)
    assert "load-tasks-v1-old.pkl" not in {p.name for p in root.iterdir()}
    assert [t.state for t in load_tasks(tasks)] == ["done"]
