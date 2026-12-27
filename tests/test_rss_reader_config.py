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
