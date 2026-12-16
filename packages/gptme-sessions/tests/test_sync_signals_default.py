"""``sync`` extracts trajectory signals by default (gptme-contrib#3331 item 3)."""

from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("extra_args", "extracts"),
    [([], True), (["--signals"], True), (["--no-signals"], False)],
)
def test_sync_extracts_signals_by_default(
    tmp_path: Path, monkeypatch, extra_args: list[str], extracts: bool
):
    """Plain ``sync`` fills duration, tokens and model (gptme-contrib#3331 item 3)."""
    import sys

    from gptme_sessions.cli import main
    from gptme_sessions import SessionStore

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n")
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])
    calls: list[Path] = []

    def fake_extract(path: Path) -> dict:
        calls.append(Path(path))
        return {
            "productive": True,
            "session_duration_s": 4258,
            "deliverables": [],
            "usage": {"model": "deepseek-v4.1-flash", "input_tokens": 748, "output_tokens": 373},
        }

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", fake_extract)
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gptme-sessions",
            "--sessions-dir",
            str(sessions_dir),
            "sync",
            "--harness",
            "claude-code",
            *extra_args,
        ],
    )
    assert main() == 0

    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    if extracts:
        assert calls == [fake_file]
        assert record.duration_seconds == 4258
        assert record.input_tokens == 748
        assert record.output_tokens == 373
        assert record.model == "deepseek-v4.1-flash"
        assert record.outcome == "productive"
    else:
        assert calls == []
        assert record.duration_seconds == 0
        assert record.input_tokens is None


def test_default_sync_refreshes_session_that_grew_after_first_sync(tmp_path: Path, monkeypatch):
    """A session synced mid-run must pick up its final numbers on a later sync.

    Greptile P1 on gptme-contrib#3334: default sync reads in-progress files, and
    a record with a known (non-``unknown``) outcome and filled usage never
    re-extracted, so the partial snapshot stayed frozen.
    """
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n")
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    snapshots = iter(
        [
            {
                "productive": False,
                "session_duration_s": 5,
                "deliverables": [],
                "usage": {"model": "m", "input_tokens": 10, "output_tokens": 5},
            },
            {
                "productive": True,
                "session_duration_s": 900,
                "deliverables": [],
                "usage": {"model": "m", "input_tokens": 4000, "output_tokens": 2000},
            },
        ]
    )
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", lambda path: next(snapshots))
    sessions_dir = tmp_path / "sessions"
    argv = [
        "gptme-sessions",
        "--sessions-dir",
        str(sessions_dir),
        "sync",
        "--harness",
        "claude-code",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 0
    (partial,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert partial.duration_seconds == 5
    assert partial.outcome != "productive"

    fake_file.write_text("{}\n{}\n")  # the session kept writing
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 0
    (final,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert final.duration_seconds == 900
    assert final.input_tokens == 4000
    assert final.output_tokens == 2000
    assert final.outcome == "productive"
