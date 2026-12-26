"""A shared forum can carry committed symlinks; none may lead out of it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli
from gptme_forum.forum import Forum, ForumPathError


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    forum = repo / "forum"
    (forum / "projects" / "p").mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.md").write_text("---\nauthor: x\n---\nsecret @bob\n")
    (forum / "projects" / "p" / "real.md").write_text("---\nauthor: a\n---\nhello\n")
    return repo, forum, outside


def _run(forum: Path, *args: str):
    # --forum-dir names the directory that holds forum/.
    return CliRunner().invoke(cli, ["--forum-dir", str(forum.parent), *args])


def _everything(forum: Path) -> str:
    calls = [
        ["post", "list"],
        ["post", "read", "p/leak"],
        ["post", "read", "p/real"],
        ["mentions", "--agent", "bob"],
        ["digest", "--agent", "bob"],
        ["msg", "list", "--all"],
    ]
    return "".join(_run(forum, *c).stdout for c in calls)


@pytest.mark.filterwarnings("ignore")
@pytest.mark.parametrize(
    "link", ["post", "comment", "comment_dir", "project", "projects", "forum"]
)
def test_reads_do_not_leave_the_forum(layout, link):
    repo, forum, outside = layout
    project = forum / "projects" / "p"
    if link == "post":
        (project / "leak.md").symlink_to(outside / "secret.md")
    elif link == "comment":
        (project / "real").mkdir()
        (project / "real" / "comment-01-x.md").symlink_to(outside / "secret.md")
    elif link == "comment_dir":
        (outside / "comment-01-x.md").write_text("secret @bob\n")
        (project / "real").symlink_to(outside)
    elif link == "project":
        (forum / "projects" / "q").symlink_to(outside)
    elif link == "projects":
        (outside / "q").mkdir()
        (outside / "q" / "s.md").write_text("secret @bob\n")
        (forum / "projects").rename(repo / "old")
        (forum / "projects").symlink_to(outside)
    else:
        (outside / "projects" / "q").mkdir(parents=True)
        (outside / "projects" / "q" / "s.md").write_text("secret @bob\n")
        forum.rename(repo / "old")
        forum.symlink_to(outside)
    output = _everything(forum)
    assert "secret" not in output
    if link in ("post", "comment", "comment_dir", "project"):
        assert "hello" in output  # the rest of the forum is still read


@pytest.mark.parametrize("folder", ["messages", "date", "file"])
def test_messages_do_not_leave_their_folder(layout, folder):
    repo, forum, outside = layout
    mail = "---\nfrom: x\nto: bob\nsubject: secret\n---\nb\n"
    (outside / "m.md").write_text(mail)
    if folder == "messages":
        (repo / "messages").symlink_to(outside)
    elif folder == "date":
        (repo / "messages").mkdir()
        (repo / "messages" / "2026-01-01").symlink_to(outside)
    else:
        (repo / "messages").mkdir()
        (repo / "messages" / "m.md").symlink_to(outside / "m.md")
    assert "secret" not in _run(forum, "msg", "list", "--all").stdout


def test_writes_do_not_leave_the_forum(layout):
    repo, forum, outside = layout
    before = sorted(outside.iterdir())
    (forum / "projects" / "q").symlink_to(outside)
    (forum / "projects" / "p" / "real").symlink_to(outside)
    (repo / "messages").symlink_to(outside)
    for args in (
        ["post", "create", "q", "t", "-b", "x", "-a", "bob"],
        ["comment", "add", "p/real", "x", "-a", "bob"],
        ["msg", "send", "alice", "s", "x", "-a", "bob"],
    ):
        result = _run(forum, *args)
        assert result.exit_code == 1 and "symlink" in result.output, args
    assert sorted(outside.iterdir()) == before


@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("method", ["unread_digest", "unread_mentions"])
def test_state_file_is_not_written_through_a_symlink(layout, parent, method):
    repo, forum, outside = layout
    victim = outside / "cursor.txt"
    victim.write_text("keep")
    if parent:
        (repo / "state").symlink_to(outside)
        state = repo / "state" / "cursor.txt"
    else:
        state = repo / "cursor.txt"
        state.symlink_to(victim)
    with pytest.raises(ForumPathError):
        getattr(Forum(forum), method)("bob", state_file=state)
    assert victim.read_text() == "keep"


def test_links_that_stay_inside_still_work(layout):
    _, forum, _ = layout
    (forum / "projects" / "alias").symlink_to(forum / "projects" / "p")
    result = _run(forum, "post", "read", "alias/real")
    assert result.exit_code == 0 and "hello" in result.output


@pytest.mark.filterwarnings("ignore")
def test_forum_linked_to_the_repository_reads_nothing(layout):
    repo, forum, _ = layout
    (repo / ".env").write_text("secret @bob\n")
    forum.rename(repo / "old")
    forum.symlink_to(".")
    (repo / "projects" / "p").mkdir(parents=True)
    (repo / "projects" / "p" / "leak.md").symlink_to("../../.env")
    assert "secret" not in _everything(forum)


@pytest.mark.filterwarnings("ignore")
def test_git_directory_is_not_part_of_the_forum(layout):
    _, forum, _ = layout
    (forum / ".git").mkdir()
    (forum / ".git" / "config").write_text("secret @bob\n")
    (forum / "projects" / "p" / "leak.md").symlink_to("../../.git/config")
    assert "secret" not in _everything(forum)


@pytest.mark.filterwarnings("ignore")
def test_link_chain_longer_than_path_max(layout):
    """``resolve()`` gives up past PATH_MAX; the kernel does not."""
    repo, forum, _ = layout
    project = forum / "projects" / "p"
    (repo.parent / "secret.txt").write_text("secret @bob\n")
    component, steps = "d" * 247, "abcdefghijklmnop"
    current = os.open(project, os.O_RDONLY)
    try:
        for step in steps:  # relative to a descriptor: the path gets too long
            os.mkdir(component, dir_fd=current)
            os.symlink(component, step, dir_fd=current)
            current, previous = os.open(component, os.O_RDONLY, dir_fd=current), current
            os.close(previous)
    finally:
        os.close(current)
    long_link = "/".join(steps) + "/" + "l" * 100
    (project / long_link[:-101]).joinpath("l" * 100).symlink_to("../" * len(steps))
    (project / "esc").symlink_to(long_link + "/../../../../secret.txt")
    (project / "leak.md").symlink_to("esc")
    assert "secret" in (project / "leak.md").read_text()  # the kernel gets there
    assert "secret" not in _everything(forum)
