"""``gptodo add`` never overwrites an existing task and always yields a usable id."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import frontmatter
import pytest
from click.testing import CliRunner

import gptodo.cli as gptodo_cli
from gptodo.cli import cli
from gptodo.lib import generate_task_filename


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.delenv("GPTODO_AGENT_NAME", raising=False)
    return tmp_path


class _FrozenDatetime(datetime):
    """Every call lands in the same second, like fast repeated invocations."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return cls(2026, 11, 24, 8, 38, 32, tzinfo=tz)


def test_same_title_in_same_second_never_overwrites(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gptodo_cli, "datetime", _FrozenDatetime)
    runner = CliRunner()
    for priority in ("low", "medium", "high"):
        result = runner.invoke(cli, ["add", "--priority", priority, "Same title"], input="")
        assert result.exit_code == 0, result.output

    files = sorted((workspace / "tasks").glob("*.md"))
    assert len(files) == 3, [f.name for f in files]
    priorities = sorted(frontmatter.load(f).metadata["priority"] for f in files)
    assert priorities == ["high", "low", "medium"]


@pytest.mark.parametrize("title", ["日本語のタスク", "!!!", "+++"])
def test_title_without_ascii_alnum_gets_usable_id(workspace: Path, title: str) -> None:
    runner = CliRunner()
    ids = []
    for _ in range(2):
        result = runner.invoke(cli, ["add", title], input="")
        assert result.exit_code == 0, result.output
        ids.append(result.stdout.strip().splitlines()[-1])

    assert len(set(ids)) == 2, ids
    for task_id in ids:
        assert task_id and not task_id.startswith(("-", ".")), task_id
        assert (workspace / "tasks" / f"{task_id}.md").exists()
        shown = runner.invoke(cli, ["show", task_id])
        assert shown.exit_code == 0, shown.output
        assert title in shown.output


ACCENTED = [
    ("Köp mjölk åt Åsa", "kop-mjolk-at-asa"),
    ("Ko\u0308p mjo\u0308lk", "kop-mjolk"),  # accents as separate characters, as macOS writes them
    ("Smørrebrød på Straße in Łódź", "smorrebrod-pa-strasse-in-lodz"),
    ("İstanbul ışık", "istanbul-isik"),
    ("Ħamrun, Ŧávgŋa", "hamrun-tavgnga"),
]


@pytest.mark.parametrize(("title", "slug"), ACCENTED)
def test_accented_letters_keep_their_base_letter(workspace: Path, title: str, slug: str) -> None:
    result = CliRunner().invoke(cli, ["add", title], input="")

    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines()[-1] == slug
    # The heading keeps the title as typed.
    assert f"# {title}" in (workspace / "tasks" / f"{slug}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(("title", "slug"), ACCENTED)
def test_import_names_accented_titles_like_add(title: str, slug: str) -> None:
    assert generate_task_filename(title, 12, "github") == f"{slug}-12.md"


def test_id_of_an_accented_title_stays_within_the_limit(workspace: Path) -> None:
    result = CliRunner().invoke(cli, ["add", "ß" * 60], input="")

    assert result.stdout.strip().splitlines()[-1] == "s" * 50


@pytest.mark.parametrize("task_id", ["kop-mjolk", "k-p-mj-lk"])  # today's id, and an older one
def test_an_accented_title_leads_to_its_task(workspace: Path, task_id: str) -> None:
    task = "---\nstate: todo\ncreated: 2026-12-01\n---\n\n# Köp mjölk\n"
    (workspace / "tasks" / f"{task_id}.md").write_text(task, encoding="utf-8")

    result = CliRunner().invoke(cli, ["show", "Köp mjölk"])

    assert result.exit_code == 1
    assert f"did you mean {task_id}?" in " ".join(result.output.split())
