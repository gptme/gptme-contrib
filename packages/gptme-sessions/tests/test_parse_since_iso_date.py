"""``--since`` accepts the ISO date form its help text advertises (#3566)."""

import json
import time
from datetime import date, datetime, timezone
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from gptme_sessions import reader_cli
from gptme_sessions.reader_cli import _parse_since


class FrozenDateTime(datetime):
    instant = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(cls.instant.timestamp(), tz)


class FrozenDate(date):
    @classmethod
    def today(cls):
        return FrozenDateTime.now().date()


@pytest.fixture
def frozen_clock(monkeypatch, request):
    zone, now = getattr(request, "param", ("UTC", "2026-12-21T12:00:00+00:00"))
    with monkeypatch.context() as patch:
        patch.setenv("TZ", zone)
        time.tzset()
        patch.setattr(FrozenDateTime, "instant", datetime.fromisoformat(now))
        patch.setattr(reader_cli, "datetime", FrozenDateTime)
        patch.setattr(reader_cli, "date", FrozenDate)
        try:
            yield
        finally:
            patch.undo()
            time.tzset()


@pytest.mark.parametrize("value,expected", [("2026-12-16", 5.5), ("2026-12-21", 0.5)])
def test_since_accepts_iso_date_at_local_midnight(frozen_clock, value, expected):
    assert _parse_since(value) == expected


@pytest.mark.parametrize(
    "value,message",
    [
        ("2026-13-45", "invalid date"),
        ("2026-02-30", "invalid date"),
        ("0001-01-01", "date out of range"),
        ("2026-12-22", "date must not be in the future"),
    ],
)
def test_since_rejects_unusable_date(frozen_clock, value, message):
    with pytest.raises(click.BadParameter, match=message):
        _parse_since(value)


@pytest.mark.parametrize("command", ["query", "runs", "regrade"])
@pytest.mark.parametrize(
    "since,frozen_clock",
    [
        ("2026-12-16", ("UTC", "2026-12-21T12:00:00+00:00")),
        ("2026-12-21", ("UTC", "2026-12-21T12:00:00+00:00")),
        ("2026-12-22", ("Asia/Tokyo", "2026-12-21T23:00:00+00:00")),
        ("2026-12-21", ("America/Los_Angeles", "2026-12-22T04:00:00+00:00")),
        ("2026-03-08", ("America/Los_Angeles", "2026-03-08T20:00:00+00:00")),
    ],
    indirect=["frozen_clock"],
)
def test_record_commands_include_the_selected_calendar_day(
    tmp_path: Path, monkeypatch, frozen_clock, command: str, since: str
):
    from gptme_sessions import store as store_module
    from gptme_sessions.cli import cli
    from gptme_sessions.record import SessionRecord
    from gptme_sessions.store import SessionStore

    monkeypatch.setattr(store_module, "datetime", FrozenDateTime)
    store = SessionStore(sessions_dir=tmp_path)
    midnight = datetime.fromisoformat(since).timestamp()
    for name, offset in [("before", -1), ("inside", 1)]:
        store.append(
            SessionRecord(
                session_id=name,
                timestamp=datetime.fromtimestamp(midnight + offset, timezone.utc).isoformat(),
                harness="codex",
                outcome="noop",
            )
        )
    args = ["--sessions-dir", str(tmp_path), command, "--since", since]
    args += ["--dry-run"] if command == "regrade" else ["--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    if command == "query":
        assert [r["session_id"] for r in json.loads(result.output)] == ["inside"]
    elif command == "runs":
        assert json.loads(result.output)["total"] == 1
    else:
        assert "not regraded: transcript missing: inside" in result.output
        assert "not regraded: transcript missing: before" not in result.output


@pytest.mark.parametrize(
    "since,frozen_clock",
    [
        ("2026-12-21", ("UTC", "2026-12-21T12:00:00+00:00")),
        ("2026-12-22", ("Asia/Tokyo", "2026-12-21T23:00:00+00:00")),
        ("2026-12-21", ("America/Los_Angeles", "2026-12-22T04:00:00+00:00")),
    ],
    indirect=["frozen_clock"],
)
def test_discover_today_does_not_fall_back_to_seven_days(tmp_path: Path, frozen_clock, since):
    for day in ["2026-12-20", "2026-12-21", "2026-12-22"]:
        session = tmp_path / f"{day}-demo"
        session.mkdir()
        (session / "conversation.jsonl").write_text(
            json.dumps({"role": "user", "content": "hello", "timestamp": f"{day}T01:00:00Z"}) + "\n"
        )
    result = CliRunner().invoke(
        reader_cli.cli,
        [
            "--sessions-dir",
            str(tmp_path / "records"),
            "discover",
            "--harness",
            "gptme",
            "--root",
            f"gptme={tmp_path}",
            "--since",
            since,
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [r["session_date"] for r in json.loads(result.output)["sessions"]] == [since]


@pytest.mark.parametrize(
    "since,frozen_clock,expected",
    [
        (
            "2026-12-22",
            ("Asia/Tokyo", "2026-12-21T23:00:00+00:00"),
            "No sessions found from 2026-12-22 to 2026-12-22.",
        ),
        (
            "2026-12-22",
            ("America/Los_Angeles", "2026-12-22T04:00:00+00:00"),
            "date must not be in the future",
        ),
        (
            "2026-12-16",
            ("America/Los_Angeles", "2026-12-22T04:00:00+00:00"),
            "No sessions found from 2026-12-16 to 2026-12-21.",
        ),
        (
            "7d",
            ("America/Los_Angeles", "2026-12-22T04:00:00+00:00"),
            "No sessions found in the last 7 days.",
        ),
    ],
    indirect=["frozen_clock"],
)
def test_discover_calendar_range_and_message(tmp_path, frozen_clock, since, expected):
    result = CliRunner().invoke(
        reader_cli.cli,
        [
            "--sessions-dir",
            str(tmp_path / "records"),
            "discover",
            "--harness",
            "gptme",
            "--root",
            f"gptme={tmp_path}",
            "--since",
            since,
        ],
    )
    assert result.exit_code == (2 if "future" in expected else 0), result.output
    assert expected in result.output


@pytest.mark.parametrize("since", ["all", "ALL"])
def test_discover_since_all_is_not_narrowed_to_seven_days(tmp_path: Path, frozen_clock, since):
    """``discover --since all`` returns sessions older than the 7-day default (#3613)."""
    for day in ["2020-01-02", "2026-12-20"]:
        session = tmp_path / f"{day}-demo"
        session.mkdir()
        (session / "conversation.jsonl").write_text(
            json.dumps({"role": "user", "content": "hello", "timestamp": f"{day}T01:00:00Z"}) + "\n"
        )
    base = [
        "--sessions-dir",
        str(tmp_path / "records"),
        "discover",
        "--harness",
        "gptme",
        "--root",
        f"gptme={tmp_path}",
        "--since",
        since,
    ]
    result = CliRunner().invoke(reader_cli.cli, [*base, "--json"])
    assert result.exit_code == 0, result.output
    assert [r["session_date"] for r in json.loads(result.output)["sessions"]] == [
        "2020-01-02",
        "2026-12-20",
    ]
    text = CliRunner().invoke(reader_cli.cli, base)
    assert text.exit_code == 0, text.output
    assert "2 session(s) found (all time)" in text.output
    # The default 7-day window still excludes the old session.
    narrow = CliRunner().invoke(reader_cli.cli, [*base[:-1], "7d", "--json"])
    assert [r["session_date"] for r in json.loads(narrow.output)["sessions"]] == ["2026-12-20"]


def test_discover_since_all_empty_message(tmp_path: Path):
    result = CliRunner().invoke(
        reader_cli.cli,
        [
            "--sessions-dir", str(tmp_path / "records"),
            "discover", "--harness", "gptme", "--root", f"gptme={tmp_path}",
            "--since", "all",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "No sessions found across all time." in result.output
