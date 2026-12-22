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
    # --forum-dir names the directory that contains ``forum/``.
    Forum(tmp_path / "forum").ensure_exists()
    r = CliRunner().invoke(
        cli, ["--forum-dir", str(tmp_path), "post", "list", "../../outside"]
    )
    assert r.exit_code == 2, r.output
    assert "invalid project" in r.output


def test_projects_listing_survives_an_unaddressable_directory(tmp_path: Path):
    forum = Forum(tmp_path / "forum")
    (forum.projects_dir / "gptme").mkdir(parents=True)
    (forum.projects_dir / "gptme" / "2026-01-01-a.md").write_text(OUTSIDE_POST)
    (forum.projects_dir / "team\\x").mkdir()
    r = CliRunner().invoke(cli, ["--forum-dir", str(tmp_path), "projects"])
    assert r.exit_code == 0, r.output
    assert "gptme" in r.output and "1 post(s)" in r.output
    assert "unsupported project name" in r.output


def test_projects_listing_does_not_mislabel_post_parse_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    forum = Forum(tmp_path / "forum")
    project = forum.projects_dir / "gptme"
    project.mkdir(parents=True)
    (project / "post.md").write_text(OUTSIDE_POST)

    def _boom(self: Forum, project: str | None = None):
        raise ValueError("unexpected parse error")

    monkeypatch.setattr(Forum, "iter_posts", _boom)
    r = CliRunner().invoke(cli, ["--forum-dir", str(tmp_path), "projects"])
    assert r.exit_code != 0
    assert isinstance(r.exception, ValueError)
    assert "unsupported project name" not in r.output
