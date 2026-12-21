"""One unreadable directory must not abort a whole harness scan (#3568)."""

import logging
import os
from datetime import date
from pathlib import Path

import pytest

from gptme_sessions.discovery import _safe_iterdir, discover_codex_sessions

requires_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")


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
