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


@pytest.fixture(autouse=True)
def _fresh_zone_rules(monkeypatch):
    monkeypatch.setattr(load_cache, "_zone_snapshots", {})
    monkeypatch.delenv("TZDIR", raising=False)


def _new_process() -> None:
    """Forget the zone rules, as the next gptodo command would."""
    load_cache._zone_snapshots.clear()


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


@needs_cache
@pytest.mark.skipif(not hasattr(time, "tzset"), reason="cannot switch zones in-process")
@pytest.mark.parametrize("reload_rules", [False, True])
@pytest.mark.parametrize("zone_source", ["absolute", "named"])
def test_zone_file_change_refreshes_local_dates(
    tmp_path: Path, monkeypatch, reload_rules: bool, zone_source: str
) -> None:
    """Abidjan and London are both GMT in January and an hour apart in July.

    ``TZ=:FILE`` and ``TZ=localtime`` with ``TZDIR`` make the C library read a
    file of our own. The setting stays the same while the zone behind it changes.
    """
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    alpha = tasks / "alpha.md"
    alpha.write_text(
        "---\nstate: todo\ncreated: 2026-07-01T12:00:00+00:00\n"
        "assigned_at: 2026-07-01T12:00:00+00:00\n---\n# A\n"
    )
    os.utime(alpha, (1782907200, 1782907200))  # 2026-07-01 12:00 UTC
    localtime = tmp_path / "localtime"
    hours = []
    try:
        with monkeypatch.context() as patch:
            patch.setattr(load_cache, "ZONE_DIR", tmp_path)
            patch.setenv("TZDIR", str(tmp_path))
            configured = f":{localtime}" if zone_source == "absolute" else "localtime"
            for index, zone in enumerate(("Africa/Abidjan", "Europe/London")):
                shutil.copyfile(_zone_file(zone), localtime)
                if index == 0 or reload_rules:
                    # glibc needs a changed TZ string to reload the same file.
                    for value in ("UTC", configured):
                        patch.setenv("TZ", value)
                        time.tzset()
                expected = _uncached(tasks, monkeypatch)
                assert [asdict(t) for t in load_tasks(tasks)] == expected
                assert expected[0]["assigned_at"].hour == expected[0]["created"].hour
                hours.append((expected[0]["created"].hour, expected[0]["modified"].hour))
                cache = cache_path_for(tasks, False)
                assert cache is not None
                if index == 0:
                    assert set(read_cache(cache)) == {"alpha.md"}  # Really warmed the cache.
                    original_cache = cache.read_bytes()
                else:
                    # Don't label libc's possibly old dates with the new file's rules.
                    assert tz_identity() is None
                    assert cache.read_bytes() == original_cache
                    alpha.write_text(alpha.read_text().replace("todo", "done"))
                    assert load_tasks(tasks)[0].state == "done"
                    assert cache.read_bytes() == original_cache  # No mixed-zone writes.
            # Even restoring the old file must not re-enable this process's cache:
            # libc may still be using the new rules.
            shutil.copyfile(_zone_file("Africa/Abidjan"), localtime)
            assert tz_identity() is None
    finally:
        time.tzset()
    assert hours[0] == (12, 12)
    if reload_rules:
        assert hours[1] == (13, 13)  # The zones really did disagree.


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


def test_tz_identity_reads_the_system_zone_without_tz(tmp_path: Path, monkeypatch) -> None:
    zone = tmp_path / "zone"
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(load_cache, "SYSTEM_ZONE_FILE", zone)
    seen = {tz_identity()}  # No file: UTC.
    for rules in (b"rules A", b"rules B"):
        zone.write_bytes(rules)
        assert tz_identity() is None
        _new_process()
        seen.add(tz_identity())
    assert len(seen) == 3 and None not in seen


def test_tz_identity_reads_the_file_that_tz_names(tmp_path: Path, monkeypatch) -> None:
    """TZ=:/etc/localtime is the same string in every zone."""
    zone = tmp_path / "zone"
    monkeypatch.setenv("TZ", f":{zone}")
    zone.write_bytes(b"rules A")
    before = tz_identity()
    zone.write_bytes(b"rules B")
    # libc may still use the old rules, or the caller may have reloaded them.
    assert before is not None
    assert tz_identity() is None
    _new_process()
    assert tz_identity() != before


def test_tz_identity_follows_a_tzdata_upgrade(tmp_path: Path, monkeypatch) -> None:
    """The name stays the same when a country drops daylight saving time."""
    monkeypatch.setattr(load_cache, "ZONE_DIR", tmp_path)
    (tmp_path / "Europe").mkdir()
    zone = tmp_path / "Europe" / "London"
    monkeypatch.setenv("TZ", "Europe/London")
    zone.write_bytes(b"2026 rules")
    before = tz_identity()
    zone.write_bytes(b"2027 rules")
    assert tz_identity() is None
    _new_process()
    assert before != tz_identity()
    # These name no file: the text is the rule. Empty means UTC.
    seen = set()
    for value in ("", "CET-1CEST", "EST5EDT,M3.2.0,M11.1.0/2"):
        monkeypatch.setenv("TZ", value)
        seen.add(tz_identity())
    assert len(seen) == 3 and None not in seen


def test_zone_snapshots_are_bounded_without_eviction(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(load_cache, "ZONE_DIR", tmp_path)
    identities = []
    for offset in range(8):
        monkeypatch.setenv("TZ", f"UTC{offset}")
        identities.append(tz_identity())
    assert None not in identities
    monkeypatch.setenv("TZ", "UTC8")
    assert tz_identity() is None
    assert len(load_cache._zone_snapshots) == 8
    # Overflow must not evict snapshots for the previously used configurations.
    monkeypatch.setenv("TZ", "UTC0")
    assert tz_identity() == identities[0]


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
def test_unknown_zone_is_not_cached(tmp_path: Path, monkeypatch) -> None:
    _enable_cache(monkeypatch, tmp_path)
    tasks = _tasks_dir(tmp_path)
    _write_task(tasks / "alpha.md")
    monkeypatch.delenv("TZ", raising=False)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)  # Unreadable, and not simply missing.
    monkeypatch.setattr(load_cache, "SYSTEM_ZONE_FILE", loop)
    assert tz_identity() is None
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
    assert set(read_cache(cache)) == {"alpha.md"}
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
