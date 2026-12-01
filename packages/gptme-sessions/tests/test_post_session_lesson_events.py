"""gptme session records take lesson events from their own receipts."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from gptme_sessions.post_session import post_session
from gptme_sessions.store import SessionStore

# `import gptme_sessions.post_session as mod` resolves to the re-exported
# function; import the function first so the module is in sys.modules.
_post_session_mod = sys.modules["gptme_sessions.post_session"]


def test_post_session_gptme_receipts_outrank_inherited_cc_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A gptme worker spawned inside a CC process tree inherits CC_SESSION_ID.

    The CC loader would then read the *parent's* lesson file. The session's own
    receipts must win, or the per-harness supply split gets another session's
    lessons.
    """
    logdir = tmp_path / "logs" / "run"
    logdir.mkdir(parents=True)
    trajectory = logdir / "conversation.jsonl"
    trajectory.write_text("{}\n", encoding="utf-8")

    receipts = tmp_path / "receipts"
    receipts.mkdir()
    (receipts / "lesson-items.jsonl").write_text(
        json.dumps(
            {
                "session_id": str(logdir),
                "event_id": "e1",
                "items": [{"item_id": "/l/own.md"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GPTME_LESSONS_ITEM_RECEIPTS_DIR", str(receipts))

    store = SessionStore(sessions_dir=tmp_path / "sessions")
    with patch.object(
        _post_session_mod,
        "load_lesson_events",
        return_value=[{"lesson_file": "/l/other.md", "lesson_name": "other"}],
    ) as inherited:
        result = post_session(
            store=store,
            harness="gptme",
            model="sonnet",
            duration_seconds=60,
            trajectory_path=trajectory,
        )
    assert [e["lesson_name"] for e in result.record.lesson_events] == ["own"]
    inherited.assert_not_called()


def test_post_session_gptme_never_reads_inherited_cc_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Receipts enabled but empty must not fall through to the CC loader."""
    logdir = tmp_path / "logs" / "run"
    logdir.mkdir(parents=True)
    trajectory = logdir / "conversation.jsonl"
    trajectory.write_text("{}\n", encoding="utf-8")
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    (receipts / "lesson-items.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setenv("GPTME_LESSONS_ITEM_RECEIPTS_DIR", str(receipts))

    store = SessionStore(sessions_dir=tmp_path / "sessions")
    with patch.object(
        _post_session_mod,
        "load_lesson_events",
        return_value=[{"lesson_file": "/l/other.md", "lesson_name": "other"}],
    ) as inherited:
        result = post_session(
            store=store,
            harness="gptme",
            model="sonnet",
            duration_seconds=60,
            trajectory_path=trajectory,
        )
    assert result.record.lesson_events == []
    inherited.assert_not_called()
