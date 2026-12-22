"""A network lesson whose frontmatter is not a mapping must be rejected, not crash."""

import importlib
from pathlib import Path

import pytest

# "import" is a keyword, so the module can't be named in an import statement
import_mod = importlib.import_module("gptme_lessons_extras.import")


@pytest.mark.parametrize(
    "frontmatter", ["- network\n- match", "network", "just some text", "42"]
)
def test_review_rejects_non_mapping_frontmatter(tmp_path: Path, frontmatter: str):
    lesson = tmp_path / "lesson.md"
    lesson.write_text(f"---\n{frontmatter}\n---\n\n# Lesson\n")

    result = import_mod.review_network_lesson(lesson, tmp_path / "lessons")

    assert result["valid"] is False
    assert result["errors"] == ["No frontmatter found"]
