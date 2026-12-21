"""``--since`` accepts the ISO date form its help text advertises (#3566)."""

import json
from datetime import date, datetime, timezone
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from gptme_sessions import reader_cli
from gptme_sessions.reader_cli import _parse_since


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = cls(2026, 12, 21, 12, tzinfo=timezone.utc)
        return value.astimezone(tz) if tz else value.replace(tzinfo=None)


class FrozenDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 21)


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(reader_cli, "datetime", FrozenDateTime, raising=False)
    monkeypatch.setattr(reader_cli, "date", FrozenDate)


@pytest.mark.parametrize("value,expected", [("2026-12-16", 5.5), ("2026-12-21", 0.5)])
def test_since_accepts_iso_date_at_utc_midnight(frozen_clock, value, expected):
    assert _parse_since(value) == expected


@pytest.mark.parametrize("value", ["2026-13-45", "2026-12-22"])
def test_since_rejects_invalid_or_future_date(frozen_clock, value):
    with pytest.raises(click.BadParameter):
        _parse_since(value)


@pytest.mark.parametrize("command", ["query", "runs", "regrade"])
@pytest.mark.parametrize("since", ["2026-12-16", "2026-12-21"])
def test_record_commands_include_the_selected_calendar_day(
    tmp_path: Path, monkeypatch, frozen_clock, command: str, since: str
):
    from gptme_sessions import store as store_module
    from gptme_sessions.cli import cli
    from gptme_sessions.record import SessionRecord
    from gptme_sessions.store import SessionStore

    monkeypatch.setattr(store_module, "datetime", FrozenDateTime)
    store = SessionStore(sessions_dir=tmp_path)
    midnight = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp()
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
        assert "no-trajectory: inside" in result.output
        assert "no-trajectory: before" not in result.output


def test_discover_today_does_not_fall_back_to_seven_days(tmp_path: Path, frozen_clock):
    for day in ["2026-12-20", "2026-12-21"]:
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
            "2026-12-21",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [r["session_date"] for r in json.loads(result.output)["sessions"]] == ["2026-12-21"]
