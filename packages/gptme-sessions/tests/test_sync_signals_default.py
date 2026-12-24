"""``sync`` extracts trajectory signals by default (gptme-contrib#3331 item 3)."""

import os
import sys
import time
from pathlib import Path

import pytest

from gptme_sessions import SessionRecord, SessionStore
from gptme_sessions.cli import main


def _setup(tmp_path: Path, monkeypatch, age_seconds: int) -> tuple[Path, list[Path]]:
    traj = tmp_path / "session.jsonl"
    traj.write_text("{}\n")
    mtime = time.time() - age_seconds
    os.utime(traj, (mtime, mtime))
    for harness in ("gptme", "codex", "copilot"):
        monkeypatch.setattr(
            f"gptme_sessions.discovery.discover_{harness}_sessions", lambda *a, **kw: []
        )
    monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [traj])
    calls: list[Path] = []

    def fake_extract(path: Path) -> dict:
        calls.append(Path(path))
        return {
            "productive": True,
            "session_duration_s": 4258,
            "deliverables": [],
            "wake_summary": {},
            "usage": {"model": "deepseek-v4.1-flash", "input_tokens": 748, "output_tokens": 373},
        }

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", fake_extract)
    return traj, calls


def _sync(tmp_path: Path, monkeypatch, *extra: str):
    sessions_dir = tmp_path / "sessions"
    argv = ["gptme-sessions", "--sessions-dir", str(sessions_dir), "sync"]
    monkeypatch.setattr(sys, "argv", [*argv, "--harness", "claude-code", *extra])
    assert main() == 0
    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    return record


@pytest.mark.parametrize(
    ("extra_args", "age_seconds", "extracts"),
    [
        ([], 3600, True),
        ([], 0, False),
        (["--signals"], 0, True),
        (["--no-signals"], 3600, False),
    ],
)
def test_which_syncs_extract_signals(
    tmp_path: Path, monkeypatch, extra_args: list[str], age_seconds: int, extracts: bool
):
    traj, calls = _setup(tmp_path, monkeypatch, age_seconds)
    record = _sync(tmp_path, monkeypatch, *extra_args)

    assert calls == ([traj] if extracts else [])
    assert record.duration_seconds == (4258 if extracts else 0)
    assert record.input_tokens == (748 if extracts else None)


def test_running_session_is_filled_by_a_later_sync(tmp_path: Path, monkeypatch, capsys):
    """A sync during a session must not freeze its partial numbers."""
    traj, calls = _setup(tmp_path, monkeypatch, age_seconds=0)
    assert _sync(tmp_path, monkeypatch).outcome == "unknown"
    assert "1 session(s) written in the last 10 minutes" in capsys.readouterr().out
    _sync(tmp_path, monkeypatch)  # already imported, still running
    assert "1 session(s) written in the last 10 minutes" in capsys.readouterr().out

    settled = time.time() - 3600
    os.utime(traj, (settled, settled))
    record = _sync(tmp_path, monkeypatch)

    assert calls == [traj]
    assert record.outcome == "productive"
    assert record.duration_seconds == 4258


def test_unchanged_trajectory_is_not_extracted_again(tmp_path: Path, monkeypatch):
    """Claude Code never reports a context window or byte sizes, so those stay None.

    Their absence must not make every later ``sync`` parse the whole file again.
    """
    traj, calls = _setup(tmp_path, monkeypatch, age_seconds=3600)
    _sync(tmp_path, monkeypatch)
    _sync(tmp_path, monkeypatch)
    assert calls == [traj]

    traj.write_text("{}\n{}\n")
    settled = time.time() - 3600
    os.utime(traj, (settled, settled))
    _sync(tmp_path, monkeypatch)
    _sync(tmp_path, monkeypatch)
    assert calls == [traj, traj]


@pytest.mark.parametrize("later", [[], ["--signals"]])
def test_usage_missing_from_a_known_outcome_is_still_filled_later(
    tmp_path: Path, monkeypatch, later: list[str]
):
    """A sync that extracts nothing must not mark the file as extracted."""
    traj, calls = _setup(tmp_path, monkeypatch, age_seconds=3600)
    record = SessionRecord(
        harness="claude-code", trajectory_path=str(traj), outcome="productive", wake_summary={}
    )
    SessionStore(sessions_dir=tmp_path / "sessions").append(record)

    assert _sync(tmp_path, monkeypatch, "--no-signals").input_tokens is None
    assert _sync(tmp_path, monkeypatch, *later).input_tokens == 748
    assert calls == [traj]


def test_explicit_signals_looks_again_at_an_unchanged_file(tmp_path: Path, monkeypatch):
    traj, calls = _setup(tmp_path, monkeypatch, age_seconds=3600)
    _sync(tmp_path, monkeypatch)
    _sync(tmp_path, monkeypatch, "--signals")
    assert calls == [traj, traj]
