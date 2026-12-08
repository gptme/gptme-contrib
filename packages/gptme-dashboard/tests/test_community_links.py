"""Community extension links in the generated dashboard."""

import json
from html.parser import HTMLParser
from pathlib import Path

import pytest

from gptme_dashboard.generate import generate


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.hrefs.extend(value for key, value in attrs if key == "href" and value is not None)


@pytest.mark.parametrize("registry_path", ["docs/community_plugins.json", "community_plugins.json"])
def test_community_links_allow_only_http_and_https(tmp_path: Path, registry_path: str) -> None:
    allowed = [
        "https://github.com/example/plugin?tab=readme&view=1",
        "http://example.org/plugin",
        "HTTPS://example.org/plugin",
        "  https://example.org/trimmed  ",
    ]
    rejected = [
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        "\n\tjavascript:alert(1)",
        "java\nscript:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "file:///etc/hosts",
        "ftp://example.org/plugin",
        "//example.org/plugin",
        "/relative/plugin",
        "https:///missing-host",
        "https://[invalid",
        "",
        None,
        123,
    ]
    entries = [
        {
            "name": f"example/plugin-{index}",
            "url": url,
            "description": f"Description {index}",
            "topics": ["gptme-plugin"],
        }
        for index, url in enumerate(allowed + rejected)
    ]
    workspace = tmp_path / "workspace"
    registry = workspace / registry_path
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({"entries": entries}))

    output = tmp_path / "site"
    data = generate(workspace, output, base_url="-")
    rendered = (output / "index.html").read_text()
    links = _Links()
    links.feed(rendered)

    assert not any("alert(1)" in href or "msgbox(1)" in href for href in links.hrefs)
    for url in allowed:
        assert url.strip() in links.hrefs
    for index in range(len(allowed), len(entries)):
        assert f"<strong>example/plugin-{index}</strong>" in rendered
        assert f"Description {index}" in rendered
        assert data["community_plugins"][index]["url"] == ""
    assert len(data["community_plugins"]) == len(entries)


@pytest.mark.parametrize("malformed", [None, 42, "url", ["url"]])
def test_malformed_entry_does_not_hide_other_extensions(tmp_path: Path, malformed: object) -> None:
    entry = {"name": "example/valid", "url": "https://example.org/plugin"}
    (tmp_path / "community_plugins.json").write_text(json.dumps({"entries": [malformed, entry]}))

    output = tmp_path / "site"
    data = generate(tmp_path, output, base_url="-")

    assert data["community_plugins"] == [malformed, entry]
    rendered = (output / "index.html").read_text()
    assert 'href="https://example.org/plugin"' in rendered
    assert "example/valid" in rendered
