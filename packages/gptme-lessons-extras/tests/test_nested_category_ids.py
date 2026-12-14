"""Nested category lesson_ids encode `/` as `%2F`; adopt/import must decode it.

Export (gptme-contrib#2438) writes ids like `alice-tools%2Fshell-quoting`.
Without a matching decode, adopt/import created a literal `tools%2Fshell/`
directory and missed an existing `tools/shell/quoting.md`.
"""

import importlib
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from gptme_lessons_extras import adopt, review
from gptme_lessons_extras.adopt import adopt_lesson
from gptme_lessons_extras.export import export_all_lessons
from gptme_lessons_extras.network_schema import (
    decode_lesson_category,
    encode_lesson_category,
    local_path_from_lesson_id,
    split_lesson_id,
)
from gptme_lessons_extras.review import compare_with_local

LESSON = "---\nmatch:\n  keywords: [quoting]\n---\n# Shell quoting\n\nBody.\n"

NETWORK_NESTED = """\
---
match:
  keywords: [quoting]
network:
  lesson_id: alice-tools%2Fshell-quoting
  agent_origin: alice
  created: "2026-01-01T00:00:00"
  updated: "2026-01-01T00:00:00"
  confidence: 0.9
  adoption_count: 0
  schema_version: "1.0"
---

# Shell quoting

Body.
"""


def _import_mod():
    return importlib.import_module("gptme_lessons_extras.import")


def test_encode_decode_round_trip_keeps_nested_dashed_and_literal_percent():
    cases = (
        "tools/shell",
        "tools-shell",
        "tools%2Fshell",
        "a/b/c",
        "workflow",
        "100%",
    )
    for category in cases:
        assert decode_lesson_category(encode_lesson_category(category)) == category
    assert encode_lesson_category("tools/shell") == "tools%2Fshell"
    assert encode_lesson_category("tools%2Fshell") == "tools%252Fshell"


def test_decode_accepts_lowercase_percent_2f():
    assert decode_lesson_category("tools%2fshell") == "tools/shell"


def test_split_lesson_id_decodes_nested_category():
    assert split_lesson_id("alice-tools%2Fshell-quoting") == (
        "alice",
        "tools/shell",
        "quoting",
    )
    assert split_lesson_id("alice-tools%252Fshell-quoting") == (
        "alice",
        "tools%2Fshell",
        "quoting",
    )
    assert split_lesson_id("alice-git-commit") == ("alice", "git", "commit")
    assert split_lesson_id("not-enough") is None


def test_local_path_from_lesson_id_nests_decoded_category(tmp_path: Path):
    lessons = tmp_path / "lessons"
    path = local_path_from_lesson_id("alice-tools%2Fshell-quoting", lessons)
    assert path == lessons / "tools" / "shell" / "quoting.md"


def test_encoded_absolute_category_is_not_relative_to_lessons(tmp_path: Path):
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    path = local_path_from_lesson_id("evil-%2Fetc-passwd", lessons)
    assert path is not None
    assert not path.resolve().is_relative_to(lessons.resolve())


def test_adopt_round_trip_writes_nested_category(tmp_path: Path):
    src = tmp_path / "alice-lessons"
    (src / "tools" / "shell").mkdir(parents=True)
    (src / "tools" / "shell" / "quoting.md").write_text(LESSON)
    network = tmp_path / "network"
    export_all_lessons(src, network / "alice", agent_origin="alice", force=True)

    rel = Path("alice/tools/shell/quoting.md")
    meta = yaml.safe_load((network / rel).read_text().split("---\n")[1])
    meta["_file"] = str(rel)
    assert meta["network"]["lesson_id"] == "alice-tools%2Fshell-quoting"

    local = tmp_path / "bob" / "lessons"
    local.mkdir(parents=True)
    ok, msg = adopt_lesson(meta, network, local)
    assert ok, msg
    adopted = local / "tools" / "shell" / "quoting.md"
    assert adopted.is_file()
    assert not (local / "tools%2Fshell").exists()
    assert str(adopted) in msg


def test_nested_export_is_discovered_and_adopted_by_cli(tmp_path: Path):
    src = tmp_path / "alice-lessons"
    lesson = src / "tools" / "shell" / "quoting.md"
    lesson.parent.mkdir(parents=True)
    lesson.write_text(LESSON)
    network = tmp_path / "network"
    export_all_lessons(src, network / "alice", agent_origin="alice", force=True)

    candidates = review.list_network_lessons(network, "bob")
    assert len(candidates) == 1
    assert candidates[0]["_category"] == "tools/shell"
    assert candidates[0]["_file"] == "alice/tools/shell/quoting.md"
    assert review.list_network_lessons(network, "alice") == []

    local = tmp_path / "bob" / "lessons"
    local.mkdir(parents=True)
    recommendations = review.recommend_lessons(candidates, local)
    assert len(recommendations) == 1
    result = subprocess.run(
        [
            sys.executable,
            str(Path(adopt.__file__)),
            "--agent",
            "bob",
            "--network-dir",
            str(network),
            "--lessons-dir",
            str(local),
            "adopt",
            "alice-tools%2Fshell-quoting",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (local / "tools" / "shell" / "quoting.md").is_file()


@pytest.mark.parametrize(
    "category", ["tools-shell", "tools/shell-scripts", "tools%2Dshell"]
)
def test_export_dashed_category_round_trip_does_not_overwrite_unrelated(
    tmp_path: Path, category: str
):
    src = tmp_path / "alice-lessons"
    source = src / category / "quoting.md"
    source.parent.mkdir(parents=True)
    source.write_text(LESSON)
    network = tmp_path / "network"
    export_all_lessons(src, network / "alice", agent_origin="alice", force=True)
    [meta] = review.list_network_lessons(network, "bob")
    lesson_id = meta["network"]["lesson_id"]
    assert split_lesson_id(lesson_id) == ("alice", category, "quoting")

    local = tmp_path / "bob" / "lessons"
    unrelated = local / "tools" / "shell-quoting.md"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("Unrelated local lesson")
    ok, msg = adopt_lesson(meta, network, local, force=True)
    assert ok, msg
    assert (local / category / "quoting.md").is_file()
    assert unrelated.read_text() == "Unrelated local lesson"
    assert compare_with_local(meta, local)["exists_locally"]
    compatible, reason = _import_mod().check_compatibility(
        meta["network"], local, network / meta["_file"]
    )
    assert not compatible
    assert str(local / category / "quoting.md") in reason

    imported = tmp_path / "imported" / "lessons"
    imported.mkdir(parents=True)
    assert _import_mod().adopt_network_lesson(network / meta["_file"], imported)
    assert (imported / category / "quoting.md").is_file()


def test_adopt_keeps_literal_percent_2f_category_apart(tmp_path: Path):
    src = tmp_path / "alice-lessons"
    (src / "tools%2Fshell").mkdir(parents=True)
    (src / "tools%2Fshell" / "quoting.md").write_text(LESSON)
    network = tmp_path / "network"
    export_all_lessons(src, network / "alice", agent_origin="alice", force=True)

    rel = Path("alice/tools%2Fshell/quoting.md")
    meta = yaml.safe_load((network / rel).read_text().split("---\n")[1])
    meta["_file"] = str(rel)
    assert meta["network"]["lesson_id"] == "alice-tools%252Fshell-quoting"

    local = tmp_path / "bob" / "lessons"
    local.mkdir(parents=True)
    ok, msg = adopt_lesson(meta, network, local)
    assert ok, msg
    assert (local / "tools%2Fshell" / "quoting.md").is_file()
    assert not (local / "tools" / "shell" / "quoting.md").exists()


def test_import_already_exists_finds_decoded_nested_path(tmp_path: Path):
    imp = _import_mod()
    local = tmp_path / "lessons"
    existing = local / "tools" / "shell" / "quoting.md"
    existing.parent.mkdir(parents=True)
    existing.write_text(LESSON)

    compatible, reason = imp.check_compatibility(
        {
            "lesson_id": "alice-tools%2Fshell-quoting",
            "agent_origin": "alice",
            "schema_version": "1.0",
        },
        local,
        tmp_path / "quoting.md",
    )
    assert not compatible
    assert str(existing) in reason


def test_import_adopt_writes_nested_category(tmp_path: Path):
    imp = _import_mod()
    network_file = tmp_path / "network" / "alice" / "tools" / "shell" / "quoting.md"
    network_file.parent.mkdir(parents=True)
    network_file.write_text(NETWORK_NESTED)
    local = tmp_path / "lessons"
    local.mkdir()

    assert imp.adopt_network_lesson(network_file, local)
    assert (local / "tools" / "shell" / "quoting.md").is_file()
    assert not (local / "tools%2Fshell").exists()


def test_review_compare_finds_decoded_nested_path(tmp_path: Path):
    local = tmp_path / "lessons"
    existing = local / "tools" / "shell" / "quoting.md"
    existing.parent.mkdir(parents=True)
    existing.write_text(LESSON)

    result = compare_with_local(
        {
            "network": {"lesson_id": "alice-tools%2Fshell-quoting"},
            "_file": "alice/tools/shell/quoting.md",
        },
        local,
    )
    assert result["exists_locally"]
    assert result["local_path"] == str(existing)
    assert result["recommendation"] == "review"
