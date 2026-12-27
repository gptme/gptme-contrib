"""Regression tests for YAML config loading and validation in scripts/rss_reader.py."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path
from unittest.mock import patch

import pytest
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


def test_load_config_invalid_yaml_exits_cleanly(tmp_path: Path) -> None:
    cfg_file = tmp_path / "bad.yaml"
    cfg_file.write_text("domains: [unclosed\n", encoding="utf-8")
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.load_config(cfg_file)

    assert exc_info.value.code == 1
    assert "Failed to load config file" in buf.getvalue()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "# only a comment\n",
        "- item1\n- item2\n",
        "just a string\n",
    ],
)
def test_load_config_non_mapping_yaml_exits_cleanly(
    tmp_path: Path, content: str
) -> None:
    cfg_file = tmp_path / "non_mapping.yaml"
    cfg_file.write_text(content, encoding="utf-8")
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.load_config(cfg_file)

    assert exc_info.value.code == 1
    assert "expected a YAML mapping" in buf.getvalue()


def test_load_config_directory_path_exits_cleanly(tmp_path: Path) -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.load_config(tmp_path)

    assert exc_info.value.code == 1
    assert "Failed to load config file" in buf.getvalue()


def test_load_config_invalid_utf8_exits_cleanly(tmp_path: Path) -> None:
    cfg_file = tmp_path / "binary.yaml"
    cfg_file.write_bytes(b"\xff\xfe\x00invalid")
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.load_config(cfg_file)

    assert exc_info.value.code == 1
    assert "Failed to load config file" in buf.getvalue()


def test_get_feeds_for_domain_numeric_domain_key_in_error_message() -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_feeds_for_domain({"domains": {2600: None}}, "ai")

    assert exc_info.value.code == 1
    assert "Available domains: 2600" in buf.getvalue()


def test_get_feeds_for_domain_null_domains_exits_cleanly() -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_feeds_for_domain({"domains": None}, "ai")

    assert exc_info.value.code == 1
    assert "Domain 'ai' not found in config" in buf.getvalue()


def test_get_feeds_for_domain_non_mapping_domains_exits_cleanly() -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_feeds_for_domain({"domains": ["ai"]}, "ai")

    assert exc_info.value.code == 1
    assert "Invalid 'domains' section" in buf.getvalue()


def test_get_feeds_for_domain_non_mapping_domain_entry_exits_cleanly() -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_feeds_for_domain({"domains": {"ai": "invalid"}}, "ai")

    assert exc_info.value.code == 1
    assert "Invalid config for domain 'ai'" in buf.getvalue()


def test_get_feeds_for_domain_non_list_sources_exits_cleanly() -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_feeds_for_domain(
                {"domains": {"ai": {"sources": "not-a-list"}}}, "ai"
            )

    assert exc_info.value.code == 1
    assert "Invalid 'sources' for domain 'ai'" in buf.getvalue()


@pytest.mark.parametrize(
    "bad_source",
    [
        "not-a-dict",
        {"name": "Only Name"},
        {"url": "https://example.com/rss"},
        {"name": "A", "url": None},
        {"name": "A", "url": ""},
        {"name": "A", "url": "   "},
        {"name": "A", "url": 123},
        {"name": None, "url": "https://example.com/rss"},
        {"name": ["A"], "url": "https://example.com/rss"},
        {"name": {"a": 1}, "url": "https://example.com/rss"},
    ],
)
def test_get_feeds_for_domain_malformed_source_exits_cleanly(
    bad_source: object,
) -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_feeds_for_domain(
                {"domains": {"ai": {"sources": [bad_source]}}}, "ai"
            )

    assert exc_info.value.code == 1
    assert "Invalid source entry in domain 'ai'" in buf.getvalue()


def test_get_feeds_for_domain_allows_numeric_source_name() -> None:
    cfg = {
        "domains": {
            "security": {
                "sources": [{"name": 2600, "url": "https://example.com/2600.xml"}]
            }
        }
    }
    assert rss_reader.get_feeds_for_domain(cfg, "security") == {
        2600: "https://example.com/2600.xml"
    }


def test_keywords_null_treated_as_empty() -> None:
    cfg = {
        "domains": {
            "ai": {
                "sources": [
                    {
                        "name": "Example AI",
                        "url": "https://example.com/ai.xml",
                        "keywords": None,
                    }
                ]
            }
        }
    }
    assert rss_reader.get_all_tags(cfg) == {}
    assert rss_reader.get_feeds_by_tags(cfg, ["llm"]) == {}
    assert rss_reader.format_by_tag_groups([], cfg) == ""


@pytest.mark.parametrize("bad_keywords", ["llm", 123, [123]])
def test_invalid_keywords_exits_cleanly(bad_keywords: object) -> None:
    cfg = {
        "domains": {
            "ai": {
                "sources": [
                    {
                        "name": "Example AI",
                        "url": "https://example.com/ai.xml",
                        "keywords": bad_keywords,
                    }
                ]
            }
        }
    }
    for fn in (
        lambda: rss_reader.get_all_tags(cfg),
        lambda: rss_reader.get_feeds_by_tags(cfg, ["llm"]),
        lambda: rss_reader.format_by_tag_groups([], cfg),
    ):
        console, buf = _capture_console()
        with patch.object(rss_reader, "console", console):
            with pytest.raises(SystemExit) as exc_info:
                fn()
        assert exc_info.value.code == 1
        assert "Invalid 'keywords' for source 'Example AI'" in buf.getvalue()


@pytest.mark.parametrize(
    "cfg",
    [
        {"domains": None},
        {"domains": {"ai": None}},
        {"domains": {"ai": {"sources": None}}},
    ],
)
def test_format_helpers_handle_null_sections(cfg: dict[str, object]) -> None:
    assert rss_reader.format_multi_feed_output({"Example AI": object()}, cfg) == ""
    assert rss_reader.format_by_tag_groups([], cfg) == ""


def test_get_all_feeds_handles_null_domains_and_sources() -> None:
    assert rss_reader.get_all_feeds({"domains": None}) == {}
    assert rss_reader.get_all_feeds({"domains": {"ai": None}}) == {}
    assert rss_reader.get_all_feeds({"domains": {"ai": {"sources": None}}}) == {}


def test_get_all_feeds_invalid_domains_exits_cleanly() -> None:
    console, buf = _capture_console()

    with patch.object(rss_reader, "console", console):
        with pytest.raises(SystemExit) as exc_info:
            rss_reader.get_all_feeds({"domains": "invalid"})

    assert exc_info.value.code == 1
    assert "Invalid 'domains' section" in buf.getvalue()


def test_valid_config_still_works(tmp_path: Path) -> None:
    cfg_file = tmp_path / "feeds.yaml"
    cfg_file.write_text(
        "domains:\n"
        "  ai:\n"
        "    sources:\n"
        "      - name: Example AI\n"
        "        url: https://example.com/ai.xml\n"
        "        keywords: [LLM, Agents]\n",
        encoding="utf-8",
    )

    cfg = rss_reader.load_config(cfg_file)
    assert rss_reader.get_feeds_for_domain(cfg, "ai") == {
        "Example AI": "https://example.com/ai.xml"
    }
    assert rss_reader.get_all_feeds(cfg) == {"Example AI": "https://example.com/ai.xml"}
    assert rss_reader.get_all_tags(cfg) == {
        "llm": ["Example AI"],
        "agents": ["Example AI"],
    }
    assert rss_reader.get_feeds_by_tags(cfg, ["llm"]) == {
        "Example AI": "https://example.com/ai.xml"
    }


def test_list_tags_info_and_apply_filters_handle_numeric_source_names() -> None:
    cfg = {
        "domains": {
            "security": {
                "sources": [
                    {
                        "name": 2600,
                        "url": "https://example.com/2600.xml",
                        "keywords": ["security"],
                    }
                ]
            }
        }
    }
    tags_info = rss_reader.list_tags_info(cfg)
    assert "security: 1 source" in tags_info
    assert "Sources: 2600" in tags_info

    entry = {"title": "Issue 1"}
    filtered = rss_reader.apply_filters([(None, 2600, entry)], None, "26")
    assert len(filtered) == 1
    assert filtered[0][1] == 2600


@pytest.mark.parametrize("yaml_key", ["~", "null"])
def test_null_domain_feed_survives_config_to_output(
    tmp_path: Path, yaml_key: str
) -> None:
    cfg_file = tmp_path / "feeds.yaml"
    cfg_file.write_text(
        f"domains:\n  {yaml_key}:\n"
        "    sources:\n"
        "      - name: Null Domain Feed\n"
        "        url: https://example.com/feed.xml\n"
        "        keywords: [news]\n",
        encoding="utf-8",
    )
    cfg = rss_reader.load_config(cfg_file)
    expected = {"Null Domain Feed": "https://example.com/feed.xml"}
    assert rss_reader.get_all_feeds(cfg) == expected
    assert rss_reader.get_feeds_by_tags(cfg, ["news"]) == expected
    feed = rss_reader.feedparser.parse(
        '<rss version="2.0"><channel><title>News</title><item>'
        "<title>Null Domain Entry</title><link>https://example.com/1</link>"
        "</item></channel></rss>"
    )
    feeds = {name: feed for name in expected}
    feeds["Unconfigured Feed"] = rss_reader.feedparser.parse(
        '<rss version="2.0"><channel><item><title>Unconfigured Entry</title>'
        "<link>https://example.com/unconfigured</link></item></channel></rss>"
    )
    output = rss_reader.format_multi_feed_output(feeds, cfg)
    assert "Null Domain Entry" in output
    assert "Unconfigured Entry" not in output


@pytest.mark.parametrize("domain_key", [0, "", False])
def test_format_multi_feed_output_handles_falsy_domain_keys(
    domain_key: object,
) -> None:
    cfg = {
        "domains": {
            domain_key: {
                "sources": [
                    {
                        "name": "Example Feed",
                        "url": "https://example.com/feed.xml",
                    }
                ]
            }
        }
    }

    class _Entry(dict):
        def __getattr__(self, name: str) -> object:
            return self[name]

    class _Feed:
        entries = [
            _Entry(
                title="Falsy Domain Entry",
                link="https://example.com/1",
                updated_parsed=None,
                published_parsed=None,
            )
        ]

    output = rss_reader.format_multi_feed_output({"Example Feed": _Feed()}, cfg)
    assert "Falsy Domain Entry" in output
