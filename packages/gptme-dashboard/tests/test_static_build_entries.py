"""The static build keeps going on odd tasks, lists shared items once, and links to every page."""

import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

import gptme_dashboard
import pytest
from gptme_dashboard.generate import (
    _task_to_dict,
    collect_workspace_data,
    generate,
    generate_atom_feed,
    generate_sitemap,
    github_blob_url,
    github_tree_url,
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("field", ["priority: 1", "state: 1", "assigned_to: [bob, alice]"])
def test_one_odd_task_does_not_stop_the_build(tmp_path: Path, field: str):
    pytest.importorskip("gptodo")
    write(tmp_path / "tasks" / "a.md", f"---\n{field}\n---\n# Odd one\n")
    write(tmp_path / "tasks" / "b.md", "---\nstate: active\n---\n# Plain one\n")
    generate(tmp_path, tmp_path / "_site")
    index = (tmp_path / "_site" / "tasks" / "index.html").read_text(encoding="utf-8")
    assert "Odd one" in index
    assert "Plain one" in index


def test_several_assignees_read_the_same_with_and_without_gptodo(tmp_path: Path):
    pytest.importorskip("gptodo")
    task = tmp_path / "tasks" / "a.md"
    write(task, "---\nstate: active\nassigned_to: [bob, alice]\n---\n# A\n")
    without_gptodo = _task_to_dict(task)
    assert without_gptodo is not None
    assert without_gptodo["assigned_to"] == "bob, alice"
    assert collect_workspace_data(tmp_path)["tasks"][0]["assigned_to"] == "bob, alice"


def test_a_shared_task_is_offered_under_each_assignee(tmp_path: Path):
    write(tmp_path / "tasks" / "a.md", "---\nstate: active\nassigned_to: [bob, alice]\n---\n# A\n")
    write(tmp_path / "tasks" / "b.md", "---\nstate: active\nassigned_to: bob\n---\n# B\n")
    generate(tmp_path, tmp_path / "_site")
    page = (tmp_path / "_site" / "tasks" / "index.html").read_text(encoding="utf-8")
    select = page.split('id="tf-assignee"')[1].split("</select>")[0]
    assert re.findall(r'<option value="([^"]+)"', select) == ["alice", "bob"]
    assert 'data-assignee="bob, alice"' in page


@pytest.mark.parametrize(
    ("kind", "item", "file", "linked"),
    [
        ("lessons", "lessons/tools/a.md", "lessons/tools/a.md", "lessons/tools/a.md"),
        # The skill scan doesn't enter linked directories, only linked files.
        ("skills", "skills/a", "skills/a/SKILL.md", "skills/a/SKILL.md"),
        ("packages", "packages/a", "packages/a/README.md", "packages/a"),
        ("plugins", "plugins/a", "plugins/a/README.md", "plugins/a"),
    ],
)
def test_item_symlinked_from_a_submodule_is_listed_once(
    tmp_path: Path, kind: str, item: str, file: str, linked: str
):
    write(tmp_path / ".gitmodules", '[submodule "contrib"]\npath = contrib\nurl = x\n')
    write(tmp_path / "contrib" / file, "---\nname: a\n---\n# Shared\n")
    link = tmp_path / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "contrib" / linked)
    # Same relative path but not linked: two different items, both stay.
    write(tmp_path / "contrib" / file.replace("/a", "/c"), "---\nname: c\n---\n# Theirs\n")
    write(tmp_path / file.replace("/a", "/c"), "---\nname: c\n---\n# Ours\n")

    paths = [(e["path"], e.get("source", "")) for e in collect_workspace_data(tmp_path)[kind]]

    shown = item.removeprefix("lessons/")
    assert [p for p in paths if p[0] == shown] == [(shown, "")]
    own_and_theirs = shown.replace("/a", "/c")
    assert sorted(p for p in paths if p[0] == own_and_theirs) == [
        (own_and_theirs, ""),
        (own_and_theirs, "contrib"),
    ]


def test_linked_package_links_to_its_source_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    write(tmp_path / ".gitmodules", '[submodule "contrib"]\npath = contrib\nurl = x\n')
    write(tmp_path / "contrib" / "packages" / "a" / "README.md", "# Shared\n")
    write(tmp_path / "packages" / "own" / "README.md", "# Own\n")
    (tmp_path / "packages" / "a").symlink_to(tmp_path / "contrib" / "packages" / "a")
    monkeypatch.setattr(
        "gptme_dashboard.generate.detect_github_url", lambda path: f"https://gh/o/{path.name}"
    )

    urls = {p["name"]: p["gh_url"] for p in collect_workspace_data(tmp_path)["packages"]}

    assert urls == {
        "a": "https://gh/o/contrib/tree/HEAD/packages/a",
        "own": f"https://gh/o/{tmp_path.name}/tree/HEAD/packages/own",
    }


ODD = "fix-#99 50%?"


@pytest.fixture
def odd_names(tmp_path: Path) -> Path:
    write(tmp_path / "tasks" / f"{ODD}.md", "---\nstate: active\n---\n# Fix\n")
    write(
        tmp_path / "journal" / "2026-12-27" / f"{ODD}.md",
        "# Day\n\nSee [the task](../../tasks/fix-%2399%2050%25%3F.md#why).\n",
    )
    return tmp_path


def test_every_link_to_an_oddly_named_page_finds_it(odd_names: Path):
    site = odd_names / "_site"
    generate(odd_names, site)
    checked = 0
    for page in site.rglob("*.html"):
        for link in re.findall(r'href="([^"]*fix-[^"]*)"', page.read_text(encoding="utf-8")):
            checked += 1
            assert (page.parent / unquote(urlsplit(link).path)).is_file(), f"{page}: {link}"
    # index -> task and journal, task index -> task, journal -> task
    assert checked >= 4


def test_sitemap_and_feed_urls_are_quoted(odd_names: Path):
    data = collect_workspace_data(odd_names)
    page = "https://x.test/journal/2026-12-27/fix-%2399%2050%25%3F.html"
    assert f"<loc>{page}</loc>" in generate_sitemap(data, "https://x.test/")
    assert f'<link href="{page}"/>' in generate_atom_feed(data, "https://x.test/", "Bob")


def test_core_file_source_link_is_quoted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    write(tmp_path / "gptme.toml", '[prompt]\nfiles = ["notes/#1.md"]\n')
    write(tmp_path / "notes" / "#1.md", "# Note\n")
    monkeypatch.setattr("gptme_dashboard.generate.detect_github_url", lambda path: "https://gh/o/r")
    generate(tmp_path, tmp_path / "_site")
    index = (tmp_path / "_site" / "index.html").read_text(encoding="utf-8")
    assert 'href="https://gh/o/r/blob/HEAD/notes/%231.md"' in index


def test_github_source_links_are_quoted():
    assert github_blob_url("https://gh/o/r", "a#1.md", "tasks") == (
        "https://gh/o/r/blob/HEAD/tasks/a%231.md"
    )
    assert github_tree_url("https://gh/o/r", "skills/c#") == "https://gh/o/r/tree/HEAD/skills/c%23"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize(
    ("path", "href"),
    [
        ("/tasks/fix-#99 50%?.html", "/tasks/fix-%2399 50%25%3F.html"),
        ("tasks/work:deploy.html", "tasks/work%3Adeploy.html"),
        ("tasks/plain.html", "tasks/plain.html"),
        ("//evil.test/x", "#"),
        ("javascript:alert(1)", "javascript%3Aalert(1)"),
    ],
)
def test_search_result_links_are_quoted(path: str, href: str):
    page = Path(gptme_dashboard.__file__).parent / "templates" / "index.html"
    text = page.read_text(encoding="utf-8")
    safe_url = re.search(r"^function safeUrl.*$", text, re.M)
    line = re.search(r"const url = safeUrl\(.*;", text)
    assert safe_url and line
    script = (
        f"{safe_url.group(0)}\nconst r = {{url: process.argv[1]}}; {line.group(0)} console.log(url)"
    )
    shown = subprocess.run(
        [shutil.which("node") or "node", "-e", script, path],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert shown == href
