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


def test_resumed_claude_code_session_refreshes_totals_and_outcome(tmp_path: Path, monkeypatch):
    """Resuming a settled Claude Code session updates duration, tokens, and noop->productive."""
    traj = tmp_path / "session.jsonl"
    traj.write_text("{}\n")
    settled = time.time() - 3600
    os.utime(traj, (settled, settled))
    for harness in ("gptme", "codex", "copilot"):
        monkeypatch.setattr(
            f"gptme_sessions.discovery.discover_{harness}_sessions", lambda *a, **kw: []
        )
    monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [traj])

    results = iter(
        [
            {
                "productive": False,
                "session_duration_s": 120,
                "deliverables": [],
                "wake_summary": {},
                "usage": {
                    "model": "claude-sonnet-4-6",
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "total_tokens": 600,
                },
            },
            {
                "productive": True,
                "session_duration_s": 900,
                "deliverables": ["commit abc1234"],
                "wake_summary": {},
                "usage": {
                    "model": "claude-sonnet-4-6",
                    "input_tokens": 2500,
                    "output_tokens": 800,
                    "total_tokens": 3300,
                },
            },
        ]
    )
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", lambda _path: next(results))

    first = _sync(tmp_path, monkeypatch)
    assert first.outcome == "noop"
    assert first.duration_seconds == 120
    assert first.input_tokens == 500
    assert first.token_count == 600

    # Session resumes and grows, then settles again.
    traj.write_text("{}\n{}\n")
    os.utime(traj, (settled + 60, settled + 60))
    second = _sync(tmp_path, monkeypatch)
    assert second.outcome == "productive"
    assert second.duration_seconds == 900
    assert second.input_tokens == 2500
    assert second.output_tokens == 800
    assert second.token_count == 3300
    assert second.deliverables == ["commit abc1234"]


def test_resumed_session_preserves_operator_annotations(tmp_path: Path, monkeypatch):
    """Monotonic refresh on resumed non-Pi sessions leaves annotated_fields untouched."""
    traj = tmp_path / "session.jsonl"
    traj.write_text("{}\n")
    settled = time.time() - 3600
    os.utime(traj, (settled, settled))
    for harness in ("gptme", "codex", "copilot"):
        monkeypatch.setattr(
            f"gptme_sessions.discovery.discover_{harness}_sessions", lambda *a, **kw: []
        )
    monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [traj])
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path",
        lambda _path: {
            "productive": True,
            "session_duration_s": 900,
            "deliverables": [],
            "wake_summary": {},
            "usage": {"input_tokens": 2500, "output_tokens": 800},
        },
    )

    sessions_dir = tmp_path / "sessions"
    record = SessionRecord(
        harness="claude-code",
        trajectory_path=str(traj),
        trajectory_revision="0:0",
        outcome="noop",
        duration_seconds=120,
        input_tokens=500,
        annotated_fields=["outcome", "duration_seconds"],
    )
    SessionStore(sessions_dir=sessions_dir).append(record)

    updated = _sync(tmp_path, monkeypatch)
    assert updated.outcome == "noop"
    assert updated.duration_seconds == 120
    assert updated.input_tokens == 2500


def test_resumed_non_pi_session_preserves_zero_cost_when_usage_omits_cost(
    tmp_path: Path, monkeypatch
):
    """Unannotated cost_usd=0.0 on non-Pi/agy harnesses is preserved when usage omits cost."""
    traj = tmp_path / "session.jsonl"
    traj.write_text("{}\n")
    settled = time.time() - 3600
    os.utime(traj, (settled, settled))
    for harness in ("gptme", "codex", "copilot"):
        monkeypatch.setattr(
            f"gptme_sessions.discovery.discover_{harness}_sessions", lambda *a, **kw: []
        )
    monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [traj])
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path",
        lambda _path: {
            "productive": True,
            "session_duration_s": 900,
            "deliverables": [],
            "wake_summary": {},
            "usage": {"input_tokens": 2500, "output_tokens": 800},
        },
    )

    sessions_dir = tmp_path / "sessions"
    record = SessionRecord(
        harness="claude-code",
        trajectory_path=str(traj),
        trajectory_revision="0:0",
        outcome="noop",
        duration_seconds=120,
        input_tokens=500,
        cost_usd=0.0,
    )
    SessionStore(sessions_dir=sessions_dir).append(record)

    updated = _sync(tmp_path, monkeypatch)
    assert updated.cost_usd == 0.0
    assert updated.input_tokens == 2500


@pytest.mark.parametrize("age_seconds", [0, 3600])
def test_gptme_dir_without_conversation_jsonl_no_warning_or_still_writing(
    tmp_path: Path, monkeypatch, capsys, age_seconds: int
):
    """A gptme session dir without conversation.jsonl cannot be extracted: no warning, not deferred."""
    session_dir = tmp_path / "2026-12-26-empty-session"
    session_dir.mkdir()
    mtime = time.time() - age_seconds
    os.utime(session_dir, (mtime, mtime))

    for harness in ("cc", "codex", "copilot"):
        monkeypatch.setattr(
            f"gptme_sessions.discovery.discover_{harness}_sessions", lambda *a, **kw: []
        )
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [session_dir]
    )

    sessions_dir = tmp_path / "sessions"
    argv = ["gptme-sessions", "--sessions-dir", str(sessions_dir), "sync", "--harness", "gptme"]
    monkeypatch.setattr(sys, "argv", argv)

    # First sync imports the directory entry; second sync sees it as existing.
    assert main() == 0
    out1 = capsys.readouterr()
    assert "written in the last 10 minutes" not in out1.out
    assert "trajectory not found" not in out1.err

    assert main() == 0
    out2 = capsys.readouterr()
    assert "written in the last 10 minutes" not in out2.out
    assert "trajectory not found" not in out2.err


def test_resumed_session_keeps_the_labels_its_caller_recorded(tmp_path: Path, monkeypatch):
    """post_session() stores the caller's model and effort; a refresh keeps them."""
    traj = tmp_path / "session.jsonl"
    traj.write_text("{}\n")
    settled = time.time() - 3600
    os.utime(traj, (settled, settled))
    for harness in ("gptme", "codex", "copilot"):
        monkeypatch.setattr(
            f"gptme_sessions.discovery.discover_{harness}_sessions", lambda *a, **kw: []
        )
    monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [traj])
    usage = {
        "model": "claude-sonnet-4-6-20260101",
        "provider": "anthropic",
        "reasoning_effort": "low",
        "stop_reason": "end_turn",
        "input_tokens": 2500,
    }
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path",
        lambda _path: {"productive": True, "session_duration_s": 900, "usage": usage},
    )
    SessionStore(sessions_dir=tmp_path / "sessions").append(
        SessionRecord(
            harness="claude-code",
            trajectory_path=str(traj),
            trajectory_revision="0:0",
            outcome="productive",
            model="sonnet",
            reasoning_effort="high",
            stop_reason="tool_use",
            input_tokens=500,
        )
    )

    updated = _sync(tmp_path, monkeypatch)
    assert (updated.model, updated.reasoning_effort) == ("sonnet", "high")
    # What the caller left out, and what only the file knows, still comes from the file.
    assert (updated.provider, updated.stop_reason) == ("anthropic", "end_turn")
    assert updated.input_tokens == 2500
