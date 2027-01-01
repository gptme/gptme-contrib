"""A post or message needs a title: the file name and every list entry come from it."""

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli


@pytest.mark.parametrize("title", ["", "  "])
@pytest.mark.parametrize(
    "argv", [["post", "create", "gptme"], ["msg", "send", "ben"]], ids=["post", "msg"]
)
def test_a_blank_title_is_refused_and_writes_nothing(tmp_path, argv, title):
    forum = tmp_path / "forum"
    forum.mkdir()
    extra = ["-b", "body"] if argv[0] == "post" else ["body"]

    result = CliRunner().invoke(cli, ["--forum-dir", str(forum), *argv, title, *extra])

    assert result.exit_code == 2, result.output
    assert "must not be empty" in result.output
    assert not list(tmp_path.rglob("*.md"))
