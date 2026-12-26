"""What the owner of a new agent sees: found by following the README with a fresh one."""

import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_dashboard.cli import main
from gptme_dashboard.generate import generate, generate_json, scan_journals, scan_plugins
from gptme_dashboard.skipped_tasks import scan_skipped_tasks


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _task(path: Path, title: str = "Good") -> None:
    _write(path, f"---\nstate: active\n---\n# {title}\n")


def test_task_files_that_are_left_out_are_named(tmp_path: Path, capsys) -> None:
    tasks = tmp_path / "tasks"
    _task(tasks / "good.md")
    _write(tasks / "README.md", "# About tasks\n")
    _write(tasks / "broken.md", "---\nstate: active\npriority: : high\n---\n# Broken\n")
    _write(tasks / "note.md", "# Just a note\n")
    _write(tasks / "empty.md", "---\n---\n# Empty\n")
    _write(tasks / "unclosed.md", "---\nstate: active\n# Unclosed\n")
    generate(tmp_path, tmp_path / "_site")

    err = capsys.readouterr().err
    assert "Not shown: tasks/broken.md (frontmatter is not valid YAML, line 3)" in err
    assert "Not shown: tasks/note.md (no frontmatter)" in err
    assert "Not shown: tasks/empty.md (empty frontmatter)" in err
    assert "Not shown: tasks/unclosed.md (frontmatter is not closed with ---)" in err
    assert err.count("Not shown") == 4
    page = (tmp_path / "_site/index.html").read_text(encoding="utf-8")
    assert "<code>tasks/broken.md</code> (frontmatter is not valid YAML, line 3)" in page


@pytest.mark.parametrize("other", [None, "---\nstate: done\n---\n# Finished\n"])
def test_the_only_open_task_is_broken(tmp_path: Path, other: str | None) -> None:
    _write(tmp_path / "tasks/broken.md", "---\npriority: : high\n---\n# Broken\n")
    if other:
        _write(tmp_path / "tasks/finished.md", other)
    generate(tmp_path, tmp_path / "_site")
    page = (tmp_path / "_site/index.html").read_text(encoding="utf-8")
    assert "<code>tasks/broken.md</code>" in page
    assert page.count('<section id="tasks">') == 1
    assert '<a href="#tasks">' in page
    if other:  # the finished task exists: say so and link to it
        assert '<span class="count-badge">(0 of 1)</span>' in page
        assert "Browse all 1 tasks" in page


def test_a_file_only_gptodo_refuses_is_not_called_malformed(tmp_path: Path) -> None:
    _task(tmp_path / "good.md")
    skipped = scan_skipped_tasks([("", tmp_path)], [])
    assert skipped == [{"name": "tasks/good.md", "reason": "could not be loaded"}]


def test_nothing_is_said_when_every_task_is_shown(tmp_path: Path, capsys) -> None:
    _task(tmp_path / "tasks/good.md")
    generate(tmp_path, tmp_path / "_site")
    assert "Not shown" not in capsys.readouterr().err
    assert "Not shown" not in (tmp_path / "_site/index.html").read_text(encoding="utf-8")


def test_skipped_tasks_of_a_named_store(tmp_path: Path, monkeypatch, capsys) -> None:
    _task(tmp_path / "work/same.md")
    _write(tmp_path / "home/same.md", "no frontmatter here\n")
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={tmp_path}/work:home={tmp_path}/home")
    generate(tmp_path, tmp_path / "_site", task_stores_from_env=True)
    err = capsys.readouterr().err
    assert err.count("Not shown") == 1
    assert "Not shown: home:same.md (no frontmatter)" in err


@pytest.mark.parametrize("name", ["2026-12-25/session.md", "2026-12-25.md"])
def test_journal_preview_is_plain_text(tmp_path: Path, name: str) -> None:
    _write(tmp_path / "journal" / name, "# Session\n\n**Outcome**: fixed [it](x.md)\n\nMore.\n")
    assert scan_journals(tmp_path)[0]["preview"] == "Outcome: fixed it"


def test_plugin_description_is_not_cut_at_the_line_end(tmp_path: Path) -> None:
    _write(
        tmp_path / "plugins/a/README.md", "# a\n\nSearches your notes and\nshows them.\n\nMore.\n"
    )
    assert scan_plugins(tmp_path)[0]["description"] == "Searches your notes and shows them."


@pytest.mark.parametrize(
    "features",
    [
        "- Searches notes and\n  shows them.\n",
        "* Searches notes and\nshows them.\n",  # lazy continuation
        "-\nSearches notes.\n",
        "```yaml\n- uses: x\n  with: y\n```\n",  # the closing fence stays
        "~~~\n- uses: x\n~~~\n",
    ],
)
def test_plugin_description_skips_a_whole_list_item(tmp_path: Path, features: str) -> None:
    _write(tmp_path / "plugins/a/README.md", f"# a\n\n{features}\nReal description.\n")
    assert scan_plugins(tmp_path)[0]["description"] == "Real description."


def test_an_impossible_date_is_not_called_malformed_yaml(tmp_path: Path) -> None:
    _write(tmp_path / "late.md", "---\nstate: active\ncreated: 2026-02-30\n---\n# Late\n")
    (skipped,) = scan_skipped_tasks([("", tmp_path)], [])
    assert skipped["reason"].startswith("frontmatter has an impossible value (day ")


def test_the_json_dump_names_skipped_files_too(tmp_path: Path, capsys) -> None:
    _write(tmp_path / "tasks/note.md", "# Just a note\n")
    generate_json(tmp_path)
    assert capsys.readouterr().err.count("Not shown: tasks/note.md (no frontmatter)") == 1


def _package(root: Path, name: str) -> None:
    _write(root / f"packages/{name}/pyproject.toml", f'[project]\nname = "{name}"\nversion = "1"\n')


def test_shared_packages_are_folded_and_own_ones_are_not(tmp_path: Path) -> None:
    _write(tmp_path / ".gitmodules", '[submodule "shared"]\n\tpath = shared\n\turl = ../shared\n')
    _write(tmp_path / "shared/.git", "gitdir: elsewhere\n")
    _package(tmp_path / "shared", "library")
    generate(tmp_path, tmp_path / "_site")
    page = (tmp_path / "_site/index.html").read_text(encoding="utf-8")
    assert "<summary>All from shared</summary>" in page

    _package(tmp_path, "mine")
    generate(tmp_path, tmp_path / "_site")
    page = (tmp_path / "_site/index.html").read_text(encoding="utf-8")
    assert "<summary>All from" not in page


def test_serve_without_flask_names_a_command_that_exists(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "flask", None)
    result = CliRunner().invoke(main, ["serve", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "uv tool install --force 'gptme-dashboard[serve] @ git+https://" in result.output
    assert "Traceback" not in result.output
