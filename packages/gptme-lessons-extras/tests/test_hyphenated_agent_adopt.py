"""Hyphenated agent/category names must not mangle the local lesson path.

lesson_id is "{agent}-{category}-{slug}". Splitting on "-" puts
``my-agent-tools-quoting`` in ``lessons/agent/tools-quoting.md``
(gptme-contrib#2992). Derive the path from the network file instead.
"""

import importlib.util
from pathlib import Path

import pytest
from gptme_lessons_extras import adopt
from gptme_lessons_extras.network_schema import (
    local_path_from_lesson_file,
    local_path_from_network_file,
)
from gptme_lessons_extras.review import compare_with_local

PKG = Path(__file__).resolve().parents[1] / "src" / "gptme_lessons_extras"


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


def test_local_path_from_lesson_file_uses_metadata_category(tmp_path: Path):
    lesson = tmp_path / "network" / "my-agent" / "tools" / "quoting.md"
    lessons = tmp_path / "lessons"
    path = local_path_from_lesson_file(
        lesson,
        lessons,
        {"lesson_id": "my-agent-tools-quoting", "agent_origin": "my-agent"},
    )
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


def test_import_compatibility_uses_metadata_category(tmp_path: Path):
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
            "agent_origin": "bob",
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


@pytest.mark.parametrize("relative", [True, False])
def test_single_import_uses_metadata_not_download_directory(
    tmp_path, monkeypatch, relative
):
    imp = _load_import()
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    lesson_file = downloads / "quoting.md"
    lesson_file.write_text(LESSON)
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    monkeypatch.chdir(downloads)
    source = Path("quoting.md") if relative else lesson_file

    assert imp.adopt_network_lesson(source, lessons)
    target = lessons / "tools" / "quoting.md"
    assert target.is_file()
    assert list(lessons.rglob("*.md")) == [target]
    result = imp.review_network_lesson(source, lessons)
    assert not result["compatible"]
    assert str(target) in result["compatibility_reason"]
    assert not imp.adopt_network_lesson(source, lessons)


def test_import_metadata_preserves_nested_hyphenated_category(tmp_path):
    imp = _load_import()
    source = tmp_path / "quoting.md"
    source.write_text(
        LESSON.replace(
            "my-agent-tools-quoting", "my-agent-tools%2Fshell-scripts-quoting"
        )
    )
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    assert imp.adopt_network_lesson(source, lessons)
    assert (lessons / "tools" / "shell-scripts" / "quoting.md").is_file()


@pytest.mark.parametrize("symlink", [False, True])
def test_adopt_refuses_source_outside_network(tmp_path, symlink):
    network = tmp_path / "network"
    network.mkdir()
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key.md").write_text(LESSON)
    if symlink:
        (network / "alice").symlink_to(tmp_path, target_is_directory=True)
        network_file = "alice/secret/key.md"
    else:
        network_file = "../secret/key.md"
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    ok, msg = adopt.adopt_lesson(
        {"network": {"lesson_id": "alice-secret-key"}, "_file": network_file},
        network,
        lessons,
        increment_adoption=False,
    )
    assert not ok, msg
    assert list(lessons.rglob("*.md")) == []


@pytest.mark.parametrize(
    "category", ["best-practices", "tools%252Fshell", "tools%2Fshell-scripts"]
)
def test_import_category_is_disambiguated_from_dashed_slug(tmp_path, category):
    path = local_path_from_lesson_file(
        tmp_path / "Downloads" / "shell-quoting.md",
        tmp_path / "lessons",
        {"agent_origin": "my-agent", "lesson_id": f"my-agent-{category}-shell-quoting"},
    )
    decoded = category.replace("%2F", "/").replace("%25", "%")
    assert path == tmp_path / "lessons" / decoded / "shell-quoting.md"


@pytest.mark.parametrize(
    "lesson_id",
    [
        "my-agent-quoting",
        "other-tools-quoting",
        "my-agent-tools-renamed",
        "my-agent-..%2Fsecret-quoting",
        "my-agent-%2Ftmp-quoting",
    ],
)
def test_import_refuses_ambiguous_or_unsafe_metadata_even_with_force(
    tmp_path, lesson_id
):
    imp = _load_import()
    source = tmp_path / "quoting.md"
    source.write_text(LESSON.replace("my-agent-tools-quoting", lesson_id))
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    result = imp.review_network_lesson(source, lessons)
    assert not result["compatible"]
    assert not imp.adopt_network_lesson(source, lessons, force=True)
    assert list(lessons.rglob("*.md")) == []


def test_import_cli_bare_filename_checks_existing_metadata_destination(
    tmp_path, monkeypatch
):
    from click.testing import CliRunner

    imp = _load_import()
    monkeypatch.chdir(tmp_path)
    Path("quoting.md").write_text(LESSON, encoding="utf-8")
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    runner = CliRunner()
    args = ["--lesson", "quoting.md", "--lessons-dir", str(lessons)]
    result = runner.invoke(imp.main, [*args, "--adopt"])
    assert result.exit_code == 0, result.output
    target = lessons / "tools" / "quoting.md"
    assert target.exists()
    before = target.read_text()
    result = runner.invoke(imp.main, [*args, "--review"])
    assert result.exit_code == 1, result.output
    assert "already exists locally" in result.output
    result = runner.invoke(imp.main, [*args, "--adopt"])
    assert result.exit_code == 1, result.output
    assert target.read_text() == before


def test_import_downloaded_txt_creates_discoverable_markdown(tmp_path):
    imp = _load_import()
    source = tmp_path / "quoting.txt"
    source.write_text(LESSON)
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    assert imp.adopt_network_lesson(source, lessons)
    target = lessons / "tools" / "quoting.md"
    assert target.is_file()
    assert not (lessons / "tools" / "quoting.txt").exists()
    assert not imp.review_network_lesson(source, lessons)["compatible"]


def test_import_review_rejects_nul_category_without_aborting(tmp_path):
    imp = _load_import()
    source = tmp_path / "quoting.md"
    # YAML's quoted escape decodes to a NUL in the metadata string.
    source.write_text(
        LESSON.replace("my-agent-tools-quoting", '"my-agent-tools\\0-quoting"')
    )
    lessons = tmp_path / "lessons"
    lessons.mkdir()
    result = imp.review_network_lesson(source, lessons)
    assert not result["compatible"]
    assert not imp.adopt_network_lesson(source, lessons, force=True)
    assert list(lessons.rglob("*.md")) == []
