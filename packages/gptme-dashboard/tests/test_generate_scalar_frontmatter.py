"""Tests for scalar frontmatter handling in lesson scanning and JSON export."""

import json
from pathlib import Path

from gptme_dashboard.generate import generate_json, scan_lessons


def test_generate_json_date_lesson_status_and_keywords(tmp_path: Path):
    """Unquoted YAML dates in lesson frontmatter must not break the JSON export."""
    lessons_dir = tmp_path / "lessons" / "tools"
    lessons_dir.mkdir(parents=True)
    (lessons_dir / "dated.md").write_text(
        "---\nstatus: 2026-01-01\nmatch:\n  keywords:\n  - 2026-02-02\n---\n# Dated\n"
    )

    data = json.loads(generate_json(tmp_path))

    assert data["lessons"][0]["status"] == "2026-01-01"
    assert data["lessons"][0]["keywords"] == ["2026-02-02"]
    assert data["guidance"][0]["status"] == "2026-01-01"


def test_scan_lessons_keeps_scalar_source_text(tmp_path: Path):
    """Status and keywords keep the text the author wrote, not YAML 1.1 typing."""
    lessons_dir = tmp_path / "lessons" / "tools"
    lessons_dir.mkdir(parents=True)
    (lessons_dir / "typed.md").write_text(
        "---\nstatus: no\nmatch:\n  keywords:\n  - yes\n  - off\n  - 3.10\n  - 010\n"
        "  - 2026-01-01T00:00:00Z\n  - ~\n---\n# Typed\n"
    )

    lesson = scan_lessons(tmp_path)[0]

    assert lesson["status"] == "no"
    assert lesson["all_keywords"] == ["yes", "off", "3.10", "010", "2026-01-01T00:00:00Z"]


def test_scan_lessons_never_emits_container_reprs(tmp_path: Path):
    """A `: ` in an unquoted keyword keeps its text; other containers are skipped."""
    lessons_dir = tmp_path / "lessons" / "tools"
    lessons_dir.mkdir(parents=True)
    (lessons_dir / "nested.md").write_text(
        "---\nstatus: [active]\nmatch:\n  keywords:\n  - shell: command\n"
        "  - [a, b]\n  - {c: d, e: f}\n  - error:\n  - plain\n---\n# Nested\n"
    )

    lesson = scan_lessons(tmp_path)[0]

    assert lesson["status"] == "active"
    assert lesson["all_keywords"] == ["shell: command", "plain"]
