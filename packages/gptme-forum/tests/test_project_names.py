"""Project names passed to listing must stay inside the forum's projects dir."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli
from gptme_forum.forum import Forum

OUTSIDE_POST = "---\nauthor: x\ndate: '2026-01-01T00:00:00+00:00'\ntitle: outside\n---\n\nnot a forum post\n"


def _outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text(OUTSIDE_POST)
    return outside


@pytest.mark.parametrize("project", ["../../outside", "..", "a/b", "."])
def test_iter_posts_rejects_non_component_project(tmp_path: Path, project: str):
    _outside(tmp_path)
    forum = Forum(tmp_path / "forum")
    forum.ensure_exists()
    with pytest.raises(ValueError, match="invalid project"):
        list(forum.iter_posts(project))


def test_iter_posts_valid_project_still_lists(tmp_path: Path):
    forum = Forum(tmp_path / "forum")
    (forum.projects_dir / "gptme").mkdir(parents=True)
    (forum.projects_dir / "gptme" / "2026-01-01-a.md").write_text(OUTSIDE_POST)
    assert [p.title for p in forum.iter_posts("gptme")] == ["outside"]
    assert list(forum.iter_posts("missing")) == []


def test_post_list_rejects_traversal_as_usage_error(tmp_path: Path):
    _outside(tmp_path)
    forum_dir = tmp_path / "forum"
    Forum(forum_dir).ensure_exists()
    r = CliRunner().invoke(
        cli, ["--forum-dir", str(forum_dir), "post", "list", "../../outside"]
    )
    assert r.exit_code == 2, r.output
    assert "invalid project" in r.output
