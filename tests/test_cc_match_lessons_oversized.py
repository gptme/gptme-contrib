"""Lessons and skills over the per-event byte budget show as a pointer."""

import json

import pytest

from tests.test_cc_match_lessons import (
    HOOK_PATH,
    _budget_lesson,
    _patch_main_for_budget,
    _receipts,
    _run_pretool,
    _run_prompt,
    load_hook,
)


@pytest.fixture
def hook():
    return load_hook(HOOK_PATH)


def test_main_oversized_lesson_shows_its_rule_and_path_once(
    hook, tmp_path, monkeypatch, capsys
):
    """A body over the event budget can never be shown; its Rule still can."""
    big = _budget_lesson(0) | {
        "body": "# Big\n\n## Rule\nReproduce it first.\n\n## Context\n" + "x" * 9000
    }
    lessons = [big, _budget_lesson(1, 100)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    context = _run_prompt(hook, monkeypatch, capsys, "big", "k0 k1")
    assert "Reproduce it first." in context and "lessons/l0.md" in context
    assert "x" * 200 not in context
    assert "### l1\n" in context  # the small one keeps its full body
    assert _receipts(tmp_path, "big")[-1]["budget_dropped"] == 0
    assert _run_prompt(hook, monkeypatch, capsys, "big", "k0 again") == ""


def test_main_oversized_skill_shows_its_description_and_path_once(
    hook, tmp_path, monkeypatch, capsys
):
    skill = _budget_lesson(0, 9000) | {
        "path": "skills/big/SKILL.md",
        "description": "How to do the big thing",
    }
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [skill])
    context = _run_prompt(hook, monkeypatch, capsys, "skill", "k0")
    assert "How to do the big thing" in context and "skills/big/SKILL.md" in context
    assert "x" * 200 not in context
    assert _run_prompt(hook, monkeypatch, capsys, "skill", "k0 again") == ""


def test_a_prompt_does_not_repeat_the_pointer_of_a_tool_call(
    hook, tmp_path, monkeypatch, capsys
):
    big, small = (
        _budget_lesson(i, size) | {"path": f"skills/s{i}/SKILL.md"}
        for i, size in ((0, 9000), (1, 100))
    )
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [big, small])
    event = {
        "hook_event_name": "PreToolUse",
        "session_id": "tool",
        "tool_name": "Bash",
        "tool_input": {"command": "k0"},
    }
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(event))
    with pytest.raises(SystemExit):
        hook.main()
    assert "skills/s0/SKILL.md" in capsys.readouterr().out
    context = _run_prompt(hook, monkeypatch, capsys, "tool", "k0 k1")
    assert "skills/s0/SKILL.md" not in context
    assert "x" * 100 in context  # a skill that fits still shows its body


@pytest.mark.parametrize(
    ("kind", "event"),
    [
        ("lesson", "UserPromptSubmit"),
        ("lesson", "PreToolUse"),
        ("skill", "UserPromptSubmit"),
        ("skill", "PreToolUse"),
        ("small_skill", "PreToolUse"),
    ],
)
def test_transcript_recovers_final_pointer_after_state_loss(
    hook, tmp_path, monkeypatch, capsys, event, kind
):
    """Replay emitted context after /tmp state loss through the real hook entrypoint."""
    lesson = _budget_lesson(0) | {
        "body": "## Rule\nReproduce first.\n\n## Context\n" + "x" * 9000
    }
    if kind != "lesson":
        lesson["path"] = "skills/demo/SKILL.md"
    if kind == "small_skill":
        lesson["body"] = "FULL SKILL BODY"
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [lesson])
    monkeypatch.setattr(hook, "select_advisory_lessons", lambda m, _i: m)
    if event == "PreToolUse":
        context = _run_pretool(hook, monkeypatch, capsys, "lost", "echo k0")
    else:
        context = _run_prompt(hook, monkeypatch, capsys, "lost", "k0")
    assert lesson["path"] in context
    assert "x" * 200 not in context
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": context}})
        + "\n"
    )
    hook._state_file("lost").unlink()
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "lost",
                "prompt": "k0 again",
                "transcript_path": str(transcript),
            }
        ),
    )
    with pytest.raises(SystemExit) as exc_info:
        hook.main()
    assert exc_info.value.code == 0
    recovered = json.loads(capsys.readouterr().out)["hookSpecificOutput"].get(
        "additionalContext", ""
    )
    if kind == "small_skill":
        assert "FULL SKILL BODY" in recovered
    else:
        assert recovered == ""


@pytest.mark.parametrize("filename", ["SKILL.md", "fact.md"])
def test_oversized_memory_is_dropped_even_with_a_skill_filename(
    hook, tmp_path, monkeypatch, capsys, filename
):
    memory = _budget_lesson(0, 9000) | {
        "path": str(tmp_path / "memory" / filename),
        "is_memory": True,
    }
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [])
    monkeypatch.setattr(hook, "score_memories", lambda *_a, **_kw: [memory])
    assert _run_prompt(hook, monkeypatch, capsys, "memory", "k0") == ""
    assert _receipts(tmp_path, "memory")[-1]["reason"] == "byte_budget"


def test_main_oversized_without_a_rule_is_still_dropped(
    hook, tmp_path, monkeypatch, capsys
):
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [_budget_lesson(0, 9000)])
    assert _run_prompt(hook, monkeypatch, capsys, "norule", "k0") == ""
    assert _receipts(tmp_path, "norule")[-1]["reason"] == "byte_budget"


def test_lesson_that_only_misses_the_session_remainder_is_no_pointer(
    hook, tmp_path, monkeypatch, capsys
):
    """It fits a fresh session, so a later one can show it whole."""
    lesson = _budget_lesson(1) | {"body": "## Rule\nR.\n\n## Context\n" + "x" * 3000}
    _patch_main_for_budget(
        hook, tmp_path, monkeypatch, [_budget_lesson(0, 3000), lesson]
    )
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, "5000")
    assert "### l0\n" in _run_prompt(hook, monkeypatch, capsys, "rest", "k0")
    assert _run_prompt(hook, monkeypatch, capsys, "rest", "k1") == ""


@pytest.mark.parametrize("event_budget", ["8000", "0"])
def test_lesson_over_the_whole_session_budget_shows_its_rule(
    hook, tmp_path, monkeypatch, capsys, event_budget
):
    lesson = _budget_lesson(0) | {"body": "## Rule\nR it.\n\n## Context\n" + "x" * 3000}
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [lesson])
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, event_budget)
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, "1000")
    context = _run_prompt(hook, monkeypatch, capsys, "small", "k0")
    assert "R it." in context and "x" * 200 not in context
