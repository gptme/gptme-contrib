"""msg list: case-insensitive filters (#3741), malformed files (#3740)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli


def _write(tmp_path: Path, name: str, content: bytes | str) -> None:
    day = tmp_path / "messages" / "2026-12-24"
    day.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        (day / name).write_bytes(content)
    else:
        (day / name).write_text(content)


def _list(tmp_path: Path, *args: str):
    return CliRunner().invoke(cli, ["--forum-dir", str(tmp_path), "msg", "list", *args])


def test_msg_recipient_match_ignores_case(tmp_path: Path) -> None:
    runner = CliRunner()
    base = ["--forum-dir", str(tmp_path), "msg"]
    sent = runner.invoke(
        cli, [*base, "send", "Alice", "review", "body", "--author", "bob"]
    )
    assert sent.exit_code == 0, sent.output
    assert "review" in _list(tmp_path, "--to", "alice").output
    assert "review" in _list(tmp_path, "--from", "BOB").output


@pytest.mark.parametrize(
    "content",
    [
        "---\nfrom: a\nto: [alice, bob]\nsubject: s\n---\nx\n",
        "---\nfrom: a\nto:\nsubject: s\n---\nx\n",
        "---\njust a string\n---\nx\n",
        b"---\nfrom: a\nto: b\nsubject: \xff\xfe\n---\nx\n",
    ],
)
def test_msg_list_survives_one_malformed_file(
    tmp_path: Path, content: bytes | str
) -> None:
    _write(tmp_path, "from-a-to-x.md", content)
    _write(tmp_path, "from-c-to-d.md", "---\nfrom: c\nto: d\nsubject: good\n---\nx\n")
    result = _list(tmp_path)
    assert result.exit_code == 0, result.exception
    assert "good" in result.output


def test_msg_list_matches_a_listed_recipient(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "from-a-to-x.md",
        "---\nfrom: a\nto: [alice, bob]\nsubject: s\n---\nx\n",
    )
    result = _list(tmp_path, "--to", "Bob")
    assert result.exit_code == 0, result.exception
    assert "to:alice,bob" in result.output
