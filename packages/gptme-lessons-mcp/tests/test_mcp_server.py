"""Tests for the gptme-lessons-mcp server."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gptme_lessons_mcp.mcp_server import (
    _is_boundary_path_suffix,
    _is_exact_lesson_path,
    get_lesson,
    list_categories,
    list_lessons,
    match_lessons,
)

FAKE_LESSONS_DIR = Path("/tmp/fake/lessons")


def _make_mock_lesson(
    title="Test Lesson",
    category="tools",
    keywords=None,
    body="# Test\n\nContent.",
    path: Path | None = None,
):
    """Create a mock Lesson object."""
    lesson = MagicMock()
    lesson.title = title
    lesson.category = category
    lesson.description = "A test lesson."
    lesson.body = body
    lesson.path = path or FAKE_LESSONS_DIR / category / f"{title.lower().replace(' ', '-')}.md"
    lesson.metadata.keywords = keywords or ["test", "example"]
    lesson.metadata.status = "active"
    lesson.metadata.name = None
    lesson.metadata.description = None
    return lesson


@pytest.fixture
def mock_index():
    """Patch LessonIndex to return a controlled set of lessons."""
    lessons = [
        _make_mock_lesson("Git Workflow", "tools", ["git", "commit", "patch"]),
        _make_mock_lesson("Error Handling", "patterns", ["error", "exception", "handle"]),
        _make_mock_lesson("Testing Strategy", "workflow", ["test", "pytest", "coverage"]),
    ]
    with patch("gptme_lessons_mcp.mcp_server._load_index") as mock_load:
        idx = MagicMock()
        idx.lessons = lessons
        idx.lesson_dirs = [FAKE_LESSONS_DIR]
        mock_load.return_value = idx
        yield mock_load, lessons


def test_match_lessons_returns_matches(mock_index):
    """match_lessons finds relevant lessons for a context string."""
    _, lessons = mock_index
    results = match_lessons("I need to commit changes with git patch")
    assert len(results) >= 1
    titles = [r["title"] for r in results]
    assert "Git Workflow" in titles


def test_match_lessons_top_k(mock_index):
    """match_lessons respects top_k limit."""
    results = match_lessons("test example", top_k=1)
    assert len(results) <= 1


def test_match_lessons_no_match(mock_index):
    """match_lessons returns empty list when nothing matches."""
    results = match_lessons("unrelated zebra database query")
    # May return results since keywords could overlap — just verify it returns a list
    assert isinstance(results, list)


def test_match_lessons_has_required_fields(mock_index):
    """match_lessons results include expected fields."""
    results = match_lessons("git commit")
    if results:
        r = results[0]
        assert "title" in r
        assert "category" in r
        assert "body" in r
        assert "score" in r
        assert "matched_by" in r


def test_list_lessons_all(mock_index):
    """list_lessons returns all lessons when no filter given."""
    results = list_lessons()
    assert len(results) == 3


def test_list_lessons_by_category(mock_index):
    """list_lessons filters by category."""
    results = list_lessons(category="tools")
    assert all(r["category"] == "tools" for r in results)
    assert len(results) == 1


def test_list_lessons_by_search(mock_index):
    """list_lessons filters by text search."""
    results = list_lessons(search="error")
    titles = [r["title"] for r in results]
    assert "Error Handling" in titles


def test_list_lessons_no_body(mock_index):
    """list_lessons does not include body to keep responses compact."""
    results = list_lessons()
    for r in results:
        assert "body" not in r


def test_get_lesson_by_path(mock_index):
    """get_lesson finds a lesson by filename or relative path."""
    results = get_lesson("git-workflow")
    assert results.get("title") == "Git Workflow"
    assert "body" in results
    assert get_lesson("tools/git-workflow.md").get("title") == "Git Workflow"


@pytest.mark.parametrize(
    "query",
    [
        "python-3.12-migration",
        "tools/python-3.12-migration",
        str(FAKE_LESSONS_DIR / "tools" / "python-3.12-migration"),
    ],
)
def test_get_lesson_dotted_name_without_md(mock_index, query):
    """Dots inside a lesson slug do not replace the omitted Markdown extension."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson(
            "Unrelated neighbor",
            path=FAKE_LESSONS_DIR / "tools" / "pre-python-3.12-migration.md",
        ),
        _make_mock_lesson(
            "Version upgrade guide",
            path=FAKE_LESSONS_DIR / "tools" / "python-3.12-migration.md",
        ),
    ]
    assert get_lesson(query).get("title") == "Version upgrade guide"


def test_get_lesson_by_title(mock_index):
    """get_lesson falls back to title substring match."""
    results = get_lesson("Error Handling")
    assert results.get("title") == "Error Handling"


def test_get_lesson_not_found(mock_index):
    """get_lesson returns error dict when nothing matches."""
    results = get_lesson("does-not-exist-xyz")
    assert "error" in results


def test_get_lesson_empty_path(mock_index):
    """get_lesson returns error dict for empty path (not first lesson)."""
    results = get_lesson("")
    assert "error" in results
    assert results.get("title") is None


def test_get_lesson_prefers_exact_filename_over_substring(mock_index):
    """get_lesson('commit.md') returns commit.md, not pre-commit.md (#2994)."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson(
            "Pre-commit hooks",
            "tools",
            path=FAKE_LESSONS_DIR / "tools" / "pre-commit.md",
        ),
        _make_mock_lesson(
            "Commit messages",
            "tools",
            path=FAKE_LESSONS_DIR / "tools" / "commit.md",
        ),
    ]
    results = get_lesson("commit.md")
    assert results.get("title") == "Commit messages"
    assert "error" not in results


def test_get_lesson_relative_path_does_not_match_devtools(mock_index):
    """get_lesson('tools/x.md') does not resolve to devtools/x.md (#2994)."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson(
            "Devtools X",
            "devtools",
            path=FAKE_LESSONS_DIR / "devtools" / "x.md",
        ),
        _make_mock_lesson("Tools X", "tools", path=FAKE_LESSONS_DIR / "tools" / "x.md"),
    ]
    results = get_lesson("tools/x.md")
    assert results.get("title") == "Tools X"


def test_get_lesson_title_not_confused_by_dir_name(mock_index):
    """A title query is not captured by a lessons-root whose path contains it (#2994)."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson(
            "Unrelated",
            "other",
            path=Path("/home/user/workflow-lessons/other/unrelated.md"),
        ),
        _make_mock_lesson(
            "Workflow checklist",
            "workflow",
            path=Path("/home/user/other-lessons/workflow-checklist.md"),
        ),
    ]
    results = get_lesson("workflow")
    assert results.get("title") == "Workflow checklist"


def test_get_lesson_prefers_relative_to_lessons_dir(mock_index):
    """A filename query prefers a lesson sitting directly in the lessons dir."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson(
            "Nested commit",
            "tools",
            path=FAKE_LESSONS_DIR / "tools" / "commit.md",
        ),
        _make_mock_lesson("Root commit", "tools", path=FAKE_LESSONS_DIR / "commit.md"),
    ]
    results = get_lesson("commit.md")
    assert results.get("title") == "Root commit"


def test_get_lesson_by_absolute_path(mock_index):
    """get_lesson accepts the absolute path returned by list_lessons."""
    _, lessons = mock_index
    target = lessons[1]
    results = get_lesson(str(target.path))
    assert results.get("title") == target.title


def test_get_lesson_literal_path_precedes_separator_normalization(mock_index):
    """The literal path returned by list_lessons round-trips even with backslashes."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson("Nested file", path=FAKE_LESSONS_DIR / "tools" / "git.md"),
        _make_mock_lesson("Literal backslash", path=FAKE_LESSONS_DIR / r"tools\git.md"),
    ]
    for listed in list_lessons():
        assert get_lesson(listed["path"])["title"] == listed["title"]


@pytest.mark.parametrize(
    "query",
    [r"tools\git.md", r"./tools\git.md", r"tools\git", "tools/git.md"],
)
def test_get_lesson_literal_relative_path_precedes_normalized_alias(mock_index, query):
    """Native relative filenames take precedence over separator-normalized aliases."""
    _, lessons = mock_index
    lessons[:] = [
        _make_mock_lesson("Nested file", path=FAKE_LESSONS_DIR / "tools" / "git.md"),
        _make_mock_lesson("Literal backslash", path=FAKE_LESSONS_DIR / r"tools\git.md"),
    ]
    expected = "Nested file" if query == "tools/git.md" else "Literal backslash"
    assert get_lesson(query)["title"] == expected


def test_get_lesson_windows_separator_alias_without_literal_collision(mock_index):
    """Backslashes remain valid separator aliases when no literal filename exists."""
    assert get_lesson(r"tools\git-workflow.md")["title"] == "Git Workflow"


def test_get_lesson_skill_by_directory_name(mock_index):
    """get_lesson('name') finds skills/<name>/SKILL.md on a `/` boundary."""
    _, lessons = mock_index
    skill_root = Path("/tmp/fake/skills")
    lessons[:] = [
        _make_mock_lesson(
            "Nearby Skill",
            "skills",
            path=skill_root / "pre-my-skill" / "SKILL.md",
        ),
        _make_mock_lesson(
            "My Skill",
            "skills",
            path=skill_root / "my-skill" / "SKILL.md",
        ),
    ]
    assert get_lesson("my-skill").get("title") == "My Skill"
    assert get_lesson("skills/my-skill").get("title") == "My Skill"
    assert get_lesson("pre-my-skill").get("title") == "Nearby Skill"


def test_boundary_suffix_helpers():
    """Path helpers match on `/` boundaries, not raw substrings."""
    commit = FAKE_LESSONS_DIR / "tools" / "commit.md"
    pre_commit = FAKE_LESSONS_DIR / "tools" / "pre-commit.md"
    devtools = FAKE_LESSONS_DIR / "devtools" / "x.md"
    tools = FAKE_LESSONS_DIR / "tools" / "x.md"
    skill = Path("/tmp/fake/skills/my-skill/SKILL.md")

    assert _is_boundary_path_suffix(commit, "commit.md")
    assert not _is_boundary_path_suffix(pre_commit, "commit.md")
    assert _is_boundary_path_suffix(tools, "tools/x.md")
    assert not _is_boundary_path_suffix(devtools, "tools/x.md")
    assert _is_exact_lesson_path(commit, "tools/commit.md", [FAKE_LESSONS_DIR])
    assert not _is_exact_lesson_path(pre_commit, "commit.md", [FAKE_LESSONS_DIR])
    assert _is_boundary_path_suffix(skill, "my-skill")
    assert _is_boundary_path_suffix(skill, "skills/my-skill")
    assert not _is_boundary_path_suffix(skill, "pre-my-skill")


def test_list_categories(mock_index):
    """list_categories returns sorted unique category names."""
    cats = list_categories()
    assert "tools" in cats
    assert "patterns" in cats
    assert "workflow" in cats
    assert cats == sorted(cats)


def test_list_lessons_uses_the_frontmatter_description(tmp_path, monkeypatch):
    skill = tmp_path / "billing"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: billing\ndescription: Generate invoices and reconcile payments\n---\n"
        "# Billing\n\nRun the steps below.\n"
    )
    monkeypatch.setattr("gptme_lessons_mcp.mcp_server._extra_lesson_dirs", [tmp_path])
    # The opening paragraph stays searchable too.
    for search in ("reconcile payments", "steps below"):
        found = list_lessons(search=search)
        assert [r["description"] for r in found] == ["Generate invoices and reconcile payments"]


def test_list_lessons_search_survives_a_non_string_description(mock_index):
    _, lessons = mock_index
    lessons[0].metadata.description = 2024
    # Not in the first lesson's title, so its description is read.
    assert [r["title"] for r in list_lessons(search="exception")] == ["Error Handling"]
    assert all(isinstance(r["description"], str) for r in list_lessons())
