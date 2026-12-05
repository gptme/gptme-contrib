"""check-quota.py must honour the slot-scoped Claude rate-limit block file.

The runloops writer names the block ``claude-code-<slot>-rate-limited-until.txt``
and never writes the unscoped name, so a reader of only the unscoped file saw no
block (gptme/gptme-contrib#2669 review, ErikBjare/bob#1810 audit).
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

QUOTA = Path(__file__).resolve().parent.parent / "scripts" / "check-quota.py"


@pytest.fixture()
def quota_mod(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("contrib_check_quota_block", QUOTA)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("BOB_SINGLE_SLOT_NAME", raising=False)
    (tmp_path / "state" / "backend-quota").mkdir(parents=True)
    return mod


def _write_block(tmp_path: Path, name: str) -> None:
    until = datetime.now(timezone.utc) + timedelta(hours=3)
    (tmp_path / "state" / "backend-quota" / name).write_text(
        until.strftime("%Y-%m-%dT%H:%M:%S+00:00") + "\n"
    )


def test_block_file_candidates_are_scoped_first(quota_mod, tmp_path, monkeypatch):
    monkeypatch.setenv("BOB_SINGLE_SLOT_NAME", "erik")
    names = [p.name for p in quota_mod._claude_rate_limit_block_files(tmp_path)]
    assert names == [
        "claude-code-erik-rate-limited-until.txt",
        "claude-code-rate-limited-until.txt",
    ]


def test_unsafe_slot_name_falls_back_to_the_legacy_file_only(
    quota_mod, tmp_path, monkeypatch
):
    monkeypatch.setenv("BOB_SINGLE_SLOT_NAME", "../evil")
    names = [p.name for p in quota_mod._claude_rate_limit_block_files(tmp_path)]
    assert names == ["claude-code-rate-limited-until.txt"]


@pytest.mark.parametrize(
    "name",
    ["claude-code-bob-rate-limited-until.txt", "claude-code-rate-limited-until.txt"],
)
def test_scoped_and_legacy_blocks_both_block_claude(quota_mod, tmp_path, name):
    _write_block(tmp_path, name)
    rows = quota_mod.check_claude_code_quota(fast=True)
    assert rows and all(not row.available for row in rows)
    assert all(row.source == "block-file" for row in rows)


@pytest.mark.parametrize("scoped_hours,legacy_hours", [(3, 120), (120, 3)])
def test_overlapping_blocks_report_latest_expiry(
    quota_mod, tmp_path, monkeypatch, scoped_hours, legacy_hours
):
    now = datetime(2026, 12, 5, 10, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(quota_mod, "datetime", FrozenDatetime)
    quota_dir = tmp_path / "state" / "backend-quota"
    for name, hours in [
        ("claude-code-bob-rate-limited-until.txt", scoped_hours),
        ("claude-code-rate-limited-until.txt", legacy_hours),
    ]:
        (quota_dir / name).write_text((now + timedelta(hours=hours)).isoformat())

    rows = quota_mod.check_claude_code_quota(fast=True)

    assert {row.model for row in rows} == {"opus", "sonnet"}
    assert all(not row.available and row.source == "block-file" for row in rows)
    assert all(row.resets_in_seconds == 120 * 3600 for row in rows)
    assert all("resets in 120h 0m" in row.reason for row in rows)
