"""Archiving duplicates must never overwrite an already archived lesson."""

from pathlib import Path

from gptme_lessons_extras.utils.similarity import deduplicate_lessons

LESSON = "# Same Title\n\n## Context\nSame context.\n\n<!-- {} -->\n"


def _write_scored(lesson_dir: Path, category: str, name: str, score: int) -> None:
    path = lesson_dir / category / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nscores:\n  a: {score}\n---\n" + LESSON.format(category))


def _origins(archive_dir: Path) -> list[str]:
    return sorted(
        p.read_text().split("<!-- ")[1].split(" -->")[0]
        for p in archive_dir.rglob("*.md")
    )


def test_same_named_duplicates_are_all_archived(tmp_path: Path) -> None:
    lessons, archive = tmp_path / "lessons", tmp_path / "archive"
    _write_scored(lessons, "best", "best.md", 9)
    _write_scored(lessons, "patterns", "same.md", 1)
    _write_scored(lessons, "tools", "same.md", 1)

    result = deduplicate_lessons(lessons, archive)

    assert result["lessons_archived"] == 2
    assert _origins(archive) == ["patterns", "tools"]
    assert (lessons / "best" / "best.md").exists()


def test_later_run_keeps_previously_archived_lesson(tmp_path: Path) -> None:
    lessons, archive = tmp_path / "lessons", tmp_path / "archive"
    _write_scored(lessons, "best", "best.md", 9)
    for category in ("patterns", "tools", "workflow"):
        _write_scored(lessons, category, "same.md", 1)
        deduplicate_lessons(lessons, archive)

    assert _origins(archive) == ["patterns", "tools", "workflow"]
    assert sorted(p.name for p in archive.iterdir()) == [
        "same-2.md",
        "same-3.md",
        "same.md",
    ]
