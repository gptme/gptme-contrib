"""Regression coverage for the separate PreToolUse BM25 and routing queries."""

import json

import pytest

from tests.test_cc_match_lessons import HOOK_PATH, load_hook


def test_pretool_preserves_exempt_skill_scores(monkeypatch, tmp_path):
    hook = load_hook(HOOK_PATH)
    lesson_dir = tmp_path / "lessons"
    lesson_dir.mkdir()
    (lesson_dir / "conflict.md").write_text(
        '---\nmatch:\n  keywords: ["merge conflict"]\nstatus: active\n---\n'
        "# Conflict\n\nResolve the conflict.\n"
    )
    skills_dir = tmp_path / "skills"
    # Exempt skills retain the complete combined-query score and reasons.
    words = "zebrafish telemetry calibration drift"
    for i in range(3):
        skill = skills_dir / f"guard-{i}"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: guard-{i}\ndescription: {words}\n---\n# Guard {i}\n"
        )
    lessons = hook.scan_lessons([lesson_dir, skills_dir])
    monkeypatch.setattr(hook, "_classify_lesson", lambda path: ("exempt", 1))
    monkeypatch.setattr(hook, "TS_WEIGHT", 10.0)
    monkeypatch.setattr(
        hook,
        "load_ts_means",
        lambda paths: {path: float(path.endswith("SKILL.md")) for path in paths},
    )
    output = f"{words} merge conflict"
    kwargs = {"max_results": 3, "bm25_min_z": 6.0, "routed_skills_only": True}
    candidates = hook.score_lessons(lessons, output, use_bm25=False, **kwargs)
    assert len(candidates) == 3
    assert all(not hook._has_routing_match(m["matched_by"]) for m in candidates)
    # Keep one slot for the keyword-routed lesson after the exempt skills.
    kwargs["max_results"] = 4
    expected = hook.score_lessons(lessons, output, **kwargs)
    assert sum(bool(match.get("is_skill")) for match in expected) == 3
    for tool_text in ("", "git status"):
        result = hook.score_pretool_lessons(lessons, tool_text, output, **kwargs)
        assert [m for m in result if m.get("is_skill")] == [
            m for m in expected if m.get("is_skill")
        ]
        assert result[-1]["title"] == "Conflict"


def test_main_strips_reminders_from_both_pretool_queries(monkeypatch, tmp_path):
    hook = load_hook(HOOK_PATH)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(hook, "_GPTME_RAG_AVAILABLE", True)
    monkeypatch.setattr(hook, "load_session_state", lambda session: {})
    monkeypatch.setattr(hook, "get_workspace", lambda: tmp_path)
    monkeypatch.setattr(hook, "detect_session_category", lambda: None)
    monkeypatch.setattr(hook, "detect_harness", lambda: "claude-code")
    monkeypatch.setattr(
        hook, "extract_recent_transcript_text", lambda path: "merge conflict"
    )
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "reminder-test",
                "tool_name": "SendMessage",
                "tool_input": {
                    "message": "review changes <system-reminder>\nzebrafish telemetry\n</system-reminder>"
                },
            }
        ),
    )
    captured = {}

    def capture(*args, **kwargs):
        captured["match_text"] = args[4]
        captured["bm25_text"] = kwargs["lesson_bm25_text"]

    monkeypatch.setattr(hook, "_match_and_emit", capture)
    with pytest.raises(SystemExit) as exc:
        hook.main()
    assert exc.value.code == 0
    assert captured["match_text"] == "review changes \nmerge conflict"
    assert captured["bm25_text"] == "review changes "
