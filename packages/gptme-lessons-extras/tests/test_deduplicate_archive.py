"""Archiving duplicates must never overwrite an already archived lesson."""

from itertools import permutations
from pathlib import Path

import pytest
from gptme_lessons_extras.utils import similarity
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
    # The report names the files as they are called in the archive.
    assert sorted(result["clusters"][0]["archived"]) == ["same-2.md", "same.md"]
    assert _origins(archive) == ["patterns", "tools"]
    assert (lessons / "best" / "best.md").exists()


def test_dry_run_reports_the_names_the_real_run_uses(tmp_path: Path) -> None:
    lessons, archive = tmp_path / "lessons", tmp_path / "archive"
    _write_scored(lessons, "best", "best.md", 9)
    _write_scored(lessons, "patterns", "same.md", 1)
    _write_scored(lessons, "tools", "same.md", 1)
    archive.mkdir()
    (archive / "same.md").write_text("earlier run\n")

    preview = deduplicate_lessons(lessons, archive, dry_run=True)

    assert sorted(preview["clusters"][0]["archived"]) == ["same-2.md", "same-3.md"]
    assert sorted(p.name for p in archive.iterdir()) == ["same.md"]  # nothing moved
    real = deduplicate_lessons(lessons, archive)
    assert sorted(real["clusters"][0]["archived"]) == sorted(
        preview["clusters"][0]["archived"]
    )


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


def test_merging_clusters_never_drops_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clusters must not depend on the order the directory is listed in."""
    similar = {(0, 1), (1, 2), (2, 3), (4, 5)}
    files = [tmp_path / f"{i}.md" for i in range(6)]
    for i, path in enumerate(files):
        path.write_text(f"# {i}\n")

    def fake_similarity(a: dict, b: dict) -> float:
        low, high = sorted((int(a["title"]), int(b["title"])))
        return 1.0 if (low, high) in similar else 0.0

    monkeypatch.setattr(similarity, "compute_similarity", fake_similarity)

    for order in permutations(files):

        class Listing:
            def rglob(self, _pattern: str, order: tuple[Path, ...] = order):
                return order

        clusters = similarity.find_similar_lessons(Listing())  # type: ignore[arg-type]
        titles = sorted(sorted(x["title"] for x in c) for c in clusters)
        assert titles == [["0", "1", "2", "3"], ["4", "5"]], order
