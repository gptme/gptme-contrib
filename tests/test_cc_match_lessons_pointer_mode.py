"""Pointer rendering of lessons (ErikBjare/bob#2164).

With ``CONTEXT_RENDER_MODE=pointer`` a lesson renders as its verbatim Rule plus
its source path, skills point on both events, and later Read/Bash body reads of
a pointed document leave a ``pointer_fetch`` receipt.
"""

import importlib.util
import json
from pathlib import Path

import pytest

HOOK_PATH = (
    Path(__file__).parent.parent / "scripts" / "claude-code-hooks" / "match-lessons.py"
)

RULE_BODY = """# Demo Lesson

## Rule
Always do X before Y.

Second paragraph of the rule, with `code`.

### Sub-heading inside the rule
- bullet stays

```bash
## not a heading inside a fence
```

## Context
CONTEXT TEXT

## Pattern
PATTERN TEXT
"""


@pytest.fixture(autouse=True)
def _private_tmpdir(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))


@pytest.fixture
def hook():
    spec = importlib.util.spec_from_file_location("match_lessons_ptr", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def lp(hook):
    return hook._lp


@pytest.fixture
def pointer(monkeypatch):
    monkeypatch.setenv("CONTEXT_RENDER_MODE", "pointer")


def _lesson(path: str, body: str = RULE_BODY, **extra) -> dict:
    return {"path": path, "title": Path(path).stem, "body": body, **extra}


def _skill(path: str) -> dict:
    return {
        "path": path,
        "title": "demo-skill",
        "body": "FULL SKILL BODY",
        "description": "Demo skill description.",
    }


# --- Rule extraction ---


def test_extract_rule_keeps_multiline_section_and_fenced_hashes(lp):
    rule = lp.extract_rule(RULE_BODY)
    assert rule.startswith("Always do X before Y.")
    assert "Second paragraph" in rule
    assert "### Sub-heading inside the rule" in rule
    assert "## not a heading inside a fence" in rule
    assert "CONTEXT TEXT" not in rule


@pytest.mark.parametrize(
    "body",
    ["# T\n\n## Context\nno rule here\n", "# T\n\n## Rule\n\n## Context\nx\n", ""],
)
def test_extract_rule_missing_or_empty_is_none(lp, body):
    assert lp.extract_rule(body) is None


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse"])
@pytest.mark.parametrize("real_rule", [False, True])
@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_fenced_template_does_not_replace_rule(hook, pointer, event, real_rule, fence):
    body = (
        "# Authoring lessons\n\n## Context\nTemplate example:\n\n"
        f"{fence}markdown\n## Rule\nEXAMPLE RULE ONLY\n{fence}\n\n"
    )
    if real_rule:
        body += "## Rule\nACTUAL RULE\n\n## Pattern\nFULL PATTERN\n"
    else:
        body += "## Pattern\nFULL PATTERN\n"
    context = hook.format_lessons(
        [_lesson("/ws/lessons/authoring.md", body)], set(), event_type=event
    )
    if real_rule:
        assert "**Rule**: ACTUAL RULE" in context
        assert "EXAMPLE RULE ONLY" not in context
        assert "FULL PATTERN" not in context
    else:
        assert "lesson pointer" not in context
        assert body.strip() in context


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse"])
def test_commented_rule_keeps_full_body(hook, pointer, event):
    body = (
        "<!--\n## Rule\nObsolete instruction\n-->\n\n"
        "## Rule\nActual instruction\n\n## Context\nx"
    )
    context = hook.format_lessons(
        [_lesson("/ws/lessons/commented.md", body)], set(), event_type=event
    )
    assert "(lesson pointer)" not in context
    assert body in context


# --- Rendering ---


def test_full_mode_is_unchanged(hook, monkeypatch):
    monkeypatch.delenv("CONTEXT_RENDER_MODE", raising=False)
    lesson = _lesson("/ws/lessons/demo.md")
    for event in ("UserPromptSubmit", "PreToolUse"):
        context = hook.format_lessons([lesson], set(), event_type=event)
        assert "CONTEXT TEXT" in context
        assert "lesson pointer" not in context
    prompt_skill = hook.format_lessons(
        [_skill("/ws/skills/demo/SKILL.md")], set(), "UserPromptSubmit"
    )
    assert "FULL SKILL BODY" in prompt_skill


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse"])
def test_pointer_mode_renders_rule_and_path(hook, pointer, event):
    lesson = _lesson("/ws/lessons/workflow/demo.md")
    context = hook.format_lessons([lesson], set(), event_type=event)
    assert "### demo (lesson pointer)" in context
    assert "*Source: /ws/lessons/workflow/demo.md*" in context
    assert "**Rule**: Always do X before Y." in context
    assert "Second paragraph of the rule" in context
    assert "`/ws/lessons/workflow/demo.md`" in context
    assert "CONTEXT TEXT" not in context and "PATTERN TEXT" not in context


def test_pointer_mode_without_rule_keeps_full_body(hook, pointer):
    """Missing extraction must never silently remove the rule."""
    lesson = _lesson("/ws/lessons/norule.md", body="# T\n\n## Context\nBODY ONLY\n")
    context = hook.format_lessons([lesson], set(), event_type="UserPromptSubmit")
    assert "BODY ONLY" in context
    assert "lesson pointer" not in context


def test_pointer_mode_keeps_memory_bodies(hook, pointer):
    memory = _lesson("/ws/memory/fact.md", is_memory=True)
    context = hook.format_lessons([memory], set(), event_type="UserPromptSubmit")
    assert "CONTEXT TEXT" in context
    assert "lesson pointer" not in context


def test_pointer_mode_skill_points_on_prompt_too(hook, pointer):
    skill = _skill("/ws/skills/demo/SKILL.md")
    context = hook.format_lessons([skill], set(), event_type="UserPromptSubmit")
    assert "(skill pointer)" in context
    assert "FULL SKILL BODY" not in context


def test_transcript_lesson_pointer_counts_only_with_pointers(hook, pointer, tmp_path):
    lesson = _lesson("/ws/lessons/demo.md")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps({"c": hook.format_lessons([lesson], set(), "PreToolUse")}) + "\n"
    )
    # Pointer mode always counts pointers: no repeat pointer on any event.
    assert lesson["path"] in hook.get_already_injected("s", str(transcript))


def test_transcript_lesson_pointer_does_not_block_full_mode(
    hook, tmp_path, monkeypatch
):
    monkeypatch.setenv("CONTEXT_RENDER_MODE", "pointer")
    lesson = _lesson("/ws/lessons/demo.md")
    rendered = hook.format_lessons([lesson], set(), "PreToolUse")
    monkeypatch.delenv("CONTEXT_RENDER_MODE")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"c": rendered}) + "\n")
    assert lesson["path"] not in hook.get_already_injected("s", str(transcript))


# --- Through main(): dedup and fetch receipts ---


def _patch_main(hook, tmp_path, monkeypatch, lessons):
    monkeypatch.setattr(hook, "get_workspace", lambda: tmp_path)
    monkeypatch.setattr(hook, "load_lesson_dirs", lambda _ws: [])
    monkeypatch.setattr(hook, "scan_lessons", lambda _dirs: lessons)
    monkeypatch.setattr(hook, "score_memories", lambda *_a, **_k: [])
    monkeypatch.setattr(hook, "select_advisory_lessons", lambda m, _i: m)
    monkeypatch.setattr(hook, "_apply_lesson_dropout", lambda m, *_a, **_k: m)
    monkeypatch.setattr(hook, "extract_tool_sequence", lambda _p: [])
    monkeypatch.setattr(hook, "log_trajectory_match", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "_log_lesson_events", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "PRETOOL_COOLDOWN_SECONDS", 0)
    monkeypatch.setenv(hook.PROMPT_REPEAT_WINDOW_ENV, "0")
    monkeypatch.delenv(hook.EVENT_BYTE_BUDGET_ENV, raising=False)
    monkeypatch.delenv(hook.SESSION_BYTE_BUDGET_ENV, raising=False)

    def score(items, text, **_kw):
        return [dict(m, score=1.0) for m in items if "trigger" in text]

    monkeypatch.setattr(hook, "score_lessons", score)
    monkeypatch.setattr(
        hook,
        "score_pretool_lessons",
        lambda items, bm25, text, **kw: score(items, text),
    )


def _run(hook, monkeypatch, capsys, payload: dict) -> str:
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
    with pytest.raises(SystemExit) as exc_info:
        hook.main()
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    if not out.strip():
        return ""
    return str(json.loads(out)["hookSpecificOutput"].get("additionalContext", ""))


def _prompt(sid: str, text: str) -> dict:
    return {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": text}


def _tool(sid: str, name: str, tool_input: dict) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": sid,
        "tool_name": name,
        "tool_input": tool_input,
    }


def _fetches(tmp_path, sid):
    path = tmp_path / f"cc-session-{sid}-lessons-receipts.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return [r for r in rows if r.get("record_type") == "pointer_fetch"]


def test_pointer_not_repeated_and_read_receipted(
    hook, pointer, tmp_path, monkeypatch, capsys
):
    lesson_file = tmp_path / "lessons" / "demo.md"
    lesson_file.parent.mkdir()
    lesson_file.write_text(RULE_BODY)
    lesson = _lesson(str(lesson_file))
    _patch_main(hook, tmp_path, monkeypatch, [lesson])

    first = _run(hook, monkeypatch, capsys, _prompt("p1", "trigger please"))
    assert "(lesson pointer)" in first and "CONTEXT TEXT" not in first
    state = hook.load_session_state("p1")
    assert state.get("pointed") == [str(lesson_file)]
    assert state.get("injected") == []

    # A repeat match emits nothing: the pointer was already delivered.
    assert _run(hook, monkeypatch, capsys, _prompt("p1", "trigger again")) == ""
    assert _fetches(tmp_path, "p1") == []  # emission is not a fetch

    # A later native read of the body is receipted, with its byte size.
    _run(
        hook, monkeypatch, capsys, _tool("p1", "Read", {"file_path": str(lesson_file)})
    )
    _run(
        hook,
        monkeypatch,
        capsys,
        _tool("p1", "Bash", {"command": f"sed -n 1,40p {lesson_file}"}),
    )
    fetches = _fetches(tmp_path, "p1")
    assert [f["tool"] for f in fetches] == ["Read", "Bash"]
    assert all(f["path"] == str(lesson_file) for f in fetches)
    assert all(f["body_bytes"] == len(RULE_BODY.encode()) for f in fetches)
    assert all(f["render_mode"] == "pointer" for f in fetches)


def test_fetch_receipt_survives_pretool_cooldown(
    hook, pointer, tmp_path, monkeypatch, capsys
):
    lesson_file = tmp_path / "demo.md"
    lesson_file.write_text(RULE_BODY)
    _patch_main(hook, tmp_path, monkeypatch, [])
    monkeypatch.setattr(hook, "PRETOOL_COOLDOWN_SECONDS", 3600)
    hook.update_session_state(
        "c1",
        lambda s: s.update(pointed=[str(lesson_file)], last_pretool=10**12),
    )
    assert (
        _run(
            hook,
            monkeypatch,
            capsys,
            _tool("c1", "Read", {"file_path": str(lesson_file)}),
        )
        == ""
    )
    assert len(_fetches(tmp_path, "c1")) == 1


def test_unrelated_reads_write_no_fetch(hook, pointer, tmp_path, monkeypatch, capsys):
    _patch_main(hook, tmp_path, monkeypatch, [])
    hook.update_session_state("u1", lambda s: s.update(pointed=["/ws/lessons/a.md"]))
    _run(hook, monkeypatch, capsys, _tool("u1", "Read", {"file_path": "/ws/other.md"}))
    _run(hook, monkeypatch, capsys, _tool("u1", "Bash", {"command": "ls /ws"}))
    path = tmp_path / "cc-session-u1-lessons-receipts.jsonl"
    rows = path.read_text().splitlines() if path.exists() else []
    assert not [r for r in rows if "pointer_fetch" in r]


def test_skill_pointer_fetch_is_receipted_in_full_mode(
    hook, tmp_path, monkeypatch, capsys
):
    """Existing PreToolUse skill pointers gain follow-through receipts too."""
    monkeypatch.delenv("CONTEXT_RENDER_MODE", raising=False)
    skill_file = tmp_path / "skills" / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("FULL SKILL BODY")
    _patch_main(hook, tmp_path, monkeypatch, [])
    hook.update_session_state("f1", lambda s: s.update(pointed=[str(skill_file)]))
    _run(hook, monkeypatch, capsys, _tool("f1", "Read", {"file_path": str(skill_file)}))
    (fetch,) = _fetches(tmp_path, "f1")
    assert fetch["render_mode"] == "full"


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse"])
def test_memory_named_skill_keeps_body(hook, pointer, event):
    memory = _lesson("/ws/memory/SKILL.md", is_memory=True)
    context = hook.format_lessons([memory], set(), event_type=event)
    assert "CONTEXT TEXT" in context
    assert "(skill pointer)" not in context


def test_prompt_rechecks_pointer_committed_after_snapshot(
    hook, pointer, tmp_path, monkeypatch, capsys
):
    lesson = _lesson(str(tmp_path / "lessons" / "demo.md"))
    _patch_main(hook, tmp_path, monkeypatch, [lesson])
    original = hook.get_already_injected

    def concurrent_commit(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        # The tool hook commits its pointer after the prompt's snapshot but
        # before the prompt reserves budget and takes its locked claim.
        hook.update_session_state(
            "race", lambda state: state.update(pointed=[lesson["path"]])
        )
        return snapshot

    monkeypatch.setattr(hook, "get_already_injected", concurrent_commit)
    assert _run(hook, monkeypatch, capsys, _prompt("race", "trigger please")) == ""
    assert hook.load_session_state("race")["budget_bytes"] == 0


def test_missing_helper_renders_full(hook, pointer, monkeypatch):
    """A copied hook without lesson_pointer.py falls back to the default."""
    monkeypatch.setattr(hook, "_lp", None)
    assert hook.pointer_mode() is False
    context = hook.format_lessons([_lesson("/ws/lessons/d.md")], set(), "PreToolUse")
    assert "CONTEXT TEXT" in context and "lesson pointer" not in context
