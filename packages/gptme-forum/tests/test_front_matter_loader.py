"""Front matter is read as plain values: a ``*name`` reference is malformed."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from gptme_forum.cli import cli
from gptme_forum.forum import Comment, Post, load_yaml


def test_reference_is_malformed_but_an_anchor_alone_is_fine() -> None:
    for text in ("a: &x 1\nb: *x", "a: &x {k: 1}\nb:\n  <<: *x", "&x a: 1\n*x : 2"):
        with pytest.raises(yaml.YAMLError, match="references"):
            load_yaml(text)
    assert load_yaml("a: &x 1\ntitle: '*not* a reference'") == {
        "a": 1,
        "title": "*not* a reference",
    }


@pytest.mark.parametrize("field", ["author", "title", "tags", "date"])
def test_post_and_comment_fall_back_to_defaults(tmp_path: Path, field: str) -> None:
    path = tmp_path / "2026-12-24-post.md"
    path.write_text(f"---\nx: &a [1]\n{field}: *a\n---\n\nbody\n", encoding="utf-8")
    post, comment = Post.from_file(path, "p"), Comment.from_file(path)
    assert (post.author, post.title, post.tags) == ("unknown", path.stem, [])
    assert comment.author == "unknown"
    assert post.body == comment.body == "body"


@pytest.mark.parametrize("field", ["from", "to", "subject", "date", "sent"])
def test_msg_list_skips_the_file_and_shows_the_rest(tmp_path: Path, field: str) -> None:
    day = tmp_path / "messages" / "2026-12-24"
    day.mkdir(parents=True)
    bad = f"---\nx: &a [1]\n{field}: *a\n---\n\nbody\n"
    (day / "bad.md").write_text(bad, encoding="utf-8")
    good = "---\nfrom: a\nto: b\nsubject: good\n---\nx\n"
    (day / "good.md").write_text(good, encoding="utf-8")
    result = CliRunner().invoke(cli, ["--forum-dir", str(tmp_path), "msg", "list"])
    assert result.exit_code == 0, result.output
    assert "good" in result.output and "bad.md" not in result.output
