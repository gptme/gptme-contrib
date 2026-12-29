"""Regression tests for Rich markup/emoji handling in scripts/rss_reader.py."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

import feedparser
import pytest
from click.testing import CliRunner
from rich.console import Console


def _load_rss_reader():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "rss_reader.py"
    spec = importlib.util.spec_from_file_location("rss_reader_script", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rss_reader = _load_rss_reader()


def _capture_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, force_terminal=False, color_system=None, width=200), buf


def _make_feed(title: str, entries: list[dict[str, str]]) -> feedparser.FeedParserDict:
    feed = feedparser.FeedParserDict()
    feed.bozo = False
    feed.feed = feedparser.FeedParserDict(title=title, link="https://example.com")
    feed.entries = [feedparser.FeedParserDict(**e) for e in entries]
    return feed


@pytest.mark.parametrize(
    "payload",
    [
        "path [/usr] error",
        "[bold]not bold[/bold]",
        "release :fire: notes",
    ],
)
def test_single_feed_text_output_preserves_markup_and_emoji(payload: str) -> None:
    console, buf = _capture_console()
    feed = _make_feed(
        title=f"Feed {payload}",
        entries=[
            {
                "title": f"Entry {payload}",
                "link": "https://example.com/1",
                "summary": f"Summary {payload}",
            }
        ],
    )
    runner = CliRunner()
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader, "fetch_feed", return_value=feed),
    ):
        result = runner.invoke(
            rss_reader.main, ["https://example.com/rss", "--no-cache"]
        )

    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert f"Entry {payload}" in out
    assert f"[Feed {payload}]" in out


def test_single_feed_json_output_preserves_closing_tag() -> None:
    console, buf = _capture_console()
    feed = _make_feed(
        title="Feed [/usr]",
        entries=[
            {"title": "Item [/usr] [red]x[/red]", "link": "https://example.com/1"}
        ],
    )
    runner = CliRunner()
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader, "fetch_feed", return_value=feed),
    ):
        result = runner.invoke(
            rss_reader.main, ["https://example.com/rss", "--no-cache", "--json"]
        )

    assert result.exit_code == 0, result.output
    parsed = json.loads(buf.getvalue())
    assert parsed["title"] == "Feed [/usr]"
    assert parsed["entries"][0]["title"] == "Item [/usr] [red]x[/red]"


def test_search_entries_invalid_regex_with_closing_tag_does_not_crash() -> None:
    console, buf = _capture_console()
    with patch.object(rss_reader, "console", console):
        out_entries = rss_reader.search_entries([], "[/usr")

    assert out_entries == []
    assert "Invalid regex pattern" in buf.getvalue()


def test_apply_filters_invalid_regex_with_closing_tag_does_not_crash() -> None:
    console, buf = _capture_console()
    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.apply_filters([], "[/usr", None)

    assert exc_info.value.code == 1
    assert "Invalid title filter regex" in buf.getvalue()


def test_fetch_feed_safe_bozo_error_with_closing_tag_does_not_crash() -> None:
    console, buf = _capture_console()
    bad_feed = feedparser.FeedParserDict(
        bozo=True, bozo_exception=ValueError("unexpected [/usr] token")
    )

    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader.feedparser, "parse", return_value=bad_feed),
    ):
        name, feed = rss_reader.fetch_feed_safe("Src [/usr]", "https://example.com/rss")

    assert name == "Src [/usr]"
    assert feed is None
    out = buf.getvalue()
    assert "unexpected [/usr] token" in out
    assert "Src [/usr]" in out


def test_validate_single_feed_with_closing_tag_in_error_does_not_crash() -> None:
    console, buf = _capture_console()
    val_result = rss_reader.FeedValidationResult(url="https://example.com/[/usr]")
    val_result.add_error("bad [/usr] XML")
    val_result.add_warning("warn [bold]tag[/bold]")
    val_result.info["title"] = "Title [/usr]"

    runner = CliRunner()
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader, "validate_feed", return_value=val_result),
    ):
        result = runner.invoke(
            rss_reader.main,
            [
                "https://example.com/[/usr]",
                "--validate",
                "--validate-verbose",
                "--no-cache",
            ],
        )

    assert result.exit_code == 1
    out = buf.getvalue()
    assert "bad [/usr] XML" in out
    assert "warn [bold]tag[/bold]" in out
    assert "Title [/usr]" in out


def test_search_summary_with_closing_tag_does_not_crash() -> None:
    console, buf = _capture_console()
    feed = _make_feed(
        title="Feed",
        entries=[{"title": "hello [/usr] world", "link": "https://example.com/1"}],
    )
    runner = CliRunner()
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader, "fetch_feed", return_value=feed),
    ):
        result = runner.invoke(
            rss_reader.main,
            [
                "https://example.com/rss",
                "--no-cache",
                "--no-save-search",
                "--search",
                r"\[/usr\]",
            ],
        )

    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert r"matching '\[/usr\]'" in out
    assert "hello [/usr] world" in out


def test_single_feed_json_output_is_valid_on_a_narrow_terminal() -> None:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None, width=40)
    long_title = "a long entry title " * 10
    feed = _make_feed(
        title="Feed", entries=[{"title": long_title, "link": "https://example.com/1"}]
    )
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader, "fetch_feed", return_value=feed),
    ):
        result = CliRunner().invoke(
            rss_reader.main, ["https://example.com/rss", "--no-cache", "--json"]
        )

    assert result.exit_code == 0, result.output
    assert json.loads(buf.getvalue())["entries"][0]["title"] == long_title


def test_fetch_feed_safe_accepts_a_numeric_feed_name() -> None:
    # `name: 2600` in the YAML config is loaded as an int.
    console, buf = _capture_console()
    bad_feed = feedparser.FeedParserDict(bozo=True, bozo_exception=ValueError("bad"))
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader.feedparser, "parse", return_value=bad_feed),
    ):
        _, feed = rss_reader.fetch_feed_safe(2600, "https://example.com/rss")

    assert feed is None
    assert "(2600)" in buf.getvalue()


def test_validate_all_prints_source_names_as_written(tmp_path: Path) -> None:
    config = tmp_path / "feeds.yaml"
    config.write_text(
        "domains:\n  news:\n    sources:\n"
        "      - {name: 'Hot :fire: [/usr]', url: 'https://example.com/rss'}\n"
    )
    console, buf = _capture_console()
    val_result = rss_reader.FeedValidationResult(url="https://example.com/rss")
    with (
        patch.object(rss_reader, "console", console),
        patch.object(rss_reader, "validate_feed", return_value=val_result),
    ):
        result = CliRunner().invoke(
            rss_reader.main,
            ["--config", str(config), "--validate-all", "--no-cache"],
        )

    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Hot :fire: [/usr]" in buf.getvalue()
