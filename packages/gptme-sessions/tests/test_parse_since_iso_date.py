"""``--since`` accepts the ISO date form its help text advertises (#3566)."""

from datetime import date, timedelta

from gptme_sessions.cli import _parse_since


def test_since_accepts_iso_date() -> None:
    target = date.today() - timedelta(days=5)

    assert _parse_since(target.isoformat()) == 5


def test_since_iso_date_today_is_zero() -> None:
    assert _parse_since(date.today().isoformat()) == 0


def test_since_still_rejects_garbage() -> None:
    import click
    import pytest

    with pytest.raises(click.BadParameter):
        _parse_since("2026-13-45")
