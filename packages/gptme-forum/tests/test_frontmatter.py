"""Frontmatter boundary and fallback behavior for forum readers."""

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli
from gptme_forum.forum import Comment, Post, _parse_frontmatter


@pytest.mark.parametrize("prefix,newline", [("", "\n"), ("", "\r\n"), ("\ufeff", "\n")])
def test_parse_frontmatter_preserves_body_whitespace(prefix: str, newline: str):
    text = prefix + newline.join(
        ["---", 'title: "echo ---"', "---", "", "  Body.", "---", "End.  ", ""]
    )
    assert _parse_frontmatter(text) == (
        {"title": "echo ---"},
        "  Body.\n---\nEnd.  \n",
    )


@pytest.mark.parametrize(
    "text",
    [
        "  Plain body.\r\n",
        "---\nauthor: bob\n",
        "---author: bob\n---\nBody.",
        "---\nauthor: bob\n---junk\nBody.",
    ],
)
def test_missing_fences_preserve_original_text(text: str):
    assert _parse_frontmatter(text) == ({}, text)


def test_fence_prefix_is_metadata_until_a_standalone_fence():
    text = "---\nauthor: bob\n---junk: value\n---\nBody."
    assert _parse_frontmatter(text) == (
        {"author": "bob", "---junk": "value"},
        "Body.",
    )


@pytest.mark.parametrize(
    "raw", ["author: [invalid YAML", "- sequence", "scalar", "42", "", "null"]
)
def test_invalid_metadata_keeps_extracted_body(raw: str):
    text = f"---\n{raw}\n---\n\n  Body.  \n"
    assert _parse_frontmatter(text) == ({}, "  Body.  \n")


@pytest.mark.parametrize("raw", ["author: [invalid YAML", "- sequence", "scalar", "42"])
def test_readers_accept_invalid_metadata_with_defaults(tmp_path: Path, raw: str):
    path = tmp_path / "post.md"
    path.write_text(f"---\n{raw}\n---\n\nHi @alice.\n")

    post = Post.from_file(path, "project")
    comment = Comment.from_file(path)

    assert post.title == "post"
    assert post.tags == []
    for item in (post, comment):
        assert item.author == "unknown"
        assert item.body == "Hi @alice."
        assert item.mentions == ["alice"]


def test_readers_accept_bom_and_crlf(tmp_path: Path):
    path = tmp_path / "post.md"
    path.write_bytes(
        '\ufeff---\r\nauthor: bob\r\ntitle: "echo ---"\r\n---\r\n\r\nHi @alice.\r\n'.encode()
    )

    post = Post.from_file(path, "project")
    comment = Comment.from_file(path)

    assert post.title == "echo ---"
    for item in (post, comment):
        assert item.author == "bob"
        assert item.body == "Hi @alice."
        assert item.mentions == ["alice"]


def test_impossible_yaml_date_keeps_other_metadata(tmp_path: Path):
    text = (
        "---\nauthor: bob\ndate: 2026-02-30\ntitle: Fix\ntags: [a]\n---\n\nHi @alice.\n"
    )
    assert _parse_frontmatter(text) == (
        {"author": "bob", "date": "2026-02-30", "title": "Fix", "tags": ["a"]},
        "Hi @alice.\n",
    )

    path = tmp_path / "post.md"
    path.write_text(text)

    post = Post.from_file(path, "project")
    comment = Comment.from_file(path)

    assert post.title == "Fix"
    assert post.tags == ["a"]
    for item in (post, comment):
        assert item.author == "bob"
        assert item.date.timestamp() == pytest.approx(path.stat().st_mtime)
        assert item.body == "Hi @alice."
        assert item.mentions == ["alice"]


def test_msg_list_shows_message_with_impossible_yaml_date(tmp_path: Path):
    msg_dir = tmp_path / "messages"
    msg_dir.mkdir()
    (msg_dir / "bad-date.md").write_text(
        "---\nfrom: alice\nto: bob\ndate: 2026-02-30\nsubject: hello\n---\n\nHi\n"
    )

    result = CliRunner().invoke(
        cli, ["--forum-dir", str(tmp_path), "msg", "list", "--to", "bob"]
    )
    assert result.exit_code == 0, result.output
    assert "2026-02-30  from:alice" in result.output
    assert "hello" in result.output


@pytest.mark.parametrize("depth", [300, 1000, 20_000])
def test_deeply_nested_front_matter_does_not_break_the_listings(
    tmp_path: Path, depth: int
):
    """One such file used to end every read command with a RecursionError."""
    nested = "[" * depth + "]" * depth
    project = tmp_path / "forum" / "projects" / "p"
    (project / "2026-12-30-good").mkdir(parents=True)
    messages = tmp_path / "messages"
    messages.mkdir()
    good = "author: bob\ndate: 2026-12-30T00:00:00Z\ntitle: Good post\n"
    (project / "2026-12-30-good.md").write_text(f"---\n{good}---\n\nHi @alice.\n")
    (project / "2026-12-31-bad.md").write_text(f"---\ntags: {nested}\n---\n\nx\n")
    (project / "2026-12-30-good" / "comment-01-eve.md").write_text(
        f"---\nauthor: {nested}\n---\n\nx\n"
    )
    (messages / "good.md").write_text(
        "---\nfrom: alice\nto: bob\nsubject: hello\n---\n\nHi\n"
    )
    (messages / "bad.md").write_text(f"---\nfrom: eve\nto: {nested}\n---\n\nx\n")

    for command, expected in (
        (["post", "list", "p"], "Good post"),
        (["mentions", "--agent", "alice"], "Hi @alice."),
        (["msg", "list"], "hello"),
    ):
        result = CliRunner().invoke(cli, ["--forum-dir", str(tmp_path), *command])
        assert result.exit_code == 0, (command, result.output, result.exception)
        assert expected in result.output
