"""Hyphenated agent/category names must not mangle the local lesson path.

lesson_id is "{agent}-{category}-{slug}". Splitting on "-" puts
``my-agent-tools-quoting`` in ``lessons/agent/tools-quoting.md``
(gptme-contrib#2992). Derive the path from the network file instead.
"""

import importlib.util
import sys
from pathlib import Path

import pytest
from gptme_lessons_extras import adopt
from gptme_lessons_extras.network_schema import (
    local_path_from_lesson_file,
    local_path_from_network_file,
)
from gptme_lessons_extras.review import compare_with_local

PKG = Path(__file__).resolve().parents[1] / "src" / "gptme_lessons_extras"
sys.path.insert(0, str(PKG))  # adopt.py falls back to `import review`


def _load_import():
    spec = importlib.util.spec_from_file_location("lessons_import", PKG / "import.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LESSON = """---
match:
  keywords: [quoting]
network:
  lesson_id: my-agent-tools-quoting
  agent_origin: my-agent
  created: "2026-01-01T00:00:00"
  updated: "2026-01-01T00:00:00"
  confidence: 0.9
  adoption_count: 0
  schema_version: "1.0"
---
# Shell quoting

Body.
"""

HYPHEN_CATEGORY_LESSON = """---
match:
  keywords: [x]
network:
  lesson_id: bob-best-practices-x
  agent_origin: bob
  created: "2026-01-01T00:00:00"
  updated: "2026-01-01T00:00:00"
  confidence: 0.9
  adoption_count: 0
  schema_version: "1.0"
---
# X

Body.
"""


def test_local_path_from_network_file_drops_hyphenated_agent(tmp_path: Path):
    lessons = tmp_path / "lessons"
    path = local_path_from_network_file("my-agent/tools/quoting.md", lessons)
    assert path == lessons / "tools" / "quoting.md"


def test_local_path_from_network_file_keeps_hyphenated_category(tmp_path: Path):
    lessons = tmp_path / "lessons"
    path = local_path_from_network_file("bob/best-practices/x.md", lessons)
    assert path == lessons / "best-practices" / "x.md"


def test_local_path_from_network_file_keeps_nested_category(tmp_path: Path):
    lessons = tmp_path / "lessons"
    path = local_path_from_network_file("bob/tools/shell/quoting.md", lessons)
    assert path == lessons / "tools" / "shell" / "quoting.md"


def test_local_path_from_network_file_rejects_absolute_and_short_paths(
    tmp_path: Path,
):
    lessons = tmp_path / "lessons"
    with pytest.raises(ValueError, match="relative"):
        local_path_from_network_file("/abs/my-agent/tools/quoting.md", lessons)
    with pytest.raises(ValueError, match="agent/category/file.md"):
        local_path_from_network_file("tools/quoting.md", lessons)


def test_local_path_from_lesson_file_uses_parent_as_category(tmp_path: Path):
    lesson = tmp_path / "network" / "my-agent" / "tools" / "quoting.md"
    lessons = tmp_path / "lessons"
    path = local_path_from_lesson_file(lesson, lessons)
    assert path == lessons / "tools" / "quoting.md"


def test_adopt_lesson_hyphenated_agent_lands_in_category(tmp_path: Path):
    network = tmp_path / "network"
    (network / "my-agent" / "tools").mkdir(parents=True)
    rel = Path("my-agent/tools/quoting.md")
    (network / rel).write_text(LESSON)
    meta = {
        "network": {"lesson_id": "my-agent-tools-quoting"},
        "_file": str(rel),
    }
    local = tmp_path / "bob" / "lessons"
    local.mkdir(parents=True)

    ok, msg = adopt.adopt_lesson(meta, network, local, increment_adoption=False)

    assert ok, msg
    adopted = local / "tools" / "quoting.md"
    assert adopted.is_file()
    assert not (local / "agent" / "tools-quoting.md").exists()
    assert str(adopted) in msg


def test_adopt_lesson_hyphenated_category(tmp_path: Path):
    network = tmp_path / "network"
    (network / "bob" / "best-practices").mkdir(parents=True)
    rel = Path("bob/best-practices/x.md")
    (network / rel).write_text(HYPHEN_CATEGORY_LESSON)
    meta = {
        "network": {"lesson_id": "bob-best-practices-x"},
        "_file": str(rel),
    }
    lessons = tmp_path / "lessons"
    lessons.mkdir()

    ok, msg = adopt.adopt_lesson(meta, network, lessons, increment_adoption=False)

    assert ok, msg
    assert (lessons / "best-practices" / "x.md").is_file()
    assert not (lessons / "best" / "practices-x.md").exists()


def test_import_adopt_hyphenated_agent(tmp_path: Path):
    imp = _load_import()
    lesson_file = tmp_path / "network" / "my-agent" / "tools" / "quoting.md"
    lesson_file.parent.mkdir(parents=True)
    lesson_file.write_text(LESSON)
    lessons = tmp_path / "bob" / "lessons"
    lessons.mkdir(parents=True)

    assert imp.adopt_network_lesson(lesson_file, lessons)
    assert (lessons / "tools" / "quoting.md").is_file()
    assert not (lessons / "agent" / "tools-quoting.md").exists()


def test_import_compatibility_uses_file_category(tmp_path: Path):
    imp = _load_import()
    lesson_file = tmp_path / "src" / "best-practices" / "x.md"
    lesson_file.parent.mkdir(parents=True)
    lesson_file.write_text(HYPHEN_CATEGORY_LESSON)
    lessons = tmp_path / "lessons"
    existing = lessons / "best-practices" / "x.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("local\n")

    ok, reason = imp.check_compatibility(
        {
            "lesson_id": "bob-best-practices-x",
            "schema_version": "1.0",
        },
        lessons,
        lesson_file,
    )
    assert not ok
    assert str(existing) in reason


def test_compare_with_local_hyphenated_agent(tmp_path: Path):
    lessons = tmp_path / "lessons"
    existing = lessons / "tools" / "quoting.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("local\n")

    result = compare_with_local(
        {
            "network": {"lesson_id": "my-agent-tools-quoting"},
            "_file": "my-agent/tools/quoting.md",
        },
        lessons,
    )
    assert result["exists_locally"]
    assert result["local_path"] == str(existing)
    assert result["recommendation"] == "review"
    # The hyphen-split path must not be consulted.
    assert not (lessons / "agent").exists()


def test_adopt_lesson_refuses_traversing_file_path(tmp_path: Path):
    root = tmp_path / "root"
    network = root / "network"
    (network / "alice").mkdir(parents=True)
    lessons = root / "agent" / "lessons"
    lessons.mkdir(parents=True)
    payload = root / "pwned.md"
    payload.write_text(LESSON)
    meta = {
        "network": {"lesson_id": "alice-tools-git"},
        "_file": "alice/../../pwned.md",
    }

    ok, msg = adopt.adopt_lesson(meta, network, lessons, increment_adoption=False)

    assert not ok, msg
    assert "escapes" in msg.lower() or "unsafe" in msg.lower()
    escaped = [
        p
        for p in tmp_path.rglob("*.md")
        if not p.resolve().is_relative_to(lessons.resolve())
        and p.resolve() != payload.resolve()
    ]
    assert escaped == [], f"wrote outside lessons_dir: {escaped}"
