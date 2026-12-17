"""Tests for the journal skill's no-overwrite entry helper."""

from __future__ import annotations

import datetime
import os
import subprocess
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "journal"
    / "scripts"
    / "journal-new.sh"
)


def _clean_env() -> dict[str, str]:
    """os.environ without the live harness session and journal settings, which
    would otherwise date entries by the session running the tests."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in {"CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR"}
        and not k.startswith("JOURNAL_")
    }


def run_helper(
    root: Path,
    name: str = "session",
    *,
    body: str = "# Notes\n",
    **environment: str,
) -> subprocess.CompletedProcess[str]:
    env = {**_clean_env(), "JOURNAL_ROOT": str(root), **environment}
    return subprocess.run(
        ["bash", str(SCRIPT), name],
        input=body,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_started_timestamp_selects_work_day(tmp_path: Path) -> None:
    result = run_helper(
        tmp_path,
        "late-write",
        JOURNAL_STARTED="2026-09-26T23:55:00+02:00",
    )

    target = tmp_path / "2026-09-26" / "late-write.md"
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(target)
    assert target.read_text() == "# Notes\n"


def test_explicit_work_date_creates_backdated_entry(tmp_path: Path) -> None:
    result = run_helper(tmp_path, "backfill.md", JOURNAL_DATE="2026-09-24")

    target = tmp_path / "2026-09-24" / "backfill.md"
    assert result.returncode == 0, result.stderr
    assert target.read_text() == "# Notes\n"


def test_existing_entry_is_never_overwritten(tmp_path: Path) -> None:
    first = run_helper(tmp_path, JOURNAL_DATE="2026-09-24", body="first\n")
    second = run_helper(tmp_path, JOURNAL_DATE="2026-09-24", body="second\n")

    target = tmp_path / "2026-09-24" / "session.md"
    assert first.returncode == 0
    assert second.returncode == 1
    assert "refusing to overwrite" in second.stderr
    assert target.read_text() == "first\n"


def test_conflicting_started_and_explicit_date_fail(tmp_path: Path) -> None:
    result = run_helper(
        tmp_path,
        JOURNAL_DATE="2026-09-27",
        JOURNAL_STARTED="2026-09-26T23:55:00+02:00",
    )

    assert result.returncode == 2
    assert "disagrees" in result.stderr
    assert not list(tmp_path.rglob("*.md"))


def test_invalid_date_and_path_name_fail(tmp_path: Path) -> None:
    invalid_date = run_helper(tmp_path, JOURNAL_DATE="2026-02-30")
    nested_name = run_helper(tmp_path, "../escape", JOURNAL_DATE="2026-09-24")

    assert invalid_date.returncode == 2
    assert "invalid JOURNAL_DATE" in invalid_date.stderr
    assert nested_name.returncode == 2
    assert "single non-empty filename" in nested_name.stderr
    assert not list(tmp_path.rglob("*.md"))


def _claude_session(
    tmp_path: Path, first_ts: str, later: list[str] | None = None
) -> dict[str, str]:
    """A fake transcript: a record without a timestamp, then `first_ts` and `later`."""
    sid = "0f0f0f0f-1111-2222-3333-444444444444"
    proj = tmp_path / "claude" / "projects" / "-home-x"
    proj.mkdir(parents=True)
    lines = ['{"type": "summary"}']
    for ts in [first_ts, *(later or [])]:
        lines.append(f'{{"type": "user", "timestamp": "{ts}"}}')
    (proj / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")
    return {
        "CLAUDE_CODE_SESSION_ID": sid,
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
        "TZ": "UTC",
    }


def test_claude_session_start_dates_the_entry(tmp_path: Path) -> None:
    env = _claude_session(tmp_path, "2026-12-16T23:50:00.000Z")
    result = run_helper(tmp_path / "j", "resumed", **env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "j" / "2026-12-16" / "resumed.md").exists()


def test_started_flag_prints_detected_and_explicit(tmp_path: Path) -> None:
    env = {**_clean_env(), **_claude_session(tmp_path, "2026-12-16T23:50:00.000Z")}
    detected = subprocess.run(
        ["bash", str(SCRIPT), "--started"], capture_output=True, text=True, env=env
    )
    assert detected.returncode == 0
    assert detected.stdout.strip() == "2026-12-16T23:50+00:00"

    env["JOURNAL_STARTED"] = "2026-12-17T08:00+01:00"
    explicit = subprocess.run(
        ["bash", str(SCRIPT), "--started"], capture_output=True, text=True, env=env
    )
    assert explicit.stdout.strip() == "2026-12-17T08:00+01:00"


def test_explicit_date_wins_over_session(tmp_path: Path) -> None:
    env = _claude_session(tmp_path, "2026-12-16T23:50:00.000Z")
    result = run_helper(tmp_path / "j", "late", JOURNAL_DATE="2026-12-01", **env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "j" / "2026-12-01" / "late.md").exists()


def test_missing_transcript_falls_back_to_today(tmp_path: Path) -> None:
    result = run_helper(
        tmp_path / "j",
        "x",
        CLAUDE_CODE_SESSION_ID="nope",
        CLAUDE_CONFIG_DIR=str(tmp_path / "none"),
        TZ="UTC",  # the script's fallback is the local date; compare in the same zone
    )
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "j" / today / "x.md").exists()


def test_resumed_session_dates_by_the_resume(tmp_path: Path) -> None:
    env = _claude_session(
        tmp_path,
        "2026-12-01T10:00:00.000Z",
        later=[
            "2026-12-01T12:00:00.000Z",
            "2026-12-17T18:07:00.000Z",
            "2026-12-17T19:00:00.000Z",
        ],
    )
    result = run_helper(tmp_path / "j", "resumed", **env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "j" / "2026-12-17" / "resumed.md").exists()


def test_overnight_session_keeps_its_start(tmp_path: Path) -> None:
    env = _claude_session(
        tmp_path,
        "2026-12-16T22:00:00.000Z",
        later=["2026-12-16T23:30:00.000Z", "2026-12-17T01:10:00.000Z"],
    )
    result = run_helper(tmp_path / "j", "overnight", **env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "j" / "2026-12-16" / "overnight.md").exists()


def test_nested_timestamps_in_tool_input_are_ignored(tmp_path: Path) -> None:
    env = _claude_session(tmp_path, "2026-12-16T10:00:00.000Z")
    transcript = next((tmp_path / "claude" / "projects").rglob("*.jsonl"))
    with transcript.open("a") as f:
        # Nested object serialized before the record's own top-level timestamp.
        f.write(
            '{"message": {"content": [{"type": "tool_use", "input": '
            '{"timestamp": "2026-12-30T09:00:00Z"}}]}, '
            '"timestamp": "2026-12-16T11:00:00.000Z"}\n'
        )
    result = run_helper(tmp_path / "j", "nested", **env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "j" / "2026-12-16" / "nested.md").exists()


def test_invalid_gap_setting_fails_loudly(tmp_path: Path) -> None:
    env = _claude_session(tmp_path, "2026-12-16T10:00:00.000Z")
    for bad in ("6h", "0", "-1", ""):
        result = run_helper(tmp_path / "j", "gap", JOURNAL_SESSION_GAP_H=bad, **env)
        if bad == "":
            # Empty means unset: the default applies.
            assert result.returncode == 0, result.stderr
            continue
        assert result.returncode == 2, bad
        assert "JOURNAL_SESSION_GAP_H" in result.stderr
    started = subprocess.run(
        ["bash", str(SCRIPT), "--started"],
        capture_output=True,
        text=True,
        env={**_clean_env(), **env, "JOURNAL_SESSION_GAP_H": "1d"},
    )
    assert started.returncode == 2


def test_bad_gap_setting_ignored_when_not_used(tmp_path: Path) -> None:
    env = _claude_session(tmp_path, "2026-12-16T10:00:00.000Z")
    explicit = run_helper(
        tmp_path / "j",
        "x",
        JOURNAL_DATE="2026-12-01",
        JOURNAL_SESSION_GAP_H="6h",
        **env,
    )
    assert explicit.returncode == 0, explicit.stderr
    no_session = run_helper(tmp_path / "k", "y", JOURNAL_SESSION_GAP_H="6h")
    assert no_session.returncode == 0, no_session.stderr
    helped = subprocess.run(
        ["bash", str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        env={**_clean_env(), **env, "JOURNAL_SESSION_GAP_H": "6h"},
    )
    assert helped.returncode == 0
    assert "Usage" in helped.stdout
