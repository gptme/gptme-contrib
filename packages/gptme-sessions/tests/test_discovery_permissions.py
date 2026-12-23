"""One unreadable directory must not abort a whole harness scan (#3568)."""

import logging
import os
import runpy
from datetime import date
from pathlib import Path

import pytest

from gptme_sessions.discovery import (
    _safe_iterdir,
    discover_agy_sessions,
    discover_codex_sessions,
    discover_copilot_sessions,
)

requires_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="needs POSIX non-root permission semantics",
)


@requires_permissions
def test_safe_iterdir_skips_unreadable_directory(tmp_path: Path, caplog) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    os.chmod(root, 0o000)
    caplog.set_level(logging.WARNING, logger="gptme_sessions.discovery")
    try:
        assert _safe_iterdir(root) == []
        assert any("Skipping unreadable directory" in r.message for r in caplog.records)
    finally:
        os.chmod(root, 0o755)


@requires_permissions
def test_discover_codex_keeps_sessions_after_unreadable_month(tmp_path: Path) -> None:
    for month in ("01", "02", "03"):
        day = tmp_path / "2026" / month / "05"
        day.mkdir(parents=True)
        (day / "rollout-x.jsonl").write_text("{}\n")
    os.chmod(tmp_path / "2026" / "02", 0o000)
    try:
        found = discover_codex_sessions(date(2026, 1, 1), date(2026, 12, 31), codex_dir=tmp_path)
    finally:
        os.chmod(tmp_path / "2026" / "02", 0o755)

    assert sorted(p.parent.parent.name for p in found) == ["01", "03"]


@requires_permissions
@pytest.mark.parametrize("harness", ["agy", "copilot"])
def test_discover_keeps_sessions_after_unsearchable_session(tmp_path: Path, harness: str) -> None:
    relative = (
        Path(".system_generated/logs/transcript.jsonl")
        if harness == "agy"
        else Path("events.jsonl")
    )
    timestamp_key = "created_at" if harness == "agy" else "timestamp"
    expected = []
    for name in ("a", "b", "c"):
        transcript = tmp_path / name / relative
        transcript.parent.mkdir(parents=True)
        transcript.write_text(f'{{"{timestamp_key}": "2026-12-05T12:00:00Z"}}\n')
        if name != "b":
            expected.append(transcript)
    blocked = tmp_path / "b"
    blocked.chmod(0o000)
    try:
        if harness == "agy":
            found = discover_agy_sessions(date(2026, 12, 1), date(2026, 12, 31), agy_dir=tmp_path)
        else:
            found = discover_copilot_sessions(
                date(2026, 12, 1), date(2026, 12, 31), copilot_dir=tmp_path
            )
    finally:
        blocked.chmod(0o755)
    assert found == expected


@requires_permissions
@pytest.mark.parametrize("level", ["year", "month"])
def test_codex_keeps_sessions_after_nonsearchable_directory(tmp_path: Path, level: str) -> None:
    paths = [tmp_path / str(year) / "02" / "05" for year in (2025, 2026, 2027)]
    if level == "month":
        paths = [tmp_path / "2026" / month / "05" for month in ("01", "02", "03")]

    for day in paths:
        day.mkdir(parents=True)
        (day / "rollout-x.jsonl").write_text("{}\n")
    blocked = paths[1]
    if level == "year":
        blocked = blocked.parent.parent
    elif level == "month":
        blocked = blocked.parent
    blocked.chmod(0o444)
    try:
        found = discover_codex_sessions(date(2025, 1, 1), date(2027, 12, 31), codex_dir=tmp_path)
    finally:
        blocked.chmod(0o755)
    assert found == [paths[0] / "rollout-x.jsonl", paths[2] / "rollout-x.jsonl"]


def test_permission_tests_import_without_geteuid(monkeypatch) -> None:
    monkeypatch.delattr(os, "geteuid", raising=False)
    namespace = runpy.run_path(str(Path(__file__)))
    assert namespace["requires_permissions"].args == (True,)
