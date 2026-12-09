"""Regression tests for lesson analytics keyword extraction."""

from pathlib import Path

import pytest
from gptme_lessons_extras.analytics import find_lesson_files


def _write_lesson(lessons_dir: Path, rel_path: str, content: str) -> Path:
    path = lessons_dir / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_scalar_keywords_value_is_one_keyword_not_characters(tmp_path: Path) -> None:
    # A plain-string keywords value used to become a list of characters, so
    # Keyword Analysis listed single letters instead of the phrase (#2993).
    _write_lesson(
        tmp_path,
        "tools/shell.md",
        "---\nmatch:\n  keywords: shell quoting\n---\n# Shell quoting\n",
    )

    _, _, keywords = find_lesson_files(tmp_path)["tools/shell.md"]

    assert keywords == ["shell quoting"]


def test_list_keywords_are_preserved(tmp_path: Path) -> None:
    _write_lesson(
        tmp_path,
        "git/rebase.md",
        '---\nmatch:\n  keywords:\n    - "git rebase"\n    - "force push"\n---\n# Rebase\n',
    )

    _, _, keywords = find_lesson_files(tmp_path)["git/rebase.md"]

    assert keywords == ["git rebase", "force push"]


@pytest.mark.parametrize(
    "yaml_value",
    ["404", "1.5", "true", "0", "2024-01-01", "0755", "12:30", "1_000"],
)
def test_non_string_scalar_keywords_value_yields_no_keyword(
    tmp_path: Path, yaml_value: str
) -> None:
    # PyYAML's YAML 1.1 resolvers turn these into int/float/bool/date, so
    # str() would not reproduce what the author wrote. gptme's lesson parser
    # drops non-string keywords; analytics must report the same set.
    _write_lesson(
        tmp_path,
        "tools/lesson.md",
        f"---\nmatch:\n  keywords: {yaml_value}\n---\n# L\n",
    )

    _, _, keywords = find_lesson_files(tmp_path)["tools/lesson.md"]

    assert keywords == []


def test_non_string_and_blank_list_keywords_are_dropped(tmp_path: Path) -> None:
    _write_lesson(
        tmp_path,
        "tools/lesson.md",
        "---\nmatch:\n  keywords: [0755, git rebase, true, '  ', '0755']\n---\n# L\n",
    )

    _, _, keywords = find_lesson_files(tmp_path)["tools/lesson.md"]

    assert keywords == ["git rebase", "0755"]
