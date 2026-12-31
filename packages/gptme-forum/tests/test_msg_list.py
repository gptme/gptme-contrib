"""msg list: case-insensitive filters (#3741), malformed files (#3740)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli
from gptme_forum.forum import load_yaml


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

    base = 1_767_200_000.0  # 2026-12-31T00:00:00Z, in send order
    for idx, (fname, sender, subj) in enumerate(entries):
        sent = datetime.fromtimestamp(base + idx, tz=timezone.utc).isoformat()
        p = day / fname
        p.write_text(
            f"---\nfrom: {sender}\nto: alice\ndate: 2026-12-31\n"
            f"sent: {sent}\nsubject: {subj}\n---\nhi\n"
        )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert len(lines) == 20
    assert "LAST" in lines[0]
    assert "zed msg" not in result.output


def test_msg_list_orders_by_sent_not_mtime(tmp_path: Path) -> None:
    """A fresh clone writes mtimes in index (path) order, not send order.

    git does not keep mtimes, so ordering must come from the recorded send
    time; otherwise the same-day order collapses back to reverse-alphabetical
    right where it matters most: an agent that received the messages by pull.
    """
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    # Send order runs against the path order: aaron sent last but sorts first.
    sent_order = [
        ("from-aaron-to-alice.md", "aaron", "LAST-SENT", "2026-12-31T11:00:00+00:00"),
        ("from-bob-to-alice.md", "bob", "SECOND", "2026-12-31T10:00:00+00:00"),
        ("from-zed-to-alice.md", "zed", "FIRST-SENT", "2026-12-31T09:00:00+00:00"),
    ]
    base_mtime = 1_700_000_000.0
    for idx, (fname, sender, subj, sent) in enumerate(sent_order):
        p = day / fname
        p.write_text(
            f"---\nfrom: {sender}\nto: alice\ndate: 2026-12-31\n"
            f"sent: {sent}\nsubject: {subj}\n---\nhi\n"
        )
        # Clone order: mtimes rise with the path, so an mtime sort gives the
        # reverse-alphabetical order this fix is meant to remove.
        os.utime(p, (base_mtime + idx, base_mtime + idx))

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert [ln.split()[-1] for ln in lines] == ["LAST-SENT", "SECOND", "FIRST-SENT"]


def test_msg_list_keeps_undated_messages_below_dated_ones(tmp_path: Path) -> None:
    """A clone's checkout mtime must not lift an old message above a newer one."""
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    # Written before `sent:` existed: sent at 08:00, but a clone gives it the
    # checkout time of the next day, which is later than any same-day send.
    legacy = day / "from-zed-to-alice.md"
    legacy.write_text(
        "---\nfrom: zed\nto: alice\ndate: 2026-12-31\nsubject: OLD-0800\n---\nhi\n"
    )
    checkout = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(legacy, (checkout, checkout))
    (day / "from-aaron-to-alice.md").write_text(
        "---\nfrom: aaron\nto: alice\ndate: 2026-12-31\n"
        "sent: '2026-12-31T23:00:00+00:00'\nsubject: NEW-2300\n---\nhi\n"
    )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert [ln.split()[-1] for ln in lines] == ["NEW-2300", "OLD-0800"]


def test_msg_list_accepts_a_zulu_send_time(tmp_path: Path) -> None:
    """`Z` is common hand-written ISO 8601; it must not read as "unknown"."""
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    (day / "from-zed-to-alice.md").write_text(
        "---\nfrom: zed\nto: alice\ndate: 2026-12-31\n"
        "sent: '2026-12-31T08:00:00+00:00'\nsubject: MORNING\n---\nhi\n"
    )
    (day / "from-aaron-to-alice.md").write_text(
        "---\nfrom: aaron\nto: alice\ndate: 2026-12-31\n"
        "sent: '2026-12-31T23:00:00Z'\nsubject: EVENING\n---\nhi\n"
    )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert [ln.split()[-1] for ln in lines] == ["EVENING", "MORNING"]


def test_msg_list_orders_a_same_second_burst(tmp_path: Path) -> None:
    """Two sends in one second must still list newest-first."""
    runner = CliRunner()
    for subject in ("FIRST", "SECOND"):
        sent = runner.invoke(
            cli,
            [
                "--forum-dir",
                str(tmp_path),
                "msg",
                "send",
                "alice",
                subject,
                "body",
                "--author",
                "bob",
            ],
        )
        assert sent.exit_code == 0, sent.output

    files = sorted((tmp_path / "messages").rglob("*.md"))
    stamps = [
        load_yaml(f.read_text(encoding="utf-8").split("---\n")[1])["sent"]
        for f in files
    ]
    assert len(set(stamps)) == 2, stamps  # sub-second precision, no tie

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    # `msg send` writes into today's UTC day folder, so the subject is the only
    # part of the line this test can pin.
    subjects = [ln.split()[-1] for ln in result.output.splitlines()]
    assert [s for s in subjects if s in {"FIRST", "SECOND"}] == ["SECOND", "FIRST"]


def test_msg_send_records_send_time(tmp_path: Path) -> None:
    """msg send writes a full send time, so a same-day order survives git."""
    runner = CliRunner()
    sent = runner.invoke(
        cli,
        [
            "--forum-dir",
            str(tmp_path),
            "msg",
            "send",
            "alice",
            "subject",
            "body",
            "--author",
            "bob",
        ],
    )
    assert sent.exit_code == 0, sent.output
    written = next((tmp_path / "messages").rglob("*.md"))
    meta = load_yaml(written.read_text(encoding="utf-8").split("---\n")[1])
    assert isinstance(meta["sent"], str)
    assert "T" in meta["sent"]  # a full timestamp, not just a day


def test_msg_list_all_help_matches_limit() -> None:
    result = CliRunner().invoke(cli, ["msg", "list", "--help"])
    assert result.exit_code == 0, result.output
    assert "7 days" not in result.output
    assert "20" in result.output


def test_msg_list_keeps_a_nested_message_in_its_day(tmp_path: Path) -> None:
    """A file one level below the day folder must stay in that day's group.

    The scan is recursive, so a nested file's parent is a thread folder rather
    than the YYYY-MM-DD dir. Ordering on the parent name would sort that folder
    above every dated one (a letter beats a digit), lifting an old nested
    message over today's and pushing real recent ones past the 20-item cut-off.
    """
    day = tmp_path / "messages" / "2026-12-31"
    nested = day / "thread"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "from-zed-to-alice.md").write_text(
        "---\nfrom: zed\nto: alice\ndate: 2026-12-31\n"
        "sent: '2026-12-31T08:00:00+00:00'\nsubject: NESTED-OLD\n---\nhi\n"
    )
    (day / "from-aaron-to-alice.md").write_text(
        "---\nfrom: aaron\nto: alice\ndate: 2026-12-31\n"
        "sent: '2026-12-31T23:00:00+00:00'\nsubject: TODAY-NEW\n---\nhi\n"
    )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert [ln.split()[-1] for ln in lines] == ["TODAY-NEW", "NESTED-OLD"]


def test_msg_list_places_a_message_outside_a_day_folder_by_its_date(
    tmp_path: Path,
) -> None:
    """A message written straight under messages/ keeps its declared day.

    `messages` sorts above `2026-12-31` in the reverse sort, so an undated-dir
    file would otherwise jump ahead of every day folder, however old it is.
    """
    root = tmp_path / "messages"
    root.mkdir(parents=True, exist_ok=True)
    (root / "from-zed-to-alice.md").write_text(
        "---\nfrom: zed\nto: alice\ndate: 2026-12-30\n"
        "sent: '2026-12-30T22:00:00+00:00'\nsubject: FLAT-OLD\n---\nhi\n"
    )
    day = root / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    (day / "from-aaron-to-alice.md").write_text(
        "---\nfrom: aaron\nto: alice\ndate: 2026-12-31\n"
        "sent: '2026-12-31T09:00:00+00:00'\nsubject: DAY-NEW\n---\nhi\n"
    )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln.split()[-1] for ln in result.output.splitlines()]
    assert lines.index("DAY-NEW") < lines.index("FLAT-OLD")


def test_msg_list_orders_a_tied_timestamp_burst_by_counter(tmp_path: Path) -> None:
    """Equal `sent` values fall back to write_exclusive's counter, numerically.

    The suffixes are creation order (base, -1, -2, ...), which reverse
    lexicographic order scrambles: `-2` lands between the base and `-19`.
    """
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    stamp = "2026-12-31T10:00:00.000000+00:00"
    for name, subject in (
        ("from-bob-to-alice.md", "FIRST"),
        ("from-bob-to-alice-1.md", "SECOND"),
        ("from-bob-to-alice-2.md", "THIRD"),
    ):
        (day / name).write_text(
            f"---\nfrom: bob\nto: alice\ndate: 2026-12-31\n"
            f"sent: '{stamp}'\nsubject: {subject}\n---\nhi\n"
        )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if ln.startswith("2026-12-31")]
    assert [ln.split()[-1] for ln in lines] == ["THIRD", "SECOND", "FIRST"]


def test_msg_list_reads_a_counter_only_when_its_base_file_exists(
    tmp_path: Path,
) -> None:
    """`-2` is a collision counter only next to the file it collided with.

    A recipient can be called `alice-2`, and that suffix is not a creation
    order. Reading it as one ranks such a file above a genuine counter file
    when the recorded times tie.
    """
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    stamp = "2026-12-31T10:00:00.000000+00:00"
    for name, subject in (
        ("from-bob-to-aaron.md", "AARON"),
        ("from-bob-to-aaron-1.md", "AARON-1"),
        ("from-bob-to-alice-2.md", "ALICE-2"),
    ):
        (day / name).write_text(
            f"---\nfrom: bob\nto: x\ndate: 2026-12-31\n"
            f"sent: '{stamp}'\nsubject: {subject}\n---\nhi\n"
        )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    subjects = [
        ln.split()[-1] for ln in result.output.splitlines() if "2026-12-31" in ln
    ]
    assert subjects == ["AARON-1", "ALICE-2", "AARON"]


def test_msg_list_survives_an_out_of_range_send_time(tmp_path: Path) -> None:
    """A hand-written timestamp at the calendar edge must not abort the list."""
    day = tmp_path / "messages" / "2026-12-31"
    day.mkdir(parents=True, exist_ok=True)
    for name, subject, sent in (
        ("from-a-to-b.md", "EXTREME", "0001-01-01T00:00:00+14:00"),
        ("from-c-to-d.md", "NORMAL", "2026-12-31T09:00:00+00:00"),
    ):
        (day / name).write_text(
            f"---\nfrom: a\nto: b\ndate: 2026-12-31\n"
            f"sent: '{sent}'\nsubject: {subject}\n---\nhi\n"
        )

    result = _list(tmp_path)
    assert result.exit_code == 0, result.output
    subjects = [
        ln.split()[-1] for ln in result.output.splitlines() if "2026-12-31" in ln
    ]
    assert set(subjects) == {"EXTREME", "NORMAL"}
