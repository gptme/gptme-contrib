"""msg list: case-insensitive filters (#3741), malformed files (#3740)."""

from __future__ import annotations

import os
import subprocess
import sys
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


def test_msg_list_shows_placeholders_for_empty_date_and_subject(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path, "empty-fields.md", "---\nfrom: a\nto: b\ndate:\nsubject:\n---\nx\n"
    )
    result = _list(tmp_path)
    assert result.exit_code == 0, result.exception
    assert "None" not in result.output
    assert "?  from:a" in result.output
    assert "empty-fields.md" in result.output


def test_msg_list_reads_utf8_under_a_non_utf8_locale(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "from-a-to-jose.md",
        "---\nfrom: a\nto: José\nsubject: hola\n---\nx\n".encode(),
    )
    env = {
        **os.environ,
        "LC_ALL": "C",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
        "PYTHONIOENCODING": "utf-8",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8=0",
            "-c",
            "from gptme_forum.cli import cli; cli()",
            "--forum-dir",
            str(tmp_path),
            "msg",
            "list",
        ],
        capture_output=True,
        env=env,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert "to:José" in result.stdout


def test_msg_list_orders_same_day_messages_newest_first(tmp_path: Path) -> None:
    """Within a day, msg list shows newest messages first, not reverse-alphabetical."""
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    # Write 21 messages: zed first, then 19 from bob, then aaron LAST.
    entries: list[tuple[str, str, str]] = [("from-zed-to-alice.md", "zed", "zed msg")]
    for i in range(1, 20):
        entries.append((f"from-bob-to-alice-{i}.md", "bob", f"m{i}"))
    entries.append(("from-aaron-to-alice.md", "aaron", "LAST"))

    base_mtime = 1_700_000_000.0
    for idx, (fname, sender, subj) in enumerate(entries):
        p = day / fname
        p.write_text(
            f"---\nfrom: {sender}\nto: alice\ndate: 2026-12-31\nsubject: {subj}\n---\nhi\n"
        )
        os.utime(p, (base_mtime + idx, base_mtime + idx))

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert len(lines) == 20
    assert "LAST" in lines[0]
    assert "zed msg" not in result.output


def test_msg_list_all_help_matches_limit() -> None:
    result = CliRunner().invoke(cli, ["msg", "list", "--help"])
    assert result.exit_code == 0, result.output
    assert "7 days" not in result.output
    assert "20" in result.output
