"""Tests for the Claude Code match-lessons hook."""

import builtins
import importlib.util
import json
import signal
import sys
import time
from pathlib import Path

import pytest


def load_hook(script_path: Path):
    """Load the match-lessons script as a module."""
    spec = importlib.util.spec_from_file_location("match_lessons", script_path)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


HOOK_PATH = (
    Path(__file__).parent.parent / "scripts" / "claude-code-hooks" / "match-lessons.py"
)


@pytest.fixture(autouse=True)
def _private_tmpdir(tmp_path, monkeypatch):
    """Keep per-session receipt and event files out of the real /tmp.

    The hook writes ``$TMPDIR/cc-session-<id>-lessons*.jsonl``; production
    readers scan that directory, so test sessions must never land there.
    """
    monkeypatch.setenv("TMPDIR", str(tmp_path))


@pytest.fixture
def hook():
    return load_hook(HOOK_PATH)


@pytest.fixture
def lesson_dir(tmp_path):
    """Create a temporary lesson directory with a sample lesson."""
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    (lessons / "sample.md").write_text(
        '---\nmatch:\n  keywords:\n    - "merge conflict"\n    - "resolve PR conflicts"\nstatus: active\n---\n# Sample Lesson\n\n## Rule\nDo the thing.\n'
    )
    (lessons / "archived.md").write_text(
        '---\nmatch:\n  keywords:\n    - "merge conflict"\nstatus: archived\n---\n# Archived Lesson\n\nOld content.\n'
    )
    return lessons


@pytest.fixture
def workspace(tmp_path, lesson_dir):
    """Create a minimal gptme workspace."""
    (tmp_path / "gptme.toml").write_text('[lessons]\ndirs = ["lessons"]\n')
    return tmp_path


# --- keyword_to_regex ---


def test_keyword_to_regex_basic(hook):
    pattern = hook.keyword_to_regex("merge conflict")
    assert pattern is not None
    assert pattern.search("there is a merge conflict here")


def test_keyword_to_regex_case_insensitive(hook):
    pattern = hook.keyword_to_regex("Merge Conflict")
    assert pattern is not None
    assert pattern.search("MERGE CONFLICT")


def test_keyword_to_regex_wildcard(hook):
    pattern = hook.keyword_to_regex("git * failed")
    assert pattern is not None
    assert pattern.search("git push failed")
    assert pattern.search("git rebase failed")


def test_keyword_to_regex_bare_star_returns_none(hook):
    assert hook.keyword_to_regex("*") is None


def test_keyword_to_regex_empty_returns_none(hook):
    assert hook.keyword_to_regex("") is None


# --- scan_lessons ---


def test_scan_lessons_basic(hook, lesson_dir):
    lessons = hook.scan_lessons([lesson_dir])
    assert len(lessons) == 1  # archived lesson excluded
    assert lessons[0]["title"] == "Sample Lesson"
    assert "merge conflict" in lessons[0]["keywords"]


def test_scan_lessons_skips_readme(hook, tmp_path):
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "README.md").write_text("# README\nNot a lesson.\n")
    (lessons_dir / "real.md").write_text(
        '---\nmatch:\n  keywords:\n    - "real keyword"\nstatus: active\n---\n# Real\n\nContent.\n'
    )
    result = hook.scan_lessons([lessons_dir])
    assert len(result) == 1
    assert result[0]["title"] == "Real"


def test_scan_lessons_skips_node_modules(hook, tmp_path):
    """Files under node_modules must not be included, even with valid frontmatter."""
    lessons_dir = tmp_path / "skills"
    lessons_dir.mkdir()
    # A legitimate skill
    (lessons_dir / "real-skill.md").write_text(
        "---\nname: real-skill\ndescription: A real skill\nstatus: active\n---\n# Real Skill\n\nContent.\n"
    )
    # An npm package agent file — should be excluded
    node_agents = (
        lessons_dir / "my-tool" / "node_modules" / "playwright" / "lib" / "agents"
    )
    node_agents.mkdir(parents=True)
    (node_agents / "playwright-test-generator.agent.md").write_text(
        "---\nname: playwright-test-generator\ndescription: Use this agent to generate Playwright tests\n---\n# Generator\n\nContent.\n"
    )
    result = hook.scan_lessons([lessons_dir])
    paths = [r["path"] for r in result]
    assert all(
        "node_modules" not in p for p in paths
    ), f"node_modules file leaked into scan: {paths}"
    assert len(result) == 1
    assert result[0]["title"] == "Real Skill"


def test_scan_lessons_skips_git_and_cache(hook, tmp_path):
    """Files under .git / __pycache__ / .venv must not be included."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "good.md").write_text(
        '---\nmatch:\n  keywords:\n    - "good"\nstatus: active\n---\n# Good\n\nContent.\n'
    )
    for skip_dir in (".git", "__pycache__", ".venv"):
        d = lessons_dir / skip_dir
        d.mkdir()
        (d / "hidden.md").write_text(
            '---\nmatch:\n  keywords:\n    - "hidden"\nstatus: active\n---\n# Hidden\n\nContent.\n'
        )
    result = hook.scan_lessons([lessons_dir])
    assert len(result) == 1
    assert result[0]["title"] == "Good"


def test_scan_lessons_dedup_by_filename(hook, tmp_path):
    """First-dir-wins deduplication by filename."""
    dir1 = tmp_path / "dir1"
    dir2 = tmp_path / "dir2"
    dir1.mkdir()
    dir2.mkdir()
    (dir1 / "foo.md").write_text(
        '---\nmatch:\n  keywords:\n    - "dir1 lesson"\nstatus: active\n---\n# Dir1 Lesson\n\nContent from dir1.\n'
    )
    (dir2 / "foo.md").write_text(
        '---\nmatch:\n  keywords:\n    - "dir2 lesson"\nstatus: active\n---\n# Dir2 Lesson\n\nContent from dir2.\n'
    )
    result = hook.scan_lessons([dir1, dir2])
    assert len(result) == 1
    assert "dir1 lesson" in result[0]["keywords"]


# --- score_lessons ---


def test_score_lessons_matches(hook, lesson_dir):
    lessons = hook.scan_lessons([lesson_dir])
    results = hook.score_lessons(lessons, "I have a merge conflict to resolve")
    assert len(results) == 1
    assert results[0]["title"] == "Sample Lesson"


def test_score_lessons_no_match(hook, lesson_dir):
    lessons = hook.scan_lessons([lesson_dir])
    results = hook.score_lessons(lessons, "something completely unrelated")
    assert results == []


def test_score_pretool_lessons_bm25_only_on_tool_input(hook, tmp_path):
    """Previous output routes keyword lessons, but BM25 overlap alone needs the input."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "routed.md").write_text(
        '---\nmatch:\n  keywords:\n    - "merge conflict"\nstatus: active\n---\n'
        "# Routed\n\nResolve it.\n"
    )
    (lessons_dir / "bm25.md").write_text(
        '---\nmatch:\n  keywords:\n    - "never present phrase"\n'
        'description: "zebrafish telemetry calibration drift"\nstatus: active\n---\n'
        "# Zebrafish telemetry\n\nZebrafish telemetry calibration drift.\n"
    )
    lessons = hook.scan_lessons([lessons_dir])
    output = "CONFLICT: merge conflict in a.py\nzebrafish telemetry calibration drift"
    kwargs = {"bm25_min_z": 6.0, "max_results": 3}

    def titles(matches):
        return sorted(m["title"] for m in matches)

    # Precondition: scoring the combined text admits the lesson via BM25 alone.
    assert "Zebrafish telemetry" in titles(
        hook.score_lessons(lessons, output, **kwargs)
    )
    got = hook.score_pretool_lessons(lessons, "git status", output, **kwargs)
    assert titles(got) == ["Routed"]
    got = hook.score_pretool_lessons(
        lessons, "cat zebrafish_telemetry_calibration_drift.log", output, **kwargs
    )
    assert "Zebrafish telemetry" in titles(got)


def test_score_lessons_respects_max(hook, tmp_path):
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    for i in range(5):
        (lessons_dir / f"lesson{i}.md").write_text(
            f'---\nmatch:\n  keywords:\n    - "common keyword {i}"\n    - "trigger word"\nstatus: active\n---\n# Lesson {i}\n\nContent {i}.\n'
        )
    lessons = hook.scan_lessons([lessons_dir])
    results = hook.score_lessons(lessons, "trigger word is here", max_results=3)
    assert len(results) <= 3


def test_skill_cap_preserves_lessons_and_exempt_skills(hook, monkeypatch):
    monkeypatch.setattr(
        hook,
        "_classify_lesson",
        lambda path: ("exempt" if path == "guard" else "unknown", 1),
    )
    matches = [
        {"path": "lesson", "is_skill": False},
        {"path": "skill-a", "is_skill": True},
        {"path": "guard", "is_skill": True},
        {"path": "skill-b", "is_skill": True},
    ]

    kept = hook.apply_skill_cap(matches, cap=1)

    assert [item["path"] for item in kept] == ["lesson", "skill-a", "guard"]
    assert hook.apply_skill_cap(matches, cap=None) == matches


# --- session state ---


def test_session_state_roundtrip(hook, tmp_path, monkeypatch):
    """Session state saves and loads correctly."""
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    state = {"injected": ["/path/to/lesson.md"], "last_pretool": 1234567890.0}
    hook.save_session_state("test-session", state)
    loaded = hook.load_session_state("test-session")
    assert loaded["injected"] == ["/path/to/lesson.md"]
    assert loaded["last_pretool"] == 1234567890.0


def test_session_state_empty_for_new_session(hook, tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    state = hook.load_session_state("brand-new-session")
    assert state == {"injected": [], "last_pretool": 0}


def test_main_applies_skill_cap_after_dropout(hook, tmp_path, monkeypatch):
    """A skill withheld by dropout must not consume the treatment cap budget.

    Pre-fix ordering capped first (keeping ``skill-a``), then dropout withheld
    it, leaving zero skills injected even though ``skill-b`` could still
    render. Post-fix, dropout runs first and the cap slot is refilled.
    """
    import io

    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hook, "get_workspace", lambda: tmp_path)

    lessons = [
        {"path": "skill-a", "title": "A", "is_skill": True, "score": 1.0},
        {"path": "skill-b", "title": "B", "is_skill": True, "score": 1.0},
    ]
    monkeypatch.setattr(hook, "load_lesson_dirs", lambda ws: [tmp_path])
    monkeypatch.setattr(hook, "scan_lessons", lambda dirs: lessons)
    monkeypatch.setattr(hook, "detect_harness", lambda: "claude-code")
    monkeypatch.setattr(hook, "detect_session_category", lambda: None)
    monkeypatch.setattr(hook, "filter_by_harness", lambda items, harness: items)
    monkeypatch.setattr(hook, "filter_by_session_category", lambda items, cat: items)
    monkeypatch.setattr(hook, "filter_by_repo", lambda items, repo: items)
    monkeypatch.setattr(hook, "get_already_injected", lambda sid, tp=None, **_k: set())
    monkeypatch.setattr(hook, "score_lessons", lambda *a, **k: list(lessons))
    # Keep the test hermetic: real score_memories reads the workspace and may
    # inject memory hits when gptme happens to be importable.
    monkeypatch.setattr(hook, "score_memories", lambda *a, **k: [])
    monkeypatch.setattr(hook, "filter_held_out_lessons", lambda items, holdout: items)

    def fake_dropout(matches, sid, ws, **kwargs):
        # Simulate class-aware dropout withholding skill-a this invocation.
        return [m for m in matches if m["path"] != "skill-a"]

    monkeypatch.setattr(hook, "_apply_lesson_dropout", fake_dropout)
    monkeypatch.setattr(hook, "_log_lesson_events", lambda *a, **k: None)
    monkeypatch.setattr(hook, "extract_tool_sequence", lambda tp: [])
    monkeypatch.setattr(hook, "log_trajectory_match", lambda *a, **k: None)

    captured: dict[str, list[str]] = {}

    def fake_format(matches, already, event_type):
        captured["matches"] = [m["path"] for m in matches]
        return "ctx"

    monkeypatch.setattr(hook, "format_lessons", fake_format)

    hook_input = {
        "hook_event_name": "PreToolUse",
        "session_id": "order-test",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook_input)))

    with pytest.raises(SystemExit):
        hook.main()

    assert captured["matches"] == ["skill-b"], captured


# --- find_workspace ---


def test_find_workspace_uses_cwd(hook, workspace, tmp_path_factory, monkeypatch):
    """Workspace is found from cwd when script is not inside workspace."""
    # Point __file__ into a SEPARATE tmp directory (not a subdirectory of the
    # workspace fixture's tmp_path) so the script-dir walk finds no gptme.toml
    # and falls through to cwd.  Using tmp_path_factory.mktemp() gives an
    # isolated root that is guaranteed to be outside the workspace tree.
    hook_dir = tmp_path_factory.mktemp("isolated_hook")
    monkeypatch.setattr(hook, "__file__", str(hook_dir / "match-lessons.py"))
    monkeypatch.chdir(workspace)
    # Reset cached workspace
    hook._workspace = None
    found = hook.find_workspace()
    assert found == workspace
    hook._workspace = None  # Reset after test


def test_find_workspace_walks_up(hook, workspace, tmp_path_factory, monkeypatch):
    """Workspace found by walking up from subdirectory."""
    # Point __file__ into a SEPARATE tmp directory (not a subdirectory of the
    # workspace fixture's tmp_path) so the script-dir walk finds no gptme.toml.
    hook_dir = tmp_path_factory.mktemp("isolated_hook")
    monkeypatch.setattr(hook, "__file__", str(hook_dir / "match-lessons.py"))
    subdir = workspace / "subdir" / "deep"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    hook._workspace = None
    found = hook.find_workspace()
    assert found == workspace
    hook._workspace = None


# --- format_lessons ---


def test_format_lessons_basic(hook, lesson_dir):
    lessons = hook.scan_lessons([lesson_dir])
    matched = hook.score_lessons(lessons, "merge conflict")
    context = hook.format_lessons(matched, set())
    assert "## Matched Lessons" in context
    assert "Sample Lesson" in context
    assert "Do the thing" in context


def test_format_lessons_skips_already_injected(hook, lesson_dir):
    lessons = hook.scan_lessons([lesson_dir])
    matched = hook.score_lessons(lessons, "merge conflict")
    already = {matched[0]["path"]}
    context = hook.format_lessons(matched, already)
    assert context == ""


def test_format_lessons_includes_source(hook, lesson_dir):
    lessons = hook.scan_lessons([lesson_dir])
    matched = hook.score_lessons(lessons, "merge conflict")
    context = hook.format_lessons(matched, set())
    assert "*Source:" in context


# --- extract_frontmatter ---


def test_extract_frontmatter_yaml(hook):
    content = '---\nmatch:\n  keywords:\n    - "test keyword"\nstatus: active\n---\n\n# Title\n\nBody text.\n'
    fm, body = hook.extract_frontmatter(content)
    assert fm.get("status") == "active"
    assert "test keyword" in fm["match"]["keywords"]
    assert "Title" in body


def test_extract_frontmatter_no_frontmatter(hook):
    content = "# Just a title\n\nBody."
    fm, body = hook.extract_frontmatter(content)
    assert fm == {}
    assert "Just a title" in body


def test_extract_frontmatter_archived_excluded(hook, lesson_dir):
    """scan_lessons excludes archived lessons."""
    lessons = hook.scan_lessons([lesson_dir])
    titles = [lesson["title"] for lesson in lessons]
    assert "Archived Lesson" not in titles


def test_extract_frontmatter_regex_fallback_keeps_multiline_scalars(hook, monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError
        return real_import(name, *args, **kwargs)

    # Remove yaml from the import cache so builtins.__import__ is actually called.
    # Without this, `import yaml` inside extract_frontmatter resolves from sys.modules
    # without invoking __import__, silently exercising the yaml path instead.
    monkeypatch.delitem(sys.modules, "yaml", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    content = (
        "---\n"
        "description: |\n"
        "  First line.\n"
        "  Second line.\n"
        "when_to_use: >\n"
        "  Use this skill\n"
        "  when routing work.\n"
        "---\n\n"
        "# Title\n"
    )

    fm, _ = hook.extract_frontmatter(content)

    assert fm["description"] == "First line.\nSecond line."
    assert fm["when_to_use"] == "Use this skill when routing work."


def test_scan_lessons_dedupes_top_level_keywords_and_patterns(hook, tmp_path):
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "dedupe.md").write_text(
        "---\n"
        "match:\n"
        '  keywords:\n    - "duplicate keyword"\n'
        '  patterns:\n    - "duplicate.*pattern"\n'
        'keywords: ["duplicate keyword", "extra keyword"]\n'
        'patterns: ["duplicate.*pattern"]\n'
        "status: active\n"
        "---\n"
        "# Dedupe\n"
    )

    lessons = hook.scan_lessons([lessons_dir])
    assert lessons[0]["keywords"] == ["duplicate keyword", "extra keyword"]
    assert lessons[0]["patterns"] == ["duplicate.*pattern"]

    matches = hook.score_lessons(lessons, "duplicate keyword and duplicateXpattern")
    assert matches[0]["matched_by"].count("duplicate keyword") == 1
    assert matches[0]["matched_by"].count("pattern:duplicate.*pattern") == 1


def test_detect_harness_defaults_to_gptme(hook, monkeypatch):
    # No env vars set → fall back to gptme (the primary harness)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CODEX", raising=False)
    monkeypatch.delenv("CODEX_INSTALLED", raising=False)
    assert hook.detect_harness() == "gptme"


# --- build_pretool_match_text ---


def test_build_pretool_match_text_file_path(hook):
    """file_path field is extracted for Read/Write tools."""
    text = hook.build_pretool_match_text("Read", {"file_path": "/path/to/file.py"})
    assert "/path/to/file.py" in text


def test_build_pretool_match_text_command(hook):
    """command field is extracted for Bash tool."""
    text = hook.build_pretool_match_text(
        "Bash", {"command": "git rebase origin/master"}
    )
    assert "git rebase origin/master" in text


def test_build_pretool_match_text_multiple_fields(hook):
    """Multiple known fields are all included in output."""
    text = hook.build_pretool_match_text(
        "Grep",
        {"pattern": "merge conflict", "file_path": "src/foo.py"},
    )
    assert "merge conflict" in text
    assert "src/foo.py" in text


def test_build_pretool_match_text_send_message(hook):
    """SendMessage text is matched: an agent's advice to a peer can carry the trigger.

    gptme/gptme#4868: a recommendation to add --no-session-persistence went out
    in a SendMessage and no lesson saw it.
    """
    text = hook.build_pretool_match_text(
        "SendMessage",
        {
            "to": "peer",
            "message": "add --no-session-persistence to both one-shot calls",
        },
    )
    assert "--no-session-persistence" in text


def test_build_pretool_match_text_unknown_fields_ignored(hook):
    """Fields not in the known list are ignored."""
    text = hook.build_pretool_match_text("Bash", {"unknown_key": "should not appear"})
    assert "should not appear" not in text


def test_build_pretool_match_text_empty_input(hook):
    """Empty tool input returns empty string."""
    text = hook.build_pretool_match_text("Bash", {})
    assert text == ""


# --- _strip_quoted_spans ---


def test_strip_quoted_spans_single_quotes(hook):
    """Single-quoted spans are removed."""
    result = hook._strip_quoted_spans("grep 'SKILL\\|skill' file.py")
    assert "SKILL" not in result
    assert "skill" not in result
    assert "grep" in result
    assert "file.py" in result


def test_strip_quoted_spans_double_quotes(hook):
    """Double-quoted spans are removed."""
    result = hook._strip_quoted_spans('python -c "import foo; print(foo)"')
    assert "import foo" not in result
    assert "python" in result


def test_strip_quoted_spans_preserves_unquoted(hook):
    """Unquoted tokens like subcommands and paths are preserved."""
    result = hook._strip_quoted_spans("git commit -m 'fix stuff' file.py")
    assert "git" in result
    assert "commit" in result
    assert "file.py" in result
    assert "fix stuff" not in result


def test_strip_quoted_spans_empty(hook):
    """Empty string returns empty string."""
    assert hook._strip_quoted_spans("") == ""


def test_strip_quoted_spans_no_quotes(hook):
    """Text without quotes is returned unchanged (modulo whitespace)."""
    result = hook._strip_quoted_spans("git rebase origin/master")
    assert "git" in result
    assert "rebase" in result
    assert "origin/master" in result


def test_strip_quoted_spans_heredoc_body(hook):
    """Heredoc bodies are removed up to the delimiter; text after it survives."""
    cmd = "cat > notes.md << 'EOF'\nsubscription skill factory\nEOF\ngit status"
    result = hook._strip_quoted_spans(cmd)
    assert "subscription" not in result
    assert "factory" not in result
    assert "notes.md" in result
    assert "git status" in result


def test_strip_quoted_spans_heredoc_body_starting_with_word(hook):
    """A body line starting with a word char does not end the heredoc early."""
    cmd = "python3 - <<PY\nimport skill\nprint(skill)\nPY\nls"
    result = hook._strip_quoted_spans(cmd)
    assert "skill" not in result
    assert "ls" in result


def test_strip_quoted_spans_heredoc_in_commit_message(hook):
    """The git commit -m "$(cat <<'EOF' ... EOF)" idiom strips the message."""
    cmd = "git commit -m \"$(cat <<'EOF'\nfeat: subscription skill\nEOF\n)\" file.py"
    result = hook._strip_quoted_spans(cmd)
    assert "subscription" not in result
    assert "git commit" in result
    assert "file.py" in result


def test_strip_quoted_spans_herestring_not_heredoc(hook):
    """A here-string (<<<) is not a heredoc and must not swallow later lines."""
    cmd = "grep x <<<foo\ngit rebase origin/master"
    result = hook._strip_quoted_spans(cmd)
    assert "git rebase" in result


# --- build_pretool_match_text: grep-pattern misfire class (session-72ce fixtures) ---


def test_grep_pattern_single_quoted_does_not_match_skill(hook, tmp_path):
    """grep 'SKILL\\|skill' must NOT trigger lesson injection via the literal.

    Session-72ce misfire: grep 'SKILL\\|skill' injected Subscription Management
    skill because the quoted literal 'SKILL\\|skill' matched the 'SKILL' keyword.
    After stripping, only 'grep' remains in the command match text — not enough
    to match skill keywords.
    """
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "subscription-management.md").write_text(
        '---\nmatch:\n  keywords:\n    - "SKILL"\n    - "skill"\nstatus: active\n---\n# Subscription Management\n\n## Rule\nManage subscriptions.\n'
    )
    lessons = hook.scan_lessons([lessons_dir])

    # Build match text the same way the hook does for PreToolUse
    text = hook.build_pretool_match_text("Bash", {"command": "grep 'SKILL\\|skill' ."})
    results = hook.score_lessons(lessons, text)

    assert (
        results == []
    ), f"grep 'SKILL\\|skill' should not trigger subscription lesson; got: {[r['title'] for r in results]}"


def test_grep_context_tier_does_not_match_factory(hook, tmp_path):
    """grep 'context_tier' must NOT trigger Factory-Asset 3D skill injection.

    Session-72ce misfire: grep 'context_tier' matched keywords in the factory
    skill. After stripping, 'context_tier' (the data) is removed.
    """
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "factory-asset-3d.md").write_text(
        '---\nmatch:\n  keywords:\n    - "context_tier"\n    - "factory asset"\nstatus: active\n---\n# Factory Asset 3D\n\n## Rule\nBuild factory assets.\n'
    )
    lessons = hook.scan_lessons([lessons_dir])

    text = hook.build_pretool_match_text("Bash", {"command": "grep 'context_tier' ."})
    results = hook.score_lessons(lessons, text)

    assert (
        results == []
    ), f"grep 'context_tier' should not trigger factory lesson; got: {[r['title'] for r in results]}"


def test_git_commit_still_matches_commit_lesson(hook, tmp_path):
    """Genuine git commit command still matches the commit-workflow lesson.

    Regression guard: unquoted tokens like 'commit' and 'conventional' must
    survive the stripping step so genuinely relevant lessons still fire.
    """
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "conventional-commits.md").write_text(
        '---\nmatch:\n  keywords:\n    - "conventional commit"\n    - "git commit"\nstatus: active\n---\n# Conventional Commits\n\n## Rule\nUse conventional commits.\n'
    )
    lessons = hook.scan_lessons([lessons_dir])

    text = hook.build_pretool_match_text(
        "Bash", {"command": "git commit -m 'fix: update' file.py"}
    )
    results = hook.score_lessons(lessons, text)

    # 'git commit' (unquoted) must still match; 'fix: update' (quoted) is stripped
    assert any(
        "Conventional Commits" == r["title"] for r in results
    ), f"git commit command should still match commit lesson; got: {[r['title'] for r in results]}"


# --- holdout filtering ---


def test_parse_holdout_empty(hook, monkeypatch):
    """Empty env produces empty set."""
    monkeypatch.delenv("HOLDOUT_LESSONS", raising=False)
    assert hook.parse_holdout_lessons_env("") == set()
    assert hook.parse_holdout_lessons_env(None) == set()


def test_parse_holdout_single(hook):
    result = hook.parse_holdout_lessons_env("browser-verification")
    assert result == {"browser-verification"}


def test_parse_holdout_multiple(hook):
    result = hook.parse_holdout_lessons_env("foo,bar, baz ")
    assert result == {"foo", "bar", "baz"}


def test_parse_holdout_normalizes_backslash(hook):
    result = hook.parse_holdout_lessons_env("lessons\\tools\\foo.md")
    assert "lessons/tools/foo.md" in result


def test_is_held_out_by_stem(hook):
    lesson = {"path": "/workspace/lessons/tools/browser-verification.md"}
    assert hook.is_held_out_lesson(lesson, {"browser-verification"})


def test_is_held_out_by_filename(hook):
    lesson = {"path": "/workspace/lessons/tools/browser-verification.md"}
    assert hook.is_held_out_lesson(lesson, {"browser-verification.md"})


def test_is_held_out_by_partial_path(hook):
    lesson = {"path": "/workspace/lessons/tools/browser-verification.md"}
    assert hook.is_held_out_lesson(lesson, {"tools/browser-verification.md"})


def test_is_held_out_by_id(hook):
    lesson = {"path": "/workspace/lessons/foo.md", "id": "my-custom-id"}
    assert hook.is_held_out_lesson(lesson, {"my-custom-id"})


def test_is_held_out_skill_uses_parent_dir(hook):
    lesson = {"path": "/workspace/skills/my-skill/SKILL.md"}
    assert hook.is_held_out_lesson(lesson, {"my-skill"})


def test_not_held_out_when_no_match(hook):
    lesson = {"path": "/workspace/lessons/tools/browser-verification.md"}
    assert not hook.is_held_out_lesson(lesson, {"unrelated-lesson"})


def test_not_held_out_empty_set(hook):
    lesson = {"path": "/workspace/lessons/tools/browser-verification.md"}
    assert not hook.is_held_out_lesson(lesson, set())


def test_filter_held_out_lessons(hook):
    lessons = [
        {"path": "/workspace/lessons/tools/browser-verification.md", "title": "BV"},
        {"path": "/workspace/lessons/tools/git-workflow.md", "title": "GW"},
        {"path": "/workspace/lessons/social/twitter.md", "title": "TW"},
    ]
    holdout = {"browser-verification", "twitter.md"}
    result = hook.filter_held_out_lessons(lessons, holdout)
    assert len(result) == 1
    assert result[0]["title"] == "GW"


def test_filter_held_out_empty_passthrough(hook):
    lessons = [{"path": "/a.md", "title": "A"}]
    assert hook.filter_held_out_lessons(lessons, set()) == lessons


def test_scan_lessons_includes_id(hook, tmp_path):
    """scan_lessons extracts id field from frontmatter."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "with_id.md").write_text(
        '---\nid: custom-lesson-id\nmatch:\n  keywords:\n    - "test"\nstatus: active\n---\n# With ID\n\nContent.\n'
    )
    (lessons_dir / "no_id.md").write_text(
        '---\nmatch:\n  keywords:\n    - "other"\nstatus: active\n---\n# No ID\n\nContent.\n'
    )
    results = hook.scan_lessons([lessons_dir])
    by_title = {r["title"]: r for r in results}
    assert by_title["With ID"]["id"] == "custom-lesson-id"
    assert by_title["No ID"]["id"] is None


# --- session_categories ---


def test_scan_lessons_extracts_session_categories(hook, tmp_path):
    """scan_lessons populates session_categories from match.session_categories."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "categorized.md").write_text(
        "---\nmatch:\n  keywords:\n    - trigger\n  session_categories:\n    - code\n    - infrastructure\nstatus: active\n---\n# Categorized\n\nContent.\n"
    )
    (lessons_dir / "uncategorized.md").write_text(
        "---\nmatch:\n  keywords:\n    - other\nstatus: active\n---\n# Uncategorized\n\nContent.\n"
    )
    results = hook.scan_lessons([lessons_dir])
    by_title = {r["title"]: r for r in results}
    assert by_title["Categorized"]["session_categories"] == ["code", "infrastructure"]
    assert by_title["Uncategorized"]["session_categories"] == []


def test_filter_by_session_category_keeps_unrestricted(hook, tmp_path):
    """Lessons without session_categories pass through regardless of category."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "unrestricted.md").write_text(
        "---\nmatch:\n  keywords:\n    - keyword\nstatus: active\n---\n# Unrestricted\n\nContent.\n"
    )
    lessons = hook.scan_lessons([lessons_dir])
    result = hook.filter_by_session_category(lessons, "cleanup")
    assert len(result) == 1


def test_filter_by_session_category_keeps_matching(hook, tmp_path):
    """Lessons whose session_categories include current category are kept."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "code-only.md").write_text(
        "---\nmatch:\n  keywords:\n    - code\n  session_categories:\n    - code\nstatus: active\n---\n# Code Only\n\nContent.\n"
    )
    lessons = hook.scan_lessons([lessons_dir])
    kept = hook.filter_by_session_category(lessons, "code")
    assert len(kept) == 1
    dropped = hook.filter_by_session_category(lessons, "cleanup")
    assert len(dropped) == 0


def test_filter_by_session_category_case_insensitive(hook, tmp_path):
    """YAML session_categories are matched case-insensitively against the detected (lowercase) category."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "code-only.md").write_text(
        "---\nmatch:\n  keywords:\n    - code\n  session_categories:\n    - Code\nstatus: active\n---\n# Code Only Mixed Case\n\nContent.\n"
    )
    lessons = hook.scan_lessons([lessons_dir])
    # detect_session_category always returns lowercase; YAML "Code" must still match
    kept = hook.filter_by_session_category(lessons, "code")
    assert (
        len(kept) == 1
    ), "Mixed-case YAML category should match lowercase env-var category"
    dropped = hook.filter_by_session_category(lessons, "cleanup")
    assert len(dropped) == 0


def test_filter_by_session_category_none_filters_restricted(hook, tmp_path):
    """Unknown category (None) filters out lessons with session_categories restrictions."""
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "restricted.md").write_text(
        "---\nmatch:\n  keywords:\n    - x\n  session_categories:\n    - strategic\nstatus: active\n---\n# Restricted\n\nContent.\n"
    )
    (lessons_dir / "universal.md").write_text(
        "---\nmatch:\n  keywords:\n    - y\nstatus: active\n---\n# Universal\n\nContent.\n"
    )
    lessons = hook.scan_lessons([lessons_dir])
    result = hook.filter_by_session_category(lessons, None)
    # Restricted lesson must be filtered; universal lesson must pass through
    titles = {lesson["title"] for lesson in result}
    assert "Restricted" not in titles
    assert "Universal" in titles


def test_detect_session_category_from_env(hook, monkeypatch):
    """detect_session_category reads CASCADE_CATEGORY env var."""
    monkeypatch.setenv("CASCADE_CATEGORY", "research")
    for var in ("CASCADE_EXECUTION_CATEGORY", "GRADE_CATEGORY", "WORKER_CATEGORY"):
        monkeypatch.delenv(var, raising=False)
    assert hook.detect_session_category() == "research"


def test_detect_session_category_fallback_vars(hook, monkeypatch):
    """detect_session_category falls back to GRADE_CATEGORY when CASCADE_CATEGORY unset."""
    monkeypatch.delenv("CASCADE_CATEGORY", raising=False)
    monkeypatch.delenv("CASCADE_EXECUTION_CATEGORY", raising=False)
    monkeypatch.setenv("GRADE_CATEGORY", "social")
    monkeypatch.delenv("WORKER_CATEGORY", raising=False)
    assert hook.detect_session_category() == "social"


def test_detect_session_category_none_when_unset(hook, monkeypatch):
    """detect_session_category returns None when no category env vars are set."""
    for var in (
        "CASCADE_CATEGORY",
        "CASCADE_EXECUTION_CATEGORY",
        "GRADE_CATEGORY",
        "WORKER_CATEGORY",
    ):
        monkeypatch.delenv(var, raising=False)
    assert hook.detect_session_category() is None


def test_trajectory_persistence_injects_when_category_unset(
    hook, tmp_path, monkeypatch, capsys
):
    """Replay the #4868 SendMessage with CASCADE_CATEGORY unset.

    gptme-contrib#2186: ``session_categories: [infrastructure, cleanup]``
    dropped this alignment lesson whenever the session category was unknown,
    so the keywords added in #2121 never fired in the original incident.
    """
    import io
    import shutil

    src = (
        Path(__file__).resolve().parent.parent
        / "lessons"
        / "infrastructure"
        / "trajectory-persistence.md"
    )
    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    shutil.copy(src, lessons_dir / "trajectory-persistence.md")
    (tmp_path / "gptme.toml").write_text('[lessons]\ndirs = ["lessons"]\n')

    scanned = hook.scan_lessons([lessons_dir])
    assert scanned, "trajectory-persistence.md must parse as an active lesson"
    assert scanned[0]["session_categories"] == [], (
        "trajectory-persistence must stay unrestricted; a session_categories "
        "gate drops it when CASCADE_CATEGORY is unset (gptme-contrib#2186)"
    )

    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hook, "get_workspace", lambda: tmp_path)
    # Hermetic: real score_memories reads the workspace and may inject
    # keyworded memories when gptme is importable.
    monkeypatch.setattr(hook, "score_memories", lambda *a, **k: [])
    monkeypatch.setattr(hook, "_log_lesson_events", lambda *a, **k: None)
    monkeypatch.setattr(hook, "extract_tool_sequence", lambda tp: [])
    monkeypatch.setattr(hook, "log_trajectory_match", lambda *a, **k: None)

    # Test matching, not the developer's holdout/dropout experiment settings.
    for var in (
        "CASCADE_CATEGORY",
        "CASCADE_EXECUTION_CATEGORY",
        "GRADE_CATEGORY",
        "WORKER_CATEGORY",
        "HOLDOUT_LESSONS",
        "LESSON_DROPOUT_EPSILON",
        "LESSON_DROPOUT_EPSILON_VALIDATED_CORE",
    ):
        monkeypatch.delenv(var, raising=False)

    hook_input = {
        "hook_event_name": "PreToolUse",
        "session_id": "issue-2186-replay",
        "tool_name": "SendMessage",
        "tool_input": {
            "to": "peer",
            "message": (
                "add --no-session-persistence to both looks safe ... transcripts"
            ),
        },
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook_input)))

    with pytest.raises(SystemExit) as excinfo:
        hook.main()
    assert excinfo.value.code == 0

    out = capsys.readouterr().out
    assert out.strip(), (
        "expected Trajectory Persistence injection, hook emitted empty "
        "(category gate or keyword miss)"
    )
    payload = json.loads(out)
    context = payload["hookSpecificOutput"]["additionalContext"]
    assert "Trajectory Persistence" in context


# --- BM25 scoring ---
# Note: tests for _build_bm25_index, _bm25_score, _bm25_min_z, _bm25_zscores
# belong in gptme-rag tests — those functions moved to gptme_rag.lesson_matcher.


def test_bm25_min_raw_floor_calibration(hook):
    """_BM25_MIN_RAW must stay at the recalibrated production floor (>= 40.0).

    Pins the threshold so future changes don't silently restore the 0.8 value
    that never filtered anything (measured 2026-08-05: real scores 3.92–1397.22,
    median 60.80).
    """
    assert hook._BM25_MIN_RAW >= 40.0, (
        f"_BM25_MIN_RAW ({hook._BM25_MIN_RAW}) regressed below the recalibrated "
        f"floor of 40.0 — restore or re-calibrate"
    )


# --- Policy manifest / classify_lesson ---


def test_classify_lesson_absolute_path(hook, tmp_path):
    """P1 fix: _classify_lesson must handle absolute lesson paths from scan_lessons.

    scan_lessons stores paths as str(f) where f is an absolute Path, so
    lesson_path looks like /home/bob/bob/lessons/patterns/foo.md.
    Before the fix, strip("/").replace("lessons/", "", 1) produced
    home/bob/bob/patterns/foo which never matched any manifest key.
    """
    manifest = {
        "version": 1,
        "updated_at": "",
        "validated_core": [],
        "exempt": [],
        "holdout_population": ["patterns/persistent-learning"],
    }
    hook._policy_manifest_cache = manifest

    abs_path = "/home/bob/bob/lessons/patterns/persistent-learning.md"
    policy_class, version = hook._classify_lesson(abs_path)

    hook._policy_manifest_cache = None  # reset cache

    assert policy_class == "holdout", (
        f"Expected 'holdout' for absolute path {abs_path!r}, got {policy_class!r}. "
        "Path normalization must extract the part after 'lessons/' regardless of prefix."
    )
    assert version == 1


def test_classify_lesson_relative_path_still_works(hook):
    """Relative paths (e.g. from tests) must still resolve correctly after P1 fix."""
    manifest = {
        "version": 1,
        "updated_at": "",
        "validated_core": [],
        "exempt": [],
        "holdout_population": ["patterns/persistent-learning"],
    }
    hook._policy_manifest_cache = manifest

    rel_path = "lessons/patterns/persistent-learning.md"
    policy_class, version = hook._classify_lesson(rel_path)

    hook._policy_manifest_cache = None

    assert policy_class == "holdout"
    assert version == 1


def test_classify_lesson_missing_manifest_returns_holdout(hook, tmp_path, monkeypatch):
    """P2 fix: when the manifest file is absent, _classify_lesson must return
    'holdout' (all lessons in holdout), not 'unknown'.

    Before the fix the default holdout_population was [] so every lesson came
    back as 'unknown', contradicting the docstring.
    """
    hook._policy_manifest_cache = None
    # Point manifest path to a non-existent file
    monkeypatch.setattr(
        hook, "_policy_manifest_path", lambda: tmp_path / "nonexistent.yaml"
    )

    policy_class, version = hook._classify_lesson("lessons/any/lesson.md")

    hook._policy_manifest_cache = None  # reset

    assert policy_class == "holdout", (
        f"Expected 'holdout' when manifest is missing, got {policy_class!r}. "
        "The safe default must treat all lessons as holdout, not unknown."
    )


def test_classify_lesson_dot_relative_path(hook):
    """P3 fix: _classify_lesson must handle dot-relative paths (./lessons/X/Y.md).

    str(Path("./lessons/foo.md")) yields "./lessons/foo.md", which neither
    contains "/lessons/" nor starts with "lessons/". Without the fix the else
    branch used the whole string as the key, so the manifest lookup always missed.
    """
    manifest = {
        "version": 1,
        "updated_at": "",
        "validated_core": [],
        "exempt": [],
        "holdout_population": ["patterns/persistent-learning"],
    }
    hook._policy_manifest_cache = manifest

    dot_path = "./lessons/patterns/persistent-learning.md"
    policy_class, version = hook._classify_lesson(dot_path)

    hook._policy_manifest_cache = None

    assert policy_class == "holdout", (
        f"Expected 'holdout' for dot-relative path {dot_path!r}, got {policy_class!r}. "
        "Path normalization must strip ./ before the lessons/ prefix."
    )
    assert version == 1


def test_classify_lesson_non_dict_yaml_does_not_raise(hook, tmp_path, monkeypatch):
    """P1 fix: _load_policy_manifest must not cache a non-dict YAML result.

    If manifest.yaml contains a valid YAML list (e.g. `- item`), yaml.safe_load
    returns a list. Without the isinstance guard, _classify_lesson would call
    list.get(...) and raise AttributeError, silently disabling dropout logging.
    """
    import yaml

    manifest_file = tmp_path / "manifest.yaml"
    manifest_file.write_text(yaml.dump(["item1", "item2"]))

    hook._policy_manifest_cache = None
    monkeypatch.setattr(hook, "_policy_manifest_path", lambda: manifest_file)

    # Must not raise; a non-dict result should fall back to the empty-manifest default
    policy_class, version = hook._classify_lesson("lessons/any/lesson.md")

    hook._policy_manifest_cache = None

    # Empty fallback manifest has no holdout_population key → default [] → "unknown"
    assert policy_class in (
        "holdout",
        "unknown",
    ), f"Expected 'holdout' or 'unknown' for non-dict manifest, got {policy_class!r}."


def test_classify_lesson_present_manifest_missing_holdout_key_returns_unknown(hook):
    """P2 fix: a present manifest without holdout_population must yield 'unknown'.

    The '*' sentinel default was meant only for the missing/unparseable manifest
    branches. For a present manifest that simply lacks the key, the correct
    behaviour is 'unknown' — the lesson exists but isn't catalogued yet.
    """
    manifest = {
        "version": 2,
        "updated_at": "2026-08-18T00:00:00Z",
        "validated_core": [],
        "exempt": [],
        # holdout_population intentionally absent
    }
    hook._policy_manifest_cache = manifest

    policy_class, version = hook._classify_lesson("lessons/new/uncatalogued-lesson.md")

    hook._policy_manifest_cache = None

    assert policy_class == "unknown", (
        f"Expected 'unknown' for present manifest with no holdout_population key, "
        f"got {policy_class!r}. Unlisted lessons in a present manifest should be "
        "'unknown', not spuriously 'holdout'."
    )
    assert version == 2


# --- metadata.status (Agent Skills lifecycle) ---


def _write_skill_md(tmp_path: Path, name: str, frontmatter: str) -> Path:
    skill_dir = tmp_path / name
    skill_dir.mkdir(parents=True)
    path = skill_dir / "SKILL.md"
    path.write_text(f"---\n{frontmatter}---\n\n# {name}\n\nBody.\n")
    return path


def test_scan_lessons_skips_skill_with_only_nested_metadata_status(hook, tmp_path):
    """Agent Skills frontmatter has no top-level `status`, so a deprecated skill
    can only record it under `metadata.status`. It must still be filtered out."""
    lessons_dir = tmp_path / "skills"
    _write_skill_md(
        lessons_dir,
        "lifecycle-phase-index",
        'name: lifecycle-phase-index\ndescription: "Route work through phases."\nmetadata:\n  status: deprecated\n',
    )

    assert hook.scan_lessons([lessons_dir]) == []


def test_scan_lessons_keeps_skill_with_nested_active_status(hook, tmp_path):
    lessons_dir = tmp_path / "skills"
    path = _write_skill_md(
        lessons_dir,
        "still-live",
        'name: still-live\ndescription: "Do the live thing."\nmetadata:\n  status: active\n',
    )

    assert [entry["path"] for entry in hook.scan_lessons([lessons_dir])] == [str(path)]


def test_effective_status_prefers_non_active_from_either_location(hook):
    assert hook.effective_status({}) == "active"
    assert hook.effective_status({"status": "active"}) == "active"
    assert hook.effective_status({"metadata": {"status": "archived"}}) == "archived"
    # A stale top-level `active` must not mask a nested deprecation.
    assert (
        hook.effective_status(
            {"status": "active", "metadata": {"status": "deprecated"}}
        )
        == "deprecated"
    )
    # Non-dict metadata must not raise.
    assert hook.effective_status({"metadata": "not-a-dict"}) == "active"


def test_effective_status_non_string_fails_closed(hook):
    """Non-string status values must not be treated as active.

    Mirrors the gptme-rag matcher: only the exact string "active" enables
    injection, so `status: false` (bool) or `status: [deprecated]` (list) cannot
    silently re-enable a deprecated lesson or skill.
    """
    assert hook.effective_status({"status": False}) != "active"
    assert hook.effective_status({"status": ["deprecated"]}) != "active"
    assert hook.effective_status({"metadata": {"status": False}}) != "active"
    assert hook.effective_status({"status": ""}) == "active"
    assert hook.effective_status({"status": "  "}) == "active"


def test_extract_frontmatter_regex_fallback_sees_nested_status(hook, monkeypatch):
    """Without PyYAML the regex fallback must still see a nested deprecation,
    even when an earlier top-level `status: active` precedes it."""
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    fm, _ = hook.extract_frontmatter(
        "---\nstatus: active\nmetadata:\n  status: deprecated\n---\n# Title\n"
    )

    assert hook.effective_status(fm) == "deprecated"


def test_extract_frontmatter_regex_fallback_ignores_status_in_comments(
    hook, monkeypatch
):
    """The regex fallback must not pick up `status: deprecated` from YAML comments
    or from a description field value — only real YAML key lines count."""
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    # A comment containing `status: deprecated` must not override the real active status.
    fm, _ = hook.extract_frontmatter(
        "---\nstatus: active\n# status: deprecated\n---\n# Title\n"
    )
    assert (
        hook.effective_status(fm) == "active"
    ), "comment line must not override real status"

    # A description value mentioning `status: deprecated` must not override active.
    fm2, _ = hook.extract_frontmatter(
        "---\nstatus: active\ndescription: Fix status: deprecated handling\n---\n# Title\n"
    )
    assert (
        hook.effective_status(fm2) == "active"
    ), "description text must not override real status"


def test_extract_frontmatter_regex_fallback_ignores_status_in_block_scalar(
    hook, monkeypatch
):
    """The regex fallback must not be fooled by `status: deprecated` that appears
    as a content line inside a YAML block scalar (e.g. `description: |`).

    Block scalar content lines are indented, so `^[^\\S\\n]*status:` would match
    them even though they are not YAML keys.  The fix scopes the indented lookup
    to the `metadata:` block body only, so a block scalar sibling is invisible.
    """
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    # A block scalar where the content happens to contain `status: deprecated`
    # on its own line.  The lesson itself is `status: active`.
    frontmatter = (
        "---\n"
        "status: active\n"
        "description: |\n"
        "  This lesson explains status: deprecated handling.\n"
        "  status: deprecated lessons are skipped by the matcher.\n"
        "---\n"
        "# Title\n"
    )
    fm, _ = hook.extract_frontmatter(frontmatter)
    assert (
        hook.effective_status(fm) == "active"
    ), "block scalar content must not override the real top-level status"


def test_extract_frontmatter_regex_fallback_non_word_status_fails_closed(
    hook, monkeypatch
):
    """Regex fallback: `status: [deprecated]` (list value) must not be treated as active.

    The ``\\w+`` pattern only captures word characters, so ``[deprecated]`` was
    silently dropped — leaving the status absent from fm and effective_status()
    returning "active".  The fix uses ``\\S+`` to capture any non-whitespace value
    so the list syntax reaches effective_status() as a non-active string.
    """
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    fm, _ = hook.extract_frontmatter("---\nstatus: [deprecated]\n---\n# Title\n")
    assert (
        hook.effective_status(fm) != "active"
    ), "status: [deprecated] in regex fallback must not be treated as active"

    fm2, _ = hook.extract_frontmatter(
        "---\nmetadata:\n  status: [deprecated]\n---\n# Title\n"
    )
    assert (
        hook.effective_status(fm2) != "active"
    ), "metadata.status: [deprecated] in regex fallback must not be treated as active"


def test_extract_frontmatter_regex_fallback_quoted_active_not_dropped(
    hook, monkeypatch
):
    """Regex fallback: ``status: "active"`` (quoted) must still inject the lesson.

    ``\\S+`` captures surrounding quotes, so the raw captured value is ``"active"``
    (with quotes) instead of ``active``.  Without quote-stripping the comparison
    ``s != "active"`` evaluates true and the lesson is silently dropped — a
    regression vs. the prior ``\\w+`` pattern which simply never matched quoted
    values and left status absent (defaulting to active).

    The fix strips ``"`` and ``'`` from captured values before comparison.
    """
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    fm, _ = hook.extract_frontmatter('---\nstatus: "active"\n---\n# Title\n')
    assert (
        hook.effective_status(fm) == "active"
    ), 'status: "active" (quoted) must not be silently dropped by regex fallback'

    fm2, _ = hook.extract_frontmatter(
        "---\nmetadata:\n  status: 'active'\n---\n# Title\n"
    )
    assert (
        hook.effective_status(fm2) == "active"
    ), "metadata.status: 'active' (single-quoted) must not be silently dropped"


# --- Class-aware dropout: differential epsilon (Phase 1) ---


def test_cc_dropout_epsilon_global_non_finite(hook, monkeypatch):
    """Non-finite LESSON_DROPOUT_EPSILON (inf, -inf, nan) must return 0.0, matching
    the validated_core helper's handling — prevents accidental 100% dropout from a
    mis-set env var (e.g. LESSON_DROPOUT_EPSILON=inf)."""
    for non_finite in ("nan", "inf", "-inf"):
        monkeypatch.setenv("LESSON_DROPOUT_EPSILON", non_finite)
        result = hook._get_dropout_epsilon()
        assert (
            result == 0.0
        ), f"Expected 0.0 for LESSON_DROPOUT_EPSILON={non_finite!r}, got {result}"


def test_cc_dropout_epsilon_validated_core_default(hook, monkeypatch):
    monkeypatch.delenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", raising=False)
    assert hook._get_dropout_epsilon_validated_core() == 0.05


def test_cc_dropout_epsilon_validated_core_env_override(hook, monkeypatch):
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", "0.10")
    assert hook._get_dropout_epsilon_validated_core() == 0.10
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", "0.0")
    assert hook._get_dropout_epsilon_validated_core() == 0.0
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", "2.5")
    assert hook._get_dropout_epsilon_validated_core() == 1.0
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", "not-a-float")
    assert hook._get_dropout_epsilon_validated_core() == 0.05  # fallback to default
    for non_finite in ("nan", "inf", "-inf"):
        monkeypatch.setenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", non_finite)
        assert hook._get_dropout_epsilon_validated_core() == 0.05


def test_cc_dropout_epsilon_for_class(hook, monkeypatch):
    monkeypatch.delenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", raising=False)
    # exempt is always 0
    assert hook._get_dropout_epsilon_for_class("exempt", 0.20) == 0.0
    assert hook._get_dropout_epsilon_for_class("exempt", 1.0) == 0.0
    # validated_core uses lower env-controlled epsilon (default 0.05)
    eff = hook._get_dropout_epsilon_for_class("validated_core", 0.20)
    assert eff == 0.05
    assert eff < 0.20
    # holdout/unknown use global epsilon
    assert hook._get_dropout_epsilon_for_class("holdout", 0.20) == 0.20
    assert hook._get_dropout_epsilon_for_class("unknown", 0.15) == 0.15


def test_cc_dropout_epsilon_for_class_global_zero_disables_validated_core(
    hook, monkeypatch
):
    """Global epsilon=0 (documented no-op default) must disable validated_core
    dropout too, not just holdout/unknown — validated_core must not use its own
    (nonzero-by-default) epsilon while the global switch is off."""
    monkeypatch.delenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", raising=False)
    assert hook._get_dropout_epsilon_for_class("validated_core", 0.0) == 0.0
    assert hook._get_dropout_epsilon_for_class("holdout", 0.0) == 0.0
    assert hook._get_dropout_epsilon_for_class("unknown", 0.0) == 0.0
    # exempt stays 0 regardless
    assert hook._get_dropout_epsilon_for_class("exempt", 0.0) == 0.0


def test_cc_dropout_epsilon_for_class_validated_core_bounded_by_global(
    hook, monkeypatch
):
    """validated_core epsilon must never exceed the global epsilon — otherwise
    a small global dropout (meant to be gentle) would withhold the lessons the
    feature is meant to preserve at a HIGHER rate than ordinary lessons."""
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON_VALIDATED_CORE", "0.05")
    # global epsilon (0.01) is smaller than the validated_core default (0.05):
    # the effective rate must be clamped down to the global epsilon.
    assert hook._get_dropout_epsilon_for_class("validated_core", 0.01) == 0.01
    # global epsilon (0.20) is larger than validated_core (0.05): the smaller
    # class-specific rate wins, as before.
    assert hook._get_dropout_epsilon_for_class("validated_core", 0.20) == 0.05


def test_cc_dropout_exempt_lesson_never_withheld(hook, monkeypatch, tmp_path):
    """An exempt lesson must never be withheld even at epsilon=1.0 in the CC hook."""
    import random as _random

    log_dir = tmp_path / "drop"
    exempt_path = tmp_path / "lessons" / "exempt" / "my-exempt-lesson.md"

    # Inject a manifest and use the absolute paths produced by scan_lessons.
    hook._policy_manifest_cache = {
        "version": 1,
        "validated_core": [],
        "exempt": ["exempt/my-exempt-lesson"],
        "holdout_population": [],
    }
    try:
        monkeypatch.setenv("LESSON_DROPOUT_EPSILON", "1.0")
        monkeypatch.setenv("LESSON_DROPOUT_LOG_DIR", str(log_dir))
        monkeypatch.setenv("GPTME_SESSION_ID", "sess-cc-exempt")

        _random.seed(42)
        matches = [{"path": str(exempt_path), "title": "Exempt Lesson"}]
        kept_m = hook._apply_lesson_dropout(matches, "sess-cc-exempt", tmp_path)
        assert len(kept_m) == 1, "Exempt lesson was withheld — should be kept"
        assert kept_m[0]["path"] == str(exempt_path)
    finally:
        hook._policy_manifest_cache = None


@pytest.mark.parametrize("failure", ["malformed", "unreadable"])
def test_cc_dropout_unavailable_manifest_skips_dropout(
    hook, monkeypatch, tmp_path, failure
):
    """A broken policy manifest activates the '*' sentinel, which must skip dropout
    entirely to preserve the exempt guarantee: when classification is unreliable,
    no lesson is withheld — not even lessons that would otherwise be holdout."""
    manifest_file = tmp_path / "manifest.yaml"
    manifest_file.write_text("[" if failure == "malformed" else "{}", encoding="utf-8")
    hook._policy_manifest_cache = None
    monkeypatch.setattr(hook, "_policy_manifest_path", lambda: manifest_file)
    if failure == "unreadable":
        real_open = open

        def unreadable_manifest(path, *args, **kwargs):
            if path == manifest_file:
                raise PermissionError("manifest is unreadable")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", unreadable_manifest)
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON", "1.0")
    monkeypatch.setenv("LESSON_DROPOUT_LOG_DIR", str(tmp_path / "drop"))

    matches = [{"path": str(tmp_path / "lessons" / "broken.md"), "title": "Broken"}]
    kept_m = hook._apply_lesson_dropout(matches, f"sess-cc-{failure}", tmp_path)

    # Both failure modes activate the "*" sentinel → dropout is skipped, all lessons kept.
    assert kept_m == matches, "Lessons should be kept when manifest is unavailable"


def test_cc_dropout_withheld_has_effective_epsilon(hook, monkeypatch, tmp_path):
    """Withheld records in CC hook must include effective_epsilon."""
    import json
    import random as _random

    log_dir = tmp_path / "drop"
    monkeypatch.setenv("LESSON_DROPOUT_EPSILON", "1.0")
    monkeypatch.setenv("LESSON_DROPOUT_LOG_DIR", str(log_dir))
    monkeypatch.setenv("GPTME_SESSION_ID", "sess-cc-eff-eps")

    # Provide a real manifest (no "*" sentinel) so dropout is not suppressed.
    # Without a manifest, the sentinel path skips dropout to preserve exempt safety.
    hook._policy_manifest_cache = {
        "version": 1,
        "validated_core": [],
        "exempt": [],
        "holdout_population": [],  # real manifest, no "*" sentinel
    }
    _random.seed(0)
    matches = [{"path": "lessons/holdout/my-lesson.md", "title": "Holdout"}]
    try:
        hook._apply_lesson_dropout(matches, "sess-cc-eff-eps", tmp_path)
    finally:
        hook._policy_manifest_cache = None

    log_file = log_dir / "sess-cc-eff-eps.jsonl"
    records = [json.loads(line) for line in log_file.read_text().splitlines() if line]
    assert records, "No log written"
    withheld = records[0]["withheld"]
    assert withheld, "No withheld lessons"
    assert (
        "effective_epsilon" in withheld[0]
    ), "effective_epsilon missing from withheld record in CC hook"


@pytest.mark.parametrize(
    ("session_id", "filename"),
    [
        ("../escaped", "___escaped.jsonl"),
        ("nested/session", "nested_session.jsonl"),
        (r"..\escaped", "___escaped.jsonl"),
        (r"C:\logs\escaped", "C__logs_escaped.jsonl"),
        ("session:with spaces", "session_with_spaces.jsonl"),
        ("session_123-abc", "session_123-abc.jsonl"),
        (
            "85d684d2-d473-4bc3-9db8-0c9b1d3040be",
            "85d684d2-d473-4bc3-9db8-0c9b1d3040be.jsonl",
        ),
    ],
)
def test_cc_dropout_log_session_filename(
    hook, monkeypatch, tmp_path, session_id, filename
):
    """Use the hook's per-session filename convention and retain raw log identity."""
    log_dir = tmp_path / "dropout"
    monkeypatch.setenv("LESSON_DROPOUT_LOG_DIR", str(log_dir))
    hook._policy_manifest_cache = {
        "version": 1,
        "validated_core": [],
        "exempt": [],
        "holdout_population": [],
    }
    for assignment_id in ("assignment-1", "assignment-2"):
        hook._log_dropout(
            session_id,
            0.5,
            [],
            tmp_path,
            kept=[],
            event_type="UserPromptSubmit",
            assignment_id=assignment_id,
        )

    assert list(tmp_path.iterdir()) == [log_dir]
    assert list(log_dir.iterdir()) == [log_dir / filename]
    records = [
        json.loads(line) for line in (log_dir / filename).read_text().splitlines()
    ]
    assert [row["assignment_id"] for row in records] == ["assignment-1", "assignment-2"]
    for row in records:
        assert row["session_id"] == session_id
        assert row["epsilon"] == 0.5
        assert row["policy_version"] == 1
        assert row["event"] == "UserPromptSubmit"
        assert row["withheld"] == row["matched"] == []


@pytest.mark.parametrize("configured_dir", [False, True])
def test_cc_dropout_log_absolute_session_stays_in_log_dir(
    hook, monkeypatch, tmp_path, configured_dir
):
    """Absolute identities cannot replace either the default or configured root."""
    log_dir = (
        tmp_path / "dropout" if configured_dir else tmp_path / "state/lesson-dropout"
    )
    if configured_dir:
        monkeypatch.setenv("LESSON_DROPOUT_LOG_DIR", str(log_dir))
    else:
        monkeypatch.delenv("LESSON_DROPOUT_LOG_DIR", raising=False)
    hook._policy_manifest_cache = {"version": 1}
    outside = tmp_path / "absolute-target"
    hook._log_dropout(str(outside), 0.5, [], tmp_path, kept=[])

    assert not outside.with_suffix(".jsonl").exists()
    logs = list(log_dir.glob("*.jsonl"))
    assert len(logs) == 1
    assert json.loads(logs[0].read_text())["session_id"] == str(outside)


# --- format_lessons: SKILL.md pointer-injection on PreToolUse ---


def _skill_match(
    path: str, title: str = "computer-use", body: str = "FULL BODY"
) -> dict:
    return {
        "path": path,
        "title": title,
        "body": body,
        "description": "Use when you need to take screenshots or test web UIs.",
    }


def _lesson_match(
    path: str, title: str = "merge-conflicts", body: str = "LESSON BODY"
) -> dict:
    return {
        "path": path,
        "title": title,
        "body": body,
        "description": "Resolve merge conflicts cleanly.",
    }


def test_format_lessons_pretool_skill_renders_pointer_not_body(hook):
    """PreToolUse SKILL.md matches render as a compact pointer, not the full body."""
    skill = _skill_match("/workspace/skills/computer-use/SKILL.md")
    context = hook.format_lessons([skill], set(), event_type="PreToolUse")
    assert "FULL BODY" not in context
    assert "skill pointer" in context
    assert "computer-use" in context
    assert "Use when you need to take screenshots" in context
    assert "skills/computer-use/SKILL.md" in context
    assert "Read the full skill" in context


def test_format_lessons_userprompt_skill_keeps_full_body(hook):
    """UserPromptSubmit keeps full-body injection for SKILL.md matches."""
    skill = _skill_match("/workspace/skills/computer-use/SKILL.md")
    context = hook.format_lessons([skill], set(), event_type="UserPromptSubmit")
    assert "FULL BODY" in context
    assert "skill pointer" not in context


def test_format_lessons_pretool_lesson_keeps_full_body(hook):
    """PreToolUse keeps full-body injection for regular lessons (small by design)."""
    lesson = _lesson_match("/workspace/lessons/workflow/merge-conflicts.md")
    context = hook.format_lessons([lesson], set(), event_type="PreToolUse")
    assert "LESSON BODY" in context
    assert "skill pointer" not in context


def test_format_lessons_default_event_keeps_full_body(hook):
    """Default event_type (UserPromptSubmit) keeps full-body for backward compat."""
    skill = _skill_match("/workspace/skills/computer-use/SKILL.md")
    context = hook.format_lessons([skill], set())
    assert "FULL BODY" in context
    assert "skill pointer" not in context


# --- fixed-prompt repeat window (gptme/gptme-contrib#2170) ---


def prompt_repeat_result(hook, *args, **kwargs):
    with hook.check_prompt_repeat(*args, **kwargs) as result:
        return result


def test_prompt_repeat_window_injects_once_per_window(hook, tmp_path):
    """A fixed launcher prompt injects once per window, not on every run.

    Repeats must not refresh the stored position: if they did, the entry would
    stay inside the window forever by its own repeats and never inject again.
    """
    state_dir = tmp_path / "state"
    workspace = tmp_path / "ws"
    outcomes = [
        prompt_repeat_result(
            hook, "fixed launcher prompt", workspace, window=20, state_dir=state_dir
        )[0]
        for _ in range(60)
    ]
    injected = [index for index, repeat in enumerate(outcomes) if not repeat]
    assert injected == [0, 20, 40]


def test_prompt_repeat_window_distinct_prompts_always_inject(hook, tmp_path):
    """Different prompts never collide inside the window."""
    state_dir = tmp_path / "state"
    outcomes = [
        prompt_repeat_result(
            hook,
            f"prompt number {index}",
            tmp_path / "ws",
            window=20,
            state_dir=state_dir,
        )[0]
        for index in range(30)
    ]
    assert outcomes == [False] * 30
    assert len(set(outcomes)) == 1


def test_prompt_repeat_window_zero_disables(hook, tmp_path):
    """window=0 restores pre-change behaviour (every prompt injects)."""
    state_dir = tmp_path / "state"
    for _ in range(3):
        assert (
            prompt_repeat_result(
                hook, "same prompt", tmp_path, window=0, state_dir=state_dir
            )[0]
            is False
        )


def test_prompt_repeat_window_is_per_workspace(hook, tmp_path):
    """A shared /tmp state root must not leak repeats across workspaces."""
    state_dir = tmp_path / "state"
    workspace_a = tmp_path / "a"
    workspace_b = tmp_path / "b"
    assert (
        prompt_repeat_result(
            hook, "same prompt", workspace_a, window=20, state_dir=state_dir
        )[0]
        is False
    )
    assert (
        prompt_repeat_result(
            hook, "same prompt", workspace_b, window=20, state_dir=state_dir
        )[0]
        is False
    )
    assert (
        prompt_repeat_result(
            hook, "same prompt", workspace_a, window=20, state_dir=state_dir
        )[0]
        is True
    )


def test_prompt_repeat_window_strips_surrounding_whitespace(hook, tmp_path):
    """A trailing newline is transport noise, not a different prompt."""
    state_dir = tmp_path / "state"
    assert (
        prompt_repeat_result(
            hook, "same prompt\n", tmp_path, window=20, state_dir=state_dir
        )[0]
        is False
    )
    assert (
        prompt_repeat_result(
            hook, "  same prompt  ", tmp_path, window=20, state_dir=state_dir
        )[0]
        is True
    )


def test_prompt_repeat_window_env_parsing(hook, monkeypatch):
    """Malformed or missing knob values fall back to the documented default."""
    monkeypatch.delenv(hook.PROMPT_REPEAT_WINDOW_ENV, raising=False)
    assert hook.prompt_repeat_window() == 20
    monkeypatch.setenv(hook.PROMPT_REPEAT_WINDOW_ENV, "0")
    assert hook.prompt_repeat_window() == 0
    monkeypatch.setenv(hook.PROMPT_REPEAT_WINDOW_ENV, "5")
    assert hook.prompt_repeat_window() == 5
    monkeypatch.setenv(hook.PROMPT_REPEAT_WINDOW_ENV, "-3")
    assert hook.prompt_repeat_window() == 0
    monkeypatch.setenv(hook.PROMPT_REPEAT_WINDOW_ENV, "not-a-number")
    assert hook.prompt_repeat_window() == 20


def _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch):
    """Hermetic wiring; keep real formatting, emission and session dedup."""
    # Receipts go to $TMPDIR; never let a test append to production receipts.
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv(hook.PROMPT_REPEAT_WINDOW_ENV, raising=False)
    monkeypatch.delenv("HOLDOUT_LESSONS", raising=False)
    monkeypatch.setattr(hook, "_selector_settings", lambda: {})
    monkeypatch.setattr(hook, "_check_enrollment_admission", lambda *a: False)
    lessons = [
        {
            "path": "lessons/sample.md",
            "title": "sample",
            "body": "BODY",
            "description": "d",
            "score": 1.0,
        }
    ]
    monkeypatch.setattr(hook, "get_workspace", lambda: tmp_path)
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hook, "load_lesson_dirs", lambda ws: [tmp_path])
    monkeypatch.setattr(hook, "scan_lessons", lambda dirs: lessons)
    monkeypatch.setattr(hook, "detect_harness", lambda: "claude-code")
    monkeypatch.setattr(hook, "detect_session_category", lambda: None)
    monkeypatch.setattr(hook, "filter_by_harness", lambda items, harness: items)
    monkeypatch.setattr(hook, "filter_by_session_category", lambda items, cat: items)
    monkeypatch.setattr(hook, "filter_by_repo", lambda items, repo: items)
    monkeypatch.setattr(hook, "score_lessons", lambda *a, **k: list(lessons))
    monkeypatch.setattr(hook, "score_memories", lambda *a, **k: [])
    monkeypatch.setattr(hook, "_apply_lesson_dropout", lambda matches, *a, **k: matches)
    monkeypatch.setattr(hook, "_log_lesson_events", lambda *a, **k: None)
    monkeypatch.setattr(hook, "extract_tool_sequence", lambda tp: [])
    monkeypatch.setattr(hook, "log_trajectory_match", lambda *a, **k: None)
    monkeypatch.delenv("BOB_LESSON_PRECISION_DIR", raising=False)


def test_main_repeat_prompt_receipts_zero_bytes(hook, tmp_path, monkeypatch):
    """The repeat run receipts bytes=0/empty/fixed_prompt_repeat; the first injects."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "repeat-receipt",
        "cwd": str(tmp_path),
        "prompt": "identical launcher prompt",
    }
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))

    for _ in range(2):
        with pytest.raises(SystemExit) as exc_info:
            hook.main()
        assert exc_info.value.code == 0

    receipts = [
        json.loads(line)
        for line in (tmp_path / "cc-session-repeat-receipt-lessons-receipts.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [row["outcome"] for row in receipts] == ["emitted", "empty"]
    assert receipts[0]["bytes"] > 0
    assert receipts[1]["bytes"] == 0
    assert receipts[1]["reason"] == "fixed_prompt_repeat"


def test_main_pretooluse_ignores_prompt_window(hook, tmp_path, monkeypatch):
    """PreToolUse matching must not be gated by the prompt-hash window."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    calls = []

    def record_prompt_check(*args, **kwargs):
        calls.append(args)
        return False, "digest"

    monkeypatch.setattr(hook, "check_prompt_repeat", record_prompt_check)
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "pretool-window",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
    }
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))

    with pytest.raises(SystemExit):
        hook.main()

    assert calls == []


@pytest.mark.parametrize(
    "failure_point", ["scan_lessons", "format_lessons", "_emit_context"]
)
def test_failed_prompt_processing_does_not_suppress_retry(
    hook, tmp_path, monkeypatch, failure_point
):
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    payload = {"session_id": "retry", "cwd": str(tmp_path), "prompt": "fixed prompt"}
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
    original = getattr(hook, failure_point)

    def fail(*args, **kwargs):
        raise TimeoutError("hook budget exhausted")

    monkeypatch.setattr(hook, failure_point, fail)
    with pytest.raises(TimeoutError):
        hook.main()
    monkeypatch.setattr(hook, failure_point, original)
    with pytest.raises(SystemExit):
        hook.main()
    receipts = [
        json.loads(line)
        for line in (tmp_path / "cc-session-retry-lessons-receipts.jsonl")
        .read_text()
        .splitlines()
    ]
    assert receipts[-1]["outcome"] == "emitted"


@pytest.mark.parametrize("scope", ["cwd", "repo", "category", "holdout"])
def test_main_prompt_repeat_isolates_matching_scope(hook, tmp_path, monkeypatch, scope):
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    payload = {"session_id": "scope", "cwd": str(tmp_path), "prompt": "fixed prompt"}
    for index in range(2):
        payload["session_id"] = f"scope-{index}"
        if scope == "cwd":
            payload["cwd"] = str(tmp_path / str(index))
        elif scope == "repo":
            monkeypatch.setenv("GPTME_CURRENT_REPO", f"org/repo-{index}")
        elif scope == "holdout":
            monkeypatch.setenv("HOLDOUT_LESSONS", f"other-{index}")
        else:
            monkeypatch.setattr(hook, "detect_session_category", lambda: str(index))
        monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
        with pytest.raises(SystemExit):
            hook.main()
    receipts = [
        json.loads(
            (tmp_path / f"cc-session-scope-{index}-lessons-receipts.jsonl").read_text()
        )
        for index in range(2)
    ]
    assert [row["outcome"] for row in receipts] == ["emitted", "emitted"]


def test_main_holdout_run_does_not_suppress_non_holdout_repeat(
    hook, tmp_path, monkeypatch
):
    """A holdout arm that suppresses every match must not skip the next non-holdout run."""
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "holdout-arm",
        "cwd": str(tmp_path),
        "prompt": "merge conflict",
    }
    monkeypatch.setenv("HOLDOUT_LESSONS", "sample")
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
    with pytest.raises(SystemExit):
        hook.main()

    monkeypatch.delenv("HOLDOUT_LESSONS", raising=False)
    payload["session_id"] = "non-holdout-arm"
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
    with pytest.raises(SystemExit):
        hook.main()

    holdout_receipt = json.loads(
        (tmp_path / "cc-session-holdout-arm-lessons-receipts.jsonl").read_text()
    )
    live_receipt = json.loads(
        (tmp_path / "cc-session-non-holdout-arm-lessons-receipts.jsonl").read_text()
    )
    assert holdout_receipt["outcome"] == "empty"
    assert holdout_receipt["reason"] == "all_suppressed"
    assert live_receipt["outcome"] == "emitted"
    assert live_receipt["bytes"] > 0


def test_parallel_prompt_processing_injects_once(hook, tmp_path, monkeypatch):
    import io
    import multiprocessing
    import time

    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Barrier(4)
    results = ctx.Queue()
    scan = hook.scan_lessons

    def slow_scan(dirs):
        time.sleep(0.1)
        return scan(dirs)

    monkeypatch.setattr(hook, "scan_lessons", slow_scan)

    def run(index):
        hook._STDIN_CACHE = json.dumps(
            {
                "session_id": f"parallel-{index}",
                "cwd": str(tmp_path),
                "prompt": "fixed prompt",
            }
        )
        sys.stdout = io.StringIO()
        ready.wait(timeout=5)
        try:
            hook.main()
        except SystemExit:
            pass
        results.put(json.loads(sys.stdout.getvalue()))

    processes = [ctx.Process(target=run, args=(i,)) for i in range(4)]
    for process in processes:
        process.start()
    try:
        outputs = [results.get(timeout=10) for _ in processes]
    finally:
        for process in processes:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
    assert all(process.exitcode == 0 for process in processes)
    assert sum("additionalContext" in out["hookSpecificOutput"] for out in outputs) == 1
    state_files = list((tmp_path / "state").glob("prompt-window-*.json"))
    assert len(state_files) == 1
    assert json.loads(state_files[0].read_text())["seq"] == 4


def test_post_output_commit_is_nonblocking_fail_open(hook, tmp_path, monkeypatch):
    """A held workspace lock after emission must skip the commit, not hang."""
    original = hook.fcntl.flock
    nb = hook.fcntl.LOCK_EX | hook.fcntl.LOCK_NB

    def flock(handle, op):
        if op == nb:
            raise BlockingIOError("workspace lock held after emission")
        return original(handle, op)

    monkeypatch.setattr(hook.fcntl, "flock", flock)
    assert (
        prompt_repeat_result(hook, "prompt", tmp_path, window=20, state_dir=tmp_path)[0]
        is False
    )
    assert (
        prompt_repeat_result(hook, "prompt", tmp_path, window=20, state_dir=tmp_path)[0]
        is False
    )


def test_expired_prompt_lock_sidecars_are_pruned(hook, tmp_path):
    """JSON expiry also unlinks the matching scoped-prompt lock sidecar."""
    first = prompt_repeat_result(
        hook, "prompt-a", tmp_path, window=1, state_dir=tmp_path
    )[1]
    path = hook._prompt_window_file(tmp_path, tmp_path)
    sidecar = path.with_suffix(f".{first}.lock")
    assert sidecar.exists()
    # window=1 keeps a hash until seq - position > 1, so two later events
    # are required before prompt-a falls out of the map.
    prompt_repeat_result(hook, "prompt-b", tmp_path, window=1, state_dir=tmp_path)
    assert sidecar.exists()
    prompt_repeat_result(hook, "prompt-c", tmp_path, window=1, state_dir=tmp_path)
    assert not sidecar.exists()
    # The workspace lock itself is not a prompt sidecar and must remain.
    assert path.with_suffix(".lock").exists()


@pytest.mark.parametrize("recreated", [False, True])
def test_pruned_prompt_sidecar_opener_locks_current_inode(
    hook, tmp_path, monkeypatch, recreated
):
    """An opener racing expiry must not process under an unlinked lock inode."""
    path = hook._prompt_window_file(tmp_path, tmp_path)
    original_flock = hook.fcntl.flock
    pruned = False

    def prune_before_lock(handle, op):
        nonlocal pruned
        if not pruned and Path(handle.name) != path.with_suffix(".lock"):
            pruned = True
            # This invocation has opened the sidecar but not locked it yet.
            # A different prompt completes and prunes it under the state lock.
            with path.with_suffix(".lock").open("a") as state_lock:
                original_flock(state_lock, hook.fcntl.LOCK_EX)
                hook._prune_prompt_lock_sidecars(path, set())
            # Optionally another invocation creates a new inode before we lock.
            if recreated:
                Path(handle.name).touch()
        return original_flock(handle, op)

    monkeypatch.setattr(hook.fcntl, "flock", prune_before_lock)
    with hook.check_prompt_repeat(
        "prompt", tmp_path, window=20, state_dir=tmp_path
    ) as (repeat, digest):
        assert not repeat
        assert pruned
        with path.with_suffix(f".{digest}.lock").open("a") as contender:
            # Matching must hold the current pathname's lock, not the old inode.
            with pytest.raises(BlockingIOError):
                original_flock(contender, hook.fcntl.LOCK_EX | hook.fcntl.LOCK_NB)


def test_prompt_window_state_io_failure_fails_open(hook, tmp_path):
    state_dir = tmp_path / "not-a-directory"
    state_dir.write_text("blocked")
    assert (
        prompt_repeat_result(hook, "prompt", tmp_path, window=20, state_dir=state_dir)[
            0
        ]
        is False
    )


def test_prompt_window_lock_timeout_propagates_and_releases(
    hook, tmp_path, monkeypatch
):
    original = hook.fcntl.flock

    def timeout(*args):
        raise TimeoutError("hook budget exhausted while waiting for lock")

    monkeypatch.setattr(hook.fcntl, "flock", timeout)
    with pytest.raises(TimeoutError):
        prompt_repeat_result(hook, "prompt", tmp_path, window=20, state_dir=tmp_path)
    monkeypatch.setattr(hook.fcntl, "flock", original)
    assert (
        prompt_repeat_result(hook, "prompt", tmp_path, window=20, state_dir=tmp_path)[0]
        is False
    )


def test_prompt_window_process_death_allows_retry(hook, tmp_path):
    import multiprocessing

    ctx = multiprocessing.get_context("fork")
    acquired = ctx.Event()
    release = ctx.Event()

    def killed_processing():
        with hook.check_prompt_repeat(
            "prompt", tmp_path, window=20, state_dir=tmp_path
        ):
            acquired.set()
            release.wait(timeout=10)

    process = ctx.Process(target=killed_processing)
    process.start()
    try:
        assert acquired.wait(timeout=5)
    finally:
        process.kill()
        process.join(timeout=5)
    assert (
        prompt_repeat_result(hook, "prompt", tmp_path, window=20, state_dir=tmp_path)[0]
        is False
    )


def test_successful_no_match_is_recorded(hook, tmp_path, monkeypatch):
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(hook, "score_lessons", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "session_id": "no-match",
                "cwd": str(tmp_path),
                "prompt": "fixed prompt",
            }
        ),
    )
    for _ in range(2):
        with pytest.raises(SystemExit):
            hook.main()
    receipts = [
        json.loads(line)
        for line in (tmp_path / "cc-session-no-match-lessons-receipts.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [row["reason"] for row in receipts] == ["no_match", "fixed_prompt_repeat"]


@pytest.mark.parametrize("has_matches", [True, False])
def test_prompt_window_save_runs_after_budget_disarmed(
    hook, tmp_path, monkeypatch, capsys, has_matches
):
    """Bookkeeping after the final response cannot trigger a second response."""
    import signal

    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    if not has_matches:
        monkeypatch.setattr(hook, "score_lessons", lambda *a, **k: [])
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "session_id": "post-output",
                "cwd": str(tmp_path),
                "prompt": "fixed prompt",
            }
        ),
    )
    original_save = hook._save_prompt_window
    saved = []

    def check_save(path, state):
        assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
        saved.append(state)
        original_save(path, state)

    monkeypatch.setattr(hook, "_save_prompt_window", check_save)
    hook._arm_hook_budget(60)
    try:
        with pytest.raises(SystemExit):
            hook.main()
    finally:
        hook._disarm_hook_budget()
    assert len(saved) == 1
    output = json.loads(capsys.readouterr().out)
    assert ("additionalContext" in output["hookSpecificOutput"]) == has_matches


def test_repeated_prompt_preserves_tool_selector_query(hook, tmp_path, monkeypatch):
    """A fresh repeated-prompt session still calls the selector on tool events."""
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    requests_file = tmp_path / "selector-requests.jsonl"
    command = [
        sys.executable,
        "-c",
        (
            "import json,sys; from pathlib import Path; "
            "request=json.load(sys.stdin); "
            f"f=Path({str(requests_file)!r}).open('a'); "
            "f.write(json.dumps(request)+'\\n'); f.close(); "
            "print(json.dumps({'version':1, 'status':'empty', 'ids':[]}))"
        ),
    ]
    monkeypatch.setattr(
        hook,
        "_selector_settings",
        lambda: {
            "LESSONS_SELECTOR_COMMAND": json.dumps(command),
            "LESSONS_SELECTOR_GUARDS": "lessons/guard.md",
            "LESSONS_SELECTOR_MODEL": "test-model",
            "LESSONS_SELECTOR_MAX_CALLS": "2",
        },
    )
    monkeypatch.setattr(hook, "_check_enrollment_admission", lambda *a: True)
    monkeypatch.setattr(hook, "_classify_lesson", lambda path: ("advisory", ""))
    payload: dict = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": str(tmp_path),
        "prompt": "fixed prompt",
    }
    for sid in ("first", "repeated"):
        payload["session_id"] = sid
        monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
        with pytest.raises(SystemExit):
            hook.main()
    assert hook.load_session_state("repeated").get("selector_query") == "fixed prompt"
    requests_file.write_text("")
    payload.update(
        hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "ls"}
    )
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
    with pytest.raises(SystemExit):
        hook.main()
    requests = [json.loads(line) for line in requests_file.read_text().splitlines()]
    assert len(requests) == 1
    assert requests[0]["event_kind"] == "tool"
    assert requests[0]["query"] == "fixed prompt"


@pytest.mark.parametrize("window", [0, 20])
def test_prompt_window_without_fcntl_still_matches(tmp_path, monkeypatch, window):
    original_import = builtins.__import__

    def no_fcntl(name, *args, **kwargs):
        if name == "fcntl":
            raise ModuleNotFoundError("No module named 'fcntl'")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_fcntl)
    portable_hook = load_hook(HOOK_PATH)
    _patch_main_for_prompt_repeat(portable_hook, tmp_path, monkeypatch)
    monkeypatch.setenv(portable_hook.PROMPT_REPEAT_WINDOW_ENV, str(window))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    for index in range(2):
        monkeypatch.setattr(
            portable_hook,
            "_STDIN_CACHE",
            json.dumps({"session_id": f"portable-{index}", "prompt": "fixed prompt"}),
        )
        with pytest.raises(SystemExit):
            portable_hook.main()
        receipt = json.loads(
            (
                tmp_path / f"cc-session-portable-{index}-lessons-receipts.jsonl"
            ).read_text()
        )
        assert receipt["outcome"] == "emitted"


@pytest.mark.parametrize("field", ["seq", "hash"])
def test_prompt_window_overflow_state_fails_open(hook, tmp_path, field):
    _, digest = prompt_repeat_result(hook, "prompt", tmp_path, window=0)
    path = hook._prompt_window_file(tmp_path, tmp_path)
    state = {"seq": float("inf"), "hashes": {}}
    if field == "hash":
        state = {"seq": 1, "hashes": {digest: float("inf")}}
    path.write_text(json.dumps(state))
    assert not prompt_repeat_result(
        hook, "prompt", tmp_path, window=20, state_dir=tmp_path
    )[0]
    assert prompt_repeat_result(
        hook, "prompt", tmp_path, window=20, state_dir=tmp_path
    )[0]


@pytest.mark.parametrize("different_scope", [False, True])
def test_distinct_prompt_processing_overlaps(hook, tmp_path, different_scope):
    """Matching can overlap; all independently completed hashes must survive."""
    import multiprocessing

    ctx = multiprocessing.get_context("fork")
    matching = ctx.Barrier(4)
    results = ctx.Queue()

    def run(index):
        prompt = "prompt" if different_scope else f"prompt-{index}"
        scope = (str(index),) if different_scope else ()
        try:
            with hook.check_prompt_repeat(
                prompt, tmp_path, window=20, state_dir=tmp_path, scope=scope
            ) as (repeat, _):
                assert not repeat
                matching.wait(timeout=2)
            results.put("completed")
        except Exception as exc:
            results.put(type(exc).__name__)

    processes = [ctx.Process(target=run, args=(index,)) for index in range(4)]
    for process in processes:
        process.start()
    try:
        outcomes = [results.get(timeout=10) for _ in processes]
    finally:
        for process in processes:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
    assert outcomes == ["completed"] * 4
    state = json.loads(hook._prompt_window_file(tmp_path, tmp_path).read_text())
    assert state["seq"] == 4
    assert len(state["hashes"]) == 4
    for index in range(4):
        assert prompt_repeat_result(
            hook,
            "prompt" if different_scope else f"prompt-{index}",
            tmp_path,
            window=20,
            state_dir=tmp_path,
            scope=(str(index),) if different_scope else (),
        )[0]


# --- line-level prompt novelty (gptme/gptme-contrib#2170 residual) ---


def _launcher_prompt(label: str, session_uuid: str, deadline: str, bullet: str):
    """Real-shaped autonomous launcher prompt: boilerplate plus per-run ids."""
    return "\n".join(
        [
            "You are Bob, running an autonomous session.",
            "## Work selection",
            "Run the cascade selector and pick the highest-value unblocked item.",
            f"uv run coordination work-claim bob-autonomous-claude-code-{label}"
            f"-{session_uuid} 'task:<id>' --ttl 60",
            f"Session ID: {session_uuid}",
            f"Session label: `{label}`",
            f"Write your journal to journal/2026-11-14/autonomous-session-{label}.md",
            f"Soft deadline: {deadline} UTC",
            f"- {bullet}",
            "Commit with git-safe-commit and push before the deadline.",
            "",
        ]
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "claim bob-autonomous-claude-code-4107-abc",
            "claim bob-autonomous-claude-code-7ccf-abc",
        ),
        ("session 883d done", "session 4a1f done"),
        ("deadline 15:45 UTC", "deadline 09:05:12 UTC"),
        (
            "id 6f3a1c2e-1b2c-4d5e-8f90-0123456789ab",
            "id 00000000-aaaa-4bbb-8ccc-dddddddddddd",
        ),
        ("journal/2026-11-14/x-1.md", "journal/2026-11-13/x-2.md"),
    ],
)
def test_normalize_prompt_line_collapses_per_run_ids(hook, first, second):
    assert hook._normalize_prompt_line(first) == hook._normalize_prompt_line(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("fix issue 123", "fix issue 456"),
        ("see #2170", "see #2171"),
        ("retry 3 times", "retry 5 times"),
        ("decade of added beef", "decade of added face"),
    ],
)
def test_normalize_prompt_line_keeps_plain_numbers_and_words(hook, first, second):
    assert hook._normalize_prompt_line(first) != hook._normalize_prompt_line(second)


def test_normalize_prompt_line_is_linear_on_long_hex_run(hook):
    """gptme/gptme-contrib#3061: a pasted separator-free blob must not be
    rescanned from every offset (master took ~3 s on 20k chars)."""
    for line in ("0x" + "6080" * 5000, "a" * 20000 + "-b"):
        start = time.monotonic()
        hook._normalize_prompt_line(line)
        assert time.monotonic() - start < 0.5, line[:12]


def test_launcher_prompt_with_varying_ids_is_a_repeat(hook, tmp_path):
    """Two runs differing only in label, UUID and deadline repeat (#2170 gap)."""
    first = _launcher_prompt(
        "7ccf", "6f3a1c2e-1b2c-4d5e-8f90-0123456789ab", "15:45", "Prefer code work."
    )
    second = _launcher_prompt(
        "883d", "00000000-aaaa-4bbb-8ccc-dddddddddddd", "16:30", "Prefer code work."
    )
    assert first != second
    assert not prompt_repeat_result(
        hook, first, tmp_path, window=20, state_dir=tmp_path
    )[0]
    decision = prompt_repeat_result(
        hook, second, tmp_path, window=20, state_dir=tmp_path
    )
    assert decision[0] is True
    assert decision.lines_novel == 0
    assert decision.lines_total == 10


def test_launcher_prompt_matches_only_novel_lines(hook, tmp_path):
    """A changed bullet is matched alone; the seen boilerplate is not."""
    uuid = "6f3a1c2e-1b2c-4d5e-8f90-0123456789ab"
    first = _launcher_prompt("7ccf", uuid, "15:45", "Prefer code work.")
    second = _launcher_prompt(
        "883d", uuid, "16:30", "BOUND WORK ITEM: fix the merge conflict in #42"
    )
    whole = prompt_repeat_result(hook, first, tmp_path, window=20, state_dir=tmp_path)
    assert whole.match_text == first
    assert (whole.lines_total, whole.lines_novel) == (10, 10)
    decision = prompt_repeat_result(
        hook, second, tmp_path, window=20, state_dir=tmp_path
    )
    assert decision[0] is False
    assert decision.match_text == "- BOUND WORK ITEM: fix the merge conflict in #42"
    assert (decision.lines_total, decision.lines_novel) == (10, 1)


def test_boilerplate_lines_age_out_once_per_window(hook, tmp_path):
    """Seen lines keep their position, so boilerplate is matched 1 in N runs."""
    boilerplate = "Run the cascade selector and pick work."
    runs_with_boilerplate = []
    for index in range(60):
        prompt = f"{boilerplate}\nunique bullet number {index}"
        decision = prompt_repeat_result(
            hook, prompt, tmp_path, window=20, state_dir=tmp_path
        )
        assert decision[0] is False  # the unique bullet is always novel
        if boilerplate in decision.match_text:
            runs_with_boilerplate.append(index)
    assert runs_with_boilerplate == [0, 20, 40]


def test_prompt_line_state_is_scoped(hook, tmp_path):
    """A line seen under one matching scope is still novel under another."""
    assert not prompt_repeat_result(
        hook, "same line", tmp_path, window=20, state_dir=tmp_path, scope=("a",)
    )[0]
    assert not prompt_repeat_result(
        hook, "same line", tmp_path, window=20, state_dir=tmp_path, scope=("b",)
    )[0]


def test_main_varying_launcher_prompt_share_and_receipts(hook, tmp_path, monkeypatch):
    """Acceptance: across 20 real-shaped runs whose ids all differ, prompt-time
    matching on the boilerplate happens once; receipts record line counts."""
    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    queries: list[str] = []

    def score(lessons, text, **kwargs):
        queries.append(text)
        return list(lessons) if "cascade selector" in text else []

    monkeypatch.setattr(hook, "score_lessons", score)
    for index in range(20):
        prompt = _launcher_prompt(
            f"{index:04d}",
            f"{index:08x}-aaaa-4bbb-8ccc-dddddddddddd",
            f"{index % 24:02d}:{index:02d}",
            "Prefer code work.",
        )
        monkeypatch.setattr(
            hook,
            "_STDIN_CACHE",
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": f"launcher-{index}",
                    "cwd": str(tmp_path),
                    "prompt": prompt,
                }
            ),
        )
        with pytest.raises(SystemExit):
            hook.main()

    receipts = [
        json.loads(
            (tmp_path / f"cc-session-launcher-{index}-lessons-receipts.jsonl")
            .read_text()
            .splitlines()[-1]
        )
        for index in range(20)
    ]
    assert receipts[0]["outcome"] == "emitted"
    assert receipts[0]["prompt_lines"] == receipts[0]["prompt_novel_lines"] == 10
    # The lone all-digit label line stays novel by design (plain numbers are
    # never normalized), so later runs match only that line and inject nothing.
    assert sum(row["outcome"] == "emitted" for row in receipts) == 1
    assert [row["prompt_novel_lines"] for row in receipts[1:]] == [1] * 19
    assert [row["reason"] for row in receipts[1:]] == ["no_match"] * 19
    assert all("cascade selector" not in query for query in queries[1:])


@pytest.mark.parametrize("agent_workspace", [False, True])
def test_linked_worktrees_share_one_prompt_window(
    hook, tmp_path, monkeypatch, agent_workspace
):
    """Real hook calls share repeats across worktrees, not unrelated repos."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    git = [
        "git",
        "-C",
        str(repo),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    subprocess.run([*git, "worktree", "add", "-q", "-b", "a", str(wt_a)], check=True)
    subprocess.run([*git, "worktree", "add", "-q", "-b", "b", str(wt_b)], check=True)
    state = tmp_path / "state"
    state.mkdir()
    main = hook._prompt_window_file(repo, state)
    assert hook._prompt_window_file(wt_a, state) == main
    assert hook._prompt_window_file(wt_b, state) == main
    # An unrelated repository keeps its own window.
    other = tmp_path / "other"
    other.mkdir()
    assert hook._prompt_window_file(other, state) != main

    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    receipts = []
    for index, cwd in enumerate((repo, wt_a, wt_b, other)):
        # Exercise both a fixed agent brain and workspace discovery per checkout.
        monkeypatch.setattr(
            hook, "get_workspace", lambda: tmp_path if agent_workspace else cwd
        )
        session = f"worktree-{index}"
        monkeypatch.setattr(
            hook,
            "_STDIN_CACHE",
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": session,
                    "cwd": str(cwd),
                    "prompt": "identical launcher prompt",
                }
            ),
        )
        with pytest.raises(SystemExit) as exc_info:
            hook.main()
        assert exc_info.value.code == 0
        receipts.append(
            json.loads(
                (tmp_path / f"cc-session-{session}-lessons-receipts.jsonl").read_text()
            )
        )
    assert [row["outcome"] for row in receipts] == [
        "emitted",
        "empty",
        "empty",
        "emitted",
    ]
    for row in receipts[1:3]:
        assert row["reason"] == "fixed_prompt_repeat"
        assert row["bytes"] == row["prompt_novel_lines"] == 0
    assert receipts[0]["bytes"] > 0
    assert receipts[3]["bytes"] > 0


def test_linked_worktree_subdirectories_share_one_prompt_window(
    hook, tmp_path, monkeypatch
):
    """A hook cwd inside a worktree subdirectory still shares the window (#2346)."""
    import subprocess

    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (repo / "sub" / "f.txt").write_text("x\n")
    git = [
        "git",
        "-C",
        str(repo),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "sub/f.txt"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    wt_a, wt_b = tmp_path / "wt-a", tmp_path / "wt-b"
    subprocess.run([*git, "worktree", "add", "-q", "-b", "a", str(wt_a)], check=True)
    subprocess.run([*git, "worktree", "add", "-q", "-b", "b", str(wt_b)], check=True)
    assert hook._window_workspace(wt_a / "sub") == (repo / "sub").resolve()
    state = tmp_path / "state"
    state.mkdir()
    main_sub = hook._prompt_window_file(repo / "sub", state)
    assert hook._prompt_window_file(wt_a / "sub", state) == main_sub
    assert hook._prompt_window_file(wt_b / "sub", state) == main_sub
    # A different subdirectory keeps its own window, as it does in one checkout.
    assert hook._prompt_window_file(wt_a, state) != main_sub

    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    receipts = []
    for index, cwd in enumerate((wt_a / "sub", wt_b / "sub")):
        monkeypatch.setattr(hook, "get_workspace", lambda: cwd)
        session = f"worktree-sub-{index}"
        monkeypatch.setattr(
            hook,
            "_STDIN_CACHE",
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": session,
                    "cwd": str(cwd),
                    "prompt": "identical launcher prompt",
                }
            ),
        )
        with pytest.raises(SystemExit) as exc_info:
            hook.main()
        assert exc_info.value.code == 0
        receipts.append(
            json.loads(
                (tmp_path / f"cc-session-{session}-lessons-receipts.jsonl").read_text()
            )
        )
    assert [row["outcome"] for row in receipts] == ["emitted", "empty"]
    assert receipts[1]["reason"] == "fixed_prompt_repeat"


def test_window_workspace_ignores_malformed_git_file(hook, tmp_path):
    (tmp_path / ".git").write_text("not a gitdir pointer\n")
    assert hook._window_workspace(tmp_path) == tmp_path
    (tmp_path / ".git").write_text("gitdir: /nonexistent/x/.git/worktrees/y\n")
    assert hook._window_workspace(tmp_path) == tmp_path


# --- PreToolUse: skills need an explicit routing match ---


def _scored(path: str, matched_by: list[str], is_skill: bool) -> dict:
    return {
        "path": path,
        "title": Path(path).parent.name,
        "score": 1.0,
        "matched_by": matched_by,
        "is_skill": is_skill,
    }


@pytest.mark.parametrize("routed_skills_only", [False, True])
def test_routed_skills_only_drops_descriptor_only_skills(
    hook, monkeypatch, routed_skills_only
):
    upstream = [
        _scored("/w/skills/phone-ocr/SKILL.md", ["description:phone"], True),
        _scored("/w/skills/end/SKILL.md", ["wrap up"], True),
        _scored("/w/skills/guard/SKILL.md", ["bm25:0.9"], True),
        _scored("/w/lessons/tools/foo.md", ["description:foo"], False),
    ]
    monkeypatch.setattr(hook, "_GPTME_RAG_AVAILABLE", True)
    monkeypatch.setattr(
        hook, "_upstream_score_lessons", lambda *a, **k: [dict(r) for r in upstream]
    )
    monkeypatch.setattr(hook, "load_ts_means", lambda paths: {})
    monkeypatch.setattr(
        hook,
        "_classify_lesson",
        lambda path: ("exempt", 0) if "/guard/" in path else ("normal", 0),
    )

    kept = {
        r["path"]
        for r in hook.score_lessons(
            [], "x", max_results=10, routed_skills_only=routed_skills_only
        )
    }

    assert "/w/skills/end/SKILL.md" in kept  # explicit keyword routing
    assert "/w/skills/guard/SKILL.md" in kept  # policy-exempt
    assert "/w/lessons/tools/foo.md" in kept  # lessons are not gated
    assert ("/w/skills/phone-ocr/SKILL.md" in kept) is (not routed_skills_only)


# --- Byte budget ---


def _budget_lesson(i: int, body_len: int = 3000) -> dict:
    return {
        "path": f"lessons/l{i}.md",
        "title": f"l{i}",
        "body": "x" * body_len,
        "description": "d",
        "score": 100.0 - i,
    }


def _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons):
    """Hermetic main(): lesson ``i`` matches when the prompt contains ``k<i>``."""
    import re

    _patch_main_for_prompt_repeat(hook, tmp_path, monkeypatch)
    monkeypatch.setenv(hook.PROMPT_REPEAT_WINDOW_ENV, "0")
    monkeypatch.delenv(hook.EVENT_BYTE_BUDGET_ENV, raising=False)
    monkeypatch.delenv(hook.SESSION_BYTE_BUDGET_ENV, raising=False)
    monkeypatch.setattr(hook, "scan_lessons", lambda dirs: lessons)

    def score(items, text, **_kw):
        wanted = {int(n) for n in re.findall(r"\bk(\d+)\b", text)}
        return [dict(m) for i, m in enumerate(items) if i in wanted]

    monkeypatch.setattr(hook, "score_lessons", score)


def _run_prompt(hook, monkeypatch, capsys, session_id, prompt):
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": session_id,
                "prompt": prompt,
            }
        ),
    )
    with pytest.raises(SystemExit) as exc_info:
        hook.main()
    assert exc_info.value.code == 0
    out = json.loads(capsys.readouterr().out)
    return out["hookSpecificOutput"].get("additionalContext", "")


def _receipts(tmp_path, session_id):
    path = tmp_path / f"cc-session-{session_id}-lessons-receipts.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_byte_budgets_env(hook, monkeypatch):
    monkeypatch.delenv(hook.EVENT_BYTE_BUDGET_ENV, raising=False)
    monkeypatch.delenv(hook.SESSION_BYTE_BUDGET_ENV, raising=False)
    assert hook.byte_budgets() == (8000, 24000)
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, "0")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, "500")
    assert hook.byte_budgets() == (0, 500)
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, "-3")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, "lots")
    assert hook.byte_budgets() == (0, 24000)


def test_fit_under_budget_unchanged(hook):
    matches = [_budget_lesson(0, 100), _budget_lesson(1, 100)]
    kept, dropped = hook.fit_lessons_to_budget(matches, "UserPromptSubmit", 10_000)
    assert kept == matches and dropped == []


def test_fit_keeps_whole_lessons_first_fit_in_priority_order(hook):
    big, small_a, small_b = (
        _budget_lesson(0, 5000),
        _budget_lesson(1, 100),
        _budget_lesson(2, 100),
    )
    allowed = hook._context_bytes([small_a, small_b], "UserPromptSubmit") + 10
    kept, dropped = hook.fit_lessons_to_budget(
        [big, small_a, small_b], "UserPromptSubmit", allowed
    )
    assert [m["path"] for m in kept] == [small_a["path"], small_b["path"]]
    assert dropped == [big]
    context = hook.format_lessons(kept, set())
    assert len(context.encode()) <= allowed
    # Kept lessons are whole: every kept body is present in full.
    assert context.count("x" * 100) == 2


def test_fit_drops_single_lesson_larger_than_budget(hook):
    lesson = _budget_lesson(0, 5000)
    assert hook.fit_lessons_to_budget([lesson], "UserPromptSubmit", 200) == (
        [],
        [lesson],
    )
    assert hook.fit_lessons_to_budget([lesson], "UserPromptSubmit", 0)[0] == []


def test_fit_counts_utf8_bytes_not_chars(hook):
    lesson = _budget_lesson(0, 0)
    lesson["body"] = "✓" * 10
    n = hook._context_bytes([lesson], "UserPromptSubmit")
    assert n > len(hook.format_lessons([lesson], set()))
    assert hook.fit_lessons_to_budget([lesson], "UserPromptSubmit", n)[0] == [lesson]
    assert hook.fit_lessons_to_budget([lesson], "UserPromptSubmit", n - 1)[0] == []


def test_main_under_budget_unchanged(hook, tmp_path, monkeypatch, capsys):
    lessons = [_budget_lesson(i, 100) for i in range(3)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    context = _run_prompt(hook, monkeypatch, capsys, "small", "k0 k1 k2")
    assert context == hook.format_lessons(lessons, set())
    receipt = _receipts(tmp_path, "small")[-1]
    assert receipt["budget_dropped"] == 0
    assert receipt["session_bytes"] == receipt["bytes"] == len(context.encode())


def test_main_budget_per_event_and_per_session(hook, tmp_path, monkeypatch, capsys):
    """Ten matching ~3 KB lessons under 8,000/24,000: both caps hold, and a
    lesson trimmed from one event is injected by a later one."""
    lessons = [_budget_lesson(i) for i in range(10)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    prompts = [
        "k0 k1 k2 k3 k4",
        "k5 k6 k7 k8 k9",
        "k2 k3 k4 k7 k8",
        "k4 k7 k8 k9",
        "k7 k8 k9",
    ]
    contexts = [_run_prompt(hook, monkeypatch, capsys, "budget", p) for p in prompts]
    receipts = _receipts(tmp_path, "budget")

    sizes = [len(c.encode()) for c in contexts]
    assert all(size <= 8000 for size in sizes)
    assert sum(sizes) <= 24000
    # The first event kept l0 and l1 and dropped l2..l4 for size.
    assert "### l0\n" in contexts[0] and "### l1\n" in contexts[0]
    assert "### l2\n" not in contexts[0]
    assert receipts[0]["budget_dropped"] == 3
    # A trimmed lesson stays eligible and is injected by a later event.
    assert "### l2\n" in contexts[2]
    # session_bytes is the running total of emitted bytes.
    running = 0
    for receipt in receipts:
        running += receipt["bytes"]
        assert receipt["session_bytes"] == running
    # Session budget exhausted: the last event injects nothing.
    assert contexts[-1] == ""
    assert receipts[-1]["outcome"] == "empty"
    assert receipts[-1]["reason"] == "byte_budget"
    assert receipts[-1]["budget_dropped"] == 3


def test_claim_loser_does_not_spend_session_budget(hook, tmp_path, monkeypatch, capsys):
    """#3064: a hook that loses the in-flight claim must refund its reservation."""
    lessons = [_budget_lesson(0), _budget_lesson(1)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    size = hook._context_bytes([lessons[0]], "UserPromptSubmit")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, str(2 * size + 100))
    l0 = lessons[0]["path"]
    hook.update_session_state(  # the winner reserved l0 and holds its claim
        "s",
        lambda st: st.update(
            budget_bytes=size, inflight={l0: time.time()}, inflight_owners={l0: "w"}
        ),
    )
    assert _run_prompt(hook, monkeypatch, capsys, "s", "k0") == ""
    hook.update_session_state(
        "s", lambda st: st.update(injected=[l0], inflight={}, inflight_owners={})
    )
    assert hook.load_session_state("s")["budget_bytes"] == size
    assert "### l1\n" in _run_prompt(hook, monkeypatch, capsys, "s", "k1")


def test_main_marks_only_kept_lessons_injected(hook, tmp_path, monkeypatch, capsys):
    lessons = [_budget_lesson(i) for i in range(5)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    _run_prompt(hook, monkeypatch, capsys, "marks", "k0 k1 k2 k3 k4")
    state = hook.load_session_state("marks")
    assert sorted(state["injected"]) == ["lessons/l0.md", "lessons/l1.md"]
    assert state["budget_bytes"] > 0


def test_main_zero_disables_budgets(hook, tmp_path, monkeypatch, capsys):
    lessons = [_budget_lesson(i) for i in range(5)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, "0")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, "0")
    context = _run_prompt(hook, monkeypatch, capsys, "off", "k0 k1 k2 k3 k4")
    assert all(f"### l{i}\n" in context for i in range(5))
    assert len(context.encode()) > 8000
    receipt = _receipts(tmp_path, "off")[-1]
    assert "budget_dropped" not in receipt and "session_bytes" not in receipt


def test_main_zero_event_budget_keeps_session_budget(
    hook, tmp_path, monkeypatch, capsys
):
    lessons = [_budget_lesson(i) for i in range(5)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, "0")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, "10000")
    context = _run_prompt(hook, monkeypatch, capsys, "evoff", "k0 k1 k2 k3 k4")
    assert 8000 < len(context.encode()) <= 10000
    assert _run_prompt(hook, monkeypatch, capsys, "evoff", "k3 k4") == ""


def test_main_budget_error_fails_open(hook, tmp_path, monkeypatch, capsys):
    lessons = [_budget_lesson(i) for i in range(5)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)

    def boom(*_a, **_k):
        raise RuntimeError("accounting broke")

    monkeypatch.setattr(hook, "fit_lessons_to_budget", boom)
    context = _run_prompt(hook, monkeypatch, capsys, "err", "k0 k1 k2 k3 k4")
    # Untrimmed injection, exit 0, and the failure is visible in the receipt.
    assert all(f"### l{i}\n" in context for i in range(5))
    receipt = _receipts(tmp_path, "err")[-1]
    assert receipt["outcome"] == "emitted"
    assert receipt["budget_error"] is True


def test_corrupt_budget_counter_resets(hook, tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    monkeypatch.delenv(hook.EVENT_BYTE_BUDGET_ENV, raising=False)
    monkeypatch.delenv(hook.SESSION_BYTE_BUDGET_ENV, raising=False)
    hook.save_session_state("corrupt", {"injected": [], "budget_bytes": "junk"})
    kept, fields = hook.reserve_lesson_budget(
        "corrupt", [_budget_lesson(0, 10)], "UserPromptSubmit"
    )
    assert kept and fields["session_bytes"] > 0


def test_session_budgets_are_per_session(hook, tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    lesson = _budget_lesson(0)
    size = hook._context_bytes([lesson], "UserPromptSubmit")
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, "0")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, str(size * 2 + 50))
    totals = [
        hook.reserve_lesson_budget("s1", [lesson], "UserPromptSubmit")[1][
            "session_bytes"
        ]
        for _ in range(3)
    ]
    assert totals == [size, 2 * size, 2 * size]
    assert hook.reserve_lesson_budget("s2", [lesson], "UserPromptSubmit")[0]


def test_concurrent_reservations_share_session_budget(hook, tmp_path, monkeypatch):
    """Parallel hook processes of one session cannot both spend the remainder."""
    import multiprocessing

    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    lesson = _budget_lesson(0)
    size = hook._context_bytes([lesson], "PreToolUse")
    monkeypatch.setenv(hook.EVENT_BYTE_BUDGET_ENV, "0")
    monkeypatch.setenv(hook.SESSION_BYTE_BUDGET_ENV, str(size * 2 + 50))
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Barrier(6)
    results = ctx.Queue()

    def run():
        ready.wait(timeout=5)
        kept, _ = hook.reserve_lesson_budget("shared", [lesson], "PreToolUse")
        results.put(len(kept))

    processes = [ctx.Process(target=run) for _ in range(6)]
    for process in processes:
        process.start()
    try:
        kept_counts = [results.get(timeout=10) for _ in processes]
    finally:
        for process in processes:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
    assert sum(kept_counts) == 2
    assert hook.load_session_state("shared")["budget_bytes"] == 2 * size


def test_locked_state_update_preserves_budget_counter(hook, tmp_path, monkeypatch):
    """Other state writers (cooldown, dedup commit) keep the budget counter."""
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    hook.save_session_state("keep", {"injected": [], "budget_bytes": 1234})
    hook.update_session_state("keep", lambda state: state.update(last_pretool=1.0))
    state = hook.load_session_state("keep")
    assert state["budget_bytes"] == 1234 and state["last_pretool"] == 1.0


def test_stuck_state_lock_degrades_without_hanging(hook, tmp_path, monkeypatch):
    """A lock held elsewhere delays a state write by a bounded wait, then the
    write proceeds unlocked (the previous behaviour) rather than hanging."""
    import time

    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hook, "SESSION_STATE_LOCK_WAIT_SECONDS", 0.05)
    lock_path = hook._state_file("stuck").with_suffix(".state.lock")
    with open(lock_path, "a", encoding="utf-8") as holder:
        hook.fcntl.flock(holder, hook.fcntl.LOCK_EX)
        start = time.monotonic()
        hook.update_session_state("stuck", lambda state: state.update(last_pretool=2.0))
        assert time.monotonic() - start < 1.0
    assert hook.load_session_state("stuck")["last_pretool"] == 2.0


@pytest.mark.parametrize("broken", ["save", "load"])
def test_budget_state_io_failure_fails_open(
    hook, tmp_path, monkeypatch, capsys, broken
):
    """A counter that cannot be read or written must not trim against a wrong
    total or report a successful-looking session_bytes."""
    lessons = [_budget_lesson(i) for i in range(5)]
    _patch_main_for_budget(hook, tmp_path, monkeypatch, lessons)
    original_save, original_load = hook.save_session_state, hook.load_session_state

    def save(session_id, state, *, strict=False):
        if strict and broken == "save":
            raise OSError("disk full")
        original_save(session_id, state, strict=strict)

    def load(session_id, *, strict=False):
        if strict and broken == "load":
            raise ValueError("corrupt state file")
        return original_load(session_id, strict=strict)

    monkeypatch.setattr(hook, "save_session_state", save)
    monkeypatch.setattr(hook, "load_session_state", load)
    context = _run_prompt(hook, monkeypatch, capsys, f"io-{broken}", "k0 k1 k2 k3 k4")
    assert all(f"### l{i}\n" in context for i in range(5))
    receipt = _receipts(tmp_path, f"io-{broken}")[-1]
    assert receipt["budget_error"] is True
    assert "session_bytes" not in receipt


def test_session_state_writers_all_go_through_lock():
    """Every session-state write is a locked update (or the strict budget
    reservation, which already holds the lock), so no writer can overwrite
    a concurrent budget_bytes update with a stale copy."""
    source = HOOK_PATH.read_text()
    calls = [
        line.strip()
        for line in source.splitlines()
        if "save_session_state(" in line and not line.lstrip().startswith("def ")
    ]
    assert calls == [
        "save_session_state(session_id, state)",
        "save_session_state(session_id, state, strict=True)",
    ]


@pytest.mark.parametrize("max_total_chars", [1_500, 1_100])
def test_recent_transcript_strips_reminders_before_limiting(
    hook, tmp_path, max_total_chars
):
    transcript = tmp_path / "t.jsonl"
    reminder = (
        "<system-reminder>\n"
        + "Previously injected lesson\n" * 40
        + "</system-reminder>"
    )
    first = "Earlier tool output\n" + "a" * 800
    latest = "Latest tool output\n" + reminder + "Still tool output\n" + "b" * 800
    entries = [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "content": output}],
            },
        }
        for output in ("Outside the window", first, latest)
    ]
    transcript.write_text("\n".join(map(json.dumps, entries)) + "\n")

    latest_prefix = latest.replace(reminder, "")[:800]
    expected = first[: max_total_chars - len(latest_prefix) - 1] + "\n" + latest_prefix
    assert (
        hook.extract_recent_transcript_text(
            str(transcript), max_messages=2, max_total_chars=max_total_chars
        )
        == expected
    )


# --- Hook budget: the SIGALRM TimeoutError must not be swallowed ---


@pytest.mark.parametrize(
    "fn_name",
    ["get_already_injected", "extract_recent_transcript_text", "extract_tool_sequence"],
)
def test_transcript_readers_propagate_budget_timeout(
    hook, tmp_path, monkeypatch, fn_name
):
    """The budget alarm is one-shot: a reader that swallows it leaves the rest
    of the hook unbounded, so it must re-raise TimeoutError."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('{"type": "user"}\n')
    real_open = builtins.open

    def alarm_open(path, *args, **kwargs):
        if str(path) == str(transcript):
            raise TimeoutError("hook budget")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", alarm_open)
    fn = getattr(hook, fn_name)
    args = (
        ("sid", str(transcript))
        if fn_name == "get_already_injected"
        else (str(transcript),)
    )
    with pytest.raises(TimeoutError):
        fn(*args)


def test_load_session_state_propagates_budget_timeout(hook, monkeypatch):
    def alarm(_session_id):
        raise TimeoutError("hook budget")

    monkeypatch.setattr(hook, "_state_file", alarm)
    with pytest.raises(TimeoutError):
        hook.load_session_state("sid")


def test_budget_alarm_refires_after_a_swallowed_timeout(hook):
    """A broad handler that swallows the first alarm must not leave the rest
    of the hook unbounded: the alarm fires again until it is disarmed."""
    if not hasattr(signal, "setitimer"):
        pytest.skip("no setitimer on this platform")
    previous = signal.getsignal(signal.SIGALRM)
    swallowed = False
    try:
        hook._arm_hook_budget(0.05)
        with pytest.raises(TimeoutError):
            try:
                time.sleep(2)  # the first alarm lands here
            except Exception:
                swallowed = True  # ...and a broad handler eats it
            time.sleep(2)  # the remainder must still be interrupted
    finally:
        hook._disarm_hook_budget()
        signal.signal(signal.SIGALRM, previous)
    assert swallowed


# --- PreToolUse skill pointer must not count as full injection (#1729, #2384) ---


def _skill_budget_lesson() -> dict:
    lesson = _budget_lesson(0, 200)
    lesson.update(path="skills/demo/SKILL.md", title="demo", body="FULL SKILL BODY")
    return lesson


def _run_pretool(hook, monkeypatch, capsys, session_id, command):
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "session_id": session_id,
                "tool_name": "Bash",
                "tool_input": {"command": command},
            }
        ),
    )
    with pytest.raises(SystemExit) as exc_info:
        hook.main()
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    if not out.strip():
        return ""
    return json.loads(out)["hookSpecificOutput"].get("additionalContext", "")


def test_pretool_skill_pointer_does_not_suppress_full_body(
    hook, tmp_path, monkeypatch, capsys
):
    """A PreToolUse pointer leaves the skill eligible for its full body later."""
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [_skill_budget_lesson()])
    monkeypatch.setattr(hook, "select_advisory_lessons", lambda m, _i: m)

    pointer = _run_pretool(hook, monkeypatch, capsys, "ptr", "echo k0")
    assert "(skill pointer)" in pointer
    assert "FULL SKILL BODY" not in pointer

    full = _run_prompt(hook, monkeypatch, capsys, "ptr", "k0")
    assert "FULL SKILL BODY" in full
    state = hook.load_session_state("ptr")
    assert state["injected"] == ["skills/demo/SKILL.md"]


def test_pretool_skill_pointer_not_repeated(hook, tmp_path, monkeypatch, capsys):
    """The pointer is still emitted once per session on tool events."""
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [_skill_budget_lesson()])
    monkeypatch.setattr(hook, "select_advisory_lessons", lambda m, _i: m)

    assert "(skill pointer)" in _run_pretool(hook, monkeypatch, capsys, "rep", "k0")
    hook.update_session_state("rep", lambda state: state.update(last_pretool=0))
    assert _run_pretool(hook, monkeypatch, capsys, "rep", "k0") == ""
    state = hook.load_session_state("rep")
    assert state["injected"] == []
    assert state["pointed"] == ["skills/demo/SKILL.md"]


def test_transcript_pointer_is_not_counted_as_injected(hook, tmp_path):
    """Transcript fallback dedup only counts full-body renders."""
    skill = _skill_match("/workspace/skills/computer-use/SKILL.md")
    lesson = _lesson_match("/workspace/lessons/workflow/merge-conflicts.md")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"c": hook.format_lessons([skill, lesson], set(), "PreToolUse")})
        + "\n"
    )
    injected = hook.get_already_injected("no-state-session", str(transcript))
    assert lesson["path"] in injected
    assert skill["path"] not in injected


@pytest.mark.parametrize("rag_available", [True, False])
@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse"])
def test_budget_timeout_still_records_a_receipt(
    hook, tmp_path, monkeypatch, rag_available, event
):
    """A hook that runs out of budget must leave a measured-zero receipt;
    otherwise it is indistinguishable from a hook that never ran.

    ``main`` is replaced by one that cannot finish inside the budget. Running
    the real hook with a tiny budget races: on a small corpus ``main`` can
    finish (and receipt ``no_match``) before the alarm lands.
    """
    if not hasattr(signal, "setitimer"):
        pytest.skip("no setitimer on this platform")

    def slow_main():
        time.sleep(5)

    payload = {"hook_event_name": event, "session_id": "budget-timeout"}
    monkeypatch.setattr(hook, "main", slow_main)
    monkeypatch.setattr(hook, "_STDIN_CACHE", json.dumps(payload))
    monkeypatch.setattr(hook, "_GPTME_RAG_AVAILABLE", rag_available)
    previous = signal.getsignal(signal.SIGALRM)
    try:
        with pytest.raises(SystemExit) as exc_info:
            hook._run_with_budget(0.05)
    finally:
        signal.signal(signal.SIGALRM, previous)
    assert exc_info.value.code == 0
    receipts = tmp_path / "cc-session-budget-timeout-lessons-receipts.jsonl"
    rows = [json.loads(line) for line in receipts.read_text().splitlines()]
    assert rows[-1]["reason"] == "hook_budget_timeout"
    assert rows[-1].get("dependency_missing", False) is (not rag_available)
    assert rows[-1]["outcome"] == "empty"
    assert rows[-1]["hook"] == event
    assert rows[-1]["bytes"] == 0


def test_timeout_after_budget_reservation_omits_abandoned_fields(
    hook, tmp_path, monkeypatch, capsys
):
    """A timed-out emission must not report its abandoned decision metadata."""
    _patch_main_for_budget(hook, tmp_path, monkeypatch, [_budget_lesson(0, 100)])
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "reserved-timeout",
                "prompt": "k0",
            }
        ),
    )

    def timeout_after_reservation(*args, **kwargs):
        assert hook._RECEIPT_FIELDS["session_bytes"] > 0
        raise TimeoutError("hook budget")

    monkeypatch.setattr(hook, "_log_lesson_events", timeout_after_reservation)
    previous = signal.getsignal(signal.SIGALRM)
    try:
        with pytest.raises(SystemExit) as exc_info:
            hook._run_with_budget(5)
    finally:
        signal.signal(signal.SIGALRM, previous)
    assert exc_info.value.code == 0
    output = json.loads(capsys.readouterr().out)
    assert "additionalContext" not in output["hookSpecificOutput"]
    receipt = _receipts(tmp_path, "reserved-timeout")[-1]
    assert receipt["reason"] == "hook_budget_timeout"
    assert receipt["bytes"] == 0
    assert "session_bytes" not in receipt
    assert "budget_dropped" not in receipt
    assert "prompt_lines" not in receipt
    assert "prompt_novel_lines" not in receipt
    # Reservation is deliberately conservative; recovery must not overwrite
    # concurrent hooks' counters or block on the state lock after the timeout.
    assert hook.load_session_state("reserved-timeout")["budget_bytes"] > 0


def test_trajectory_persistence_fits_behind_two_other_lessons(hook):
    """The no-deletion rule must not be dropped because it ranks third.

    Its old text nearly filled the event budget alone, so any lesson ranked
    above it pushed it out (gptme-contrib#4264).
    """
    lessons_dir = Path(__file__).resolve().parent.parent / "lessons"
    shipped = [
        m
        for m in hook.scan_lessons([lessons_dir])
        if m["path"].endswith("/trajectory-persistence.md")
    ]
    assert len(shipped) == 1
    others = [
        {**shipped[0], "path": f"/other-{n}.md", "body": "x" * 2400, "score": 2.0}
        for n in range(2)
    ]
    kept, dropped = hook.fit_lessons_to_budget(
        [*others, {**shipped[0], "score": 1.0}],
        "PreToolUse",
        hook.DEFAULT_EVENT_BYTE_BUDGET,
    )
    assert dropped == []
    assert kept[-1]["path"] == shipped[0]["path"]
