"""Tests for lesson-event ingestion (producer: the match-lessons CC hook)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from gptme_sessions.lesson_events import (
    MAX_LESSON_EVENTS,
    lesson_events_path,
    load_lesson_events,
)
from gptme_sessions.record import SessionRecord

# Standalone copies (sdist, or the package alone) lack the gptme-contrib files read below.
needs_contrib_checkout = pytest.mark.skipif(
    Path(__file__).resolve().parents[2].name != "packages",
    reason="needs a gptme-contrib checkout",
)


def _write_events(tmp_path: Path, session_id: str, events: list[dict]) -> Path:
    path = tmp_path / f"cc-session-{session_id}-lessons.jsonl"
    path.write_text(
        "".join(json.dumps(e) + "\n" for e in events),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def tmpdir_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("CC_SESSION_ID", raising=False)
    return tmp_path


class TestLessonEventsPath:
    def test_uses_tmpdir_and_hook_naming(self, tmpdir_env):
        assert lesson_events_path("abc-123") == tmpdir_env / "cc-session-abc-123-lessons.jsonl"

    def test_sanitizes_session_id(self, tmpdir_env):
        assert lesson_events_path("a/b:c@d").name == "cc-session-a_b_c_d-lessons.jsonl"

    @needs_contrib_checkout
    def test_matches_hook_implementation(self, tmpdir_env):
        """The hook can't import this package, so pin the shared contract here.

        If ``_get_lesson_events_file`` in match-lessons.py ever changes shape,
        this fails instead of silently producing files nothing reads.
        """
        hook = (
            Path(__file__).resolve().parents[3]
            / "scripts"
            / "claude-code-hooks"
            / "match-lessons.py"
        )
        assert hook.exists(), f"contract producer is missing: {hook}"
        source = hook.read_text(encoding="utf-8")
        assert 'f"cc-session-{safe_id}-lessons.jsonl"' in source
        assert re.search(r'safe_id = re\.sub\(r"\[\^a-zA-Z0-9_-\]", "_", session_id\)', source)


class TestLoadLessonEvents:
    def test_missing_file_returns_empty(self, tmpdir_env):
        assert load_lesson_events("nope") == []

    def test_no_session_id_returns_empty(self, tmpdir_env):
        assert load_lesson_events() == []

    def test_loads_events(self, tmpdir_env):
        events = [
            {"lesson_name": "A", "match_type": "keyword", "sequence_order": 1},
            {"lesson_name": "B", "match_type": "semantic", "sequence_order": 2},
        ]
        _write_events(tmpdir_env, "s1", events)
        assert load_lesson_events("s1") == events

    def test_falls_back_to_cc_session_id_env(self, tmpdir_env, monkeypatch):
        _write_events(tmpdir_env, "envid", [{"lesson_name": "A"}])
        monkeypatch.setenv("CC_SESSION_ID", "envid")
        assert load_lesson_events() == [{"lesson_name": "A"}]

    def test_skips_partial_trailing_line(self, tmpdir_env):
        path = _write_events(tmpdir_env, "s2", [{"lesson_name": "A"}])
        with path.open("a", encoding="utf-8") as f:
            f.write('{"lesson_name": "B", "match_ty')
        assert load_lesson_events("s2") == [{"lesson_name": "A"}]

    def test_skips_non_dict_entries(self, tmpdir_env):
        path = tmpdir_env / "cc-session-s3-lessons.jsonl"
        path.write_text('{"lesson_name": "A"}\n["nope"]\n\n', encoding="utf-8")
        assert load_lesson_events("s3") == [{"lesson_name": "A"}]

    def test_truncates_to_max_events(self, tmpdir_env):
        _write_events(tmpdir_env, "s4", [{"i": i} for i in range(10)])
        loaded = load_lesson_events("s4", max_events=3)
        assert loaded == [{"i": 0}, {"i": 1}, {"i": 2}]

    def test_default_cap_is_positive(self):
        assert MAX_LESSON_EVENTS > 0


class TestSessionRecordField:
    def test_defaults_to_empty_list(self):
        assert SessionRecord(session_id="x").lesson_events == []

    def test_json_null_coerced_to_empty_list(self):
        assert SessionRecord(session_id="x", lesson_events=None).lesson_events == []

    def test_round_trips_through_dict(self):
        events = [{"lesson_name": "A", "match_type": "keyword"}]
        record = SessionRecord(session_id="x", lesson_events=events)
        restored = SessionRecord.from_dict(record.to_dict())
        assert restored.lesson_events == events


def _write_receipts(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_gptme_lesson_events_from_item_receipts(tmp_path: Path) -> None:
    from gptme_sessions.lesson_events import load_gptme_lesson_events

    logdir = tmp_path / "gptme-logs-abc" / "run-x"
    other = tmp_path / "gptme-logs-abc" / "run-x-sibling"
    item = {"item_id": "/l/workflow/foo.md", "text": "secret prompt text"}
    _write_receipts(
        tmp_path / "lesson-items.jsonl",
        [
            {"session_id": str(other), "event_id": "o", "items": [item]},
            {"session_id": str(logdir), "event_id": "e1", "items": [item]},
            {"session_id": str(logdir), "event_id": "e2", "items": []},
        ],
    )
    events = load_gptme_lesson_events(logdir, receipts_dir=str(tmp_path))
    assert events == [
        {
            "lesson_file": "/l/workflow/foo.md",
            "lesson_name": "foo",
            "match_type": "keyword",
            "injection_point": "STEP_PRE",
            "sequence_order": 1,
            "event_id": "e1",
        }
    ]
    assert "secret" not in json.dumps(events)


def test_gptme_lesson_events_tail_and_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gptme_sessions.lesson_events import load_gptme_lesson_events

    logdir = tmp_path / "run"
    row = {"session_id": str(logdir), "event_id": "e", "items": [{"item_id": "/a.md"}]}
    _write_receipts(tmp_path / "lesson-items.jsonl", [row, {"pad": "x" * 500}])
    assert load_gptme_lesson_events(logdir, receipts_dir=str(tmp_path), tail_bytes=100) == []
    assert len(load_gptme_lesson_events(logdir, receipts_dir=str(tmp_path))) == 1
    monkeypatch.delenv("GPTME_LESSONS_ITEM_RECEIPTS_DIR", raising=False)
    assert load_gptme_lesson_events(logdir) == []


def test_gptme_lesson_events_skip_line_truncated_mid_character(
    tmp_path: Path,
) -> None:
    """A run killed mid-append leaves a line ending inside a multi-byte char.

    ``json.loads`` on the raw bytes then raises ``UnicodeDecodeError``, which is
    not a ``JSONDecodeError``; the bad line must be skipped, not abort the load.
    """
    from gptme_sessions.lesson_events import load_gptme_lesson_events

    logdir = tmp_path / "run"
    good = {"session_id": str(logdir), "event_id": "e1", "items": [{"item_id": "/a.md"}]}
    path = tmp_path / "lesson-items.jsonl"
    path.write_bytes(
        json.dumps(good).encode("utf-8")
        + b"\n"
        + b'{"session_id": "'
        + str(logdir).encode("utf-8")
        + b'", "event_id": "e2", "note": "\xe2\x86'
    )

    events = load_gptme_lesson_events(logdir, receipts_dir=str(tmp_path))
    assert [e["event_id"] for e in events] == ["e1"]


def test_gptme_lesson_events_accepts_symlinked_logdir(tmp_path: Path) -> None:
    """Receipts are keyed by the resolved log dir; a symlinked caller still matches."""
    from gptme_sessions.lesson_events import load_gptme_lesson_events

    real = tmp_path / "real-logs" / "run"
    real.mkdir(parents=True)
    link = tmp_path / "linked-logs"
    link.symlink_to(real.parent, target_is_directory=True)
    row = {"session_id": str(real), "event_id": "e1", "items": [{"item_id": "/a.md"}]}
    _write_receipts(tmp_path / "lesson-items.jsonl", [row])

    events = load_gptme_lesson_events(link / "run", receipts_dir=str(tmp_path))
    assert [e["event_id"] for e in events] == ["e1"]


def test_gptme_lesson_events_tail_boundary_keeps_complete_line(
    tmp_path: Path,
) -> None:
    """A tail window that starts exactly on a line boundary keeps that line."""
    from gptme_sessions.lesson_events import load_gptme_lesson_events

    logdir = tmp_path / "run"
    rows = [
        {"session_id": str(logdir), "event_id": "e1", "items": [{"item_id": "/a.md"}]},
        {"session_id": str(logdir), "event_id": "e2", "items": [{"item_id": "/b.md"}]},
    ]
    _write_receipts(tmp_path / "lesson-items.jsonl", rows)
    second_line_len = len(json.dumps(rows[1]) + "\n")
    events = load_gptme_lesson_events(
        logdir, receipts_dir=str(tmp_path), tail_bytes=second_line_len
    )
    # The window starts exactly at e2's first byte, so e1 is out of range by
    # design; dropping the partial first line must not also drop e2.
    assert [e["event_id"] for e in events] == ["e2"]
