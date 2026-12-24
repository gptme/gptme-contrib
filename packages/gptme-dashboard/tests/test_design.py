"""Design system and overview layout of the generated site."""

import re
from pathlib import Path

import pytest

from gptme_dashboard.generate import generate, scan_readme, text_excerpt


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "lessons" / "workflow").mkdir(parents=True)
    (ws / "gptme.toml").write_text('[agent]\nname = "TestAgent"\n')
    (ws / "lessons" / "workflow" / "a-lesson.md").write_text("# A Lesson\n\nBody.\n")
    return ws


def test_generate_writes_shared_stylesheet_and_theme_init(workspace: Path, tmp_path: Path):
    """Every page links the shared sheet; the theme is applied from <head> before paint."""
    output = tmp_path / "site"
    generate(workspace, output)

    css = (output / "assets" / "dashboard.css").read_text()
    # Light by default, dark by media query, explicit data-theme override both ways.
    assert "@media (prefers-color-scheme: dark)" in css
    assert ':root:not([data-theme="light"])' in css
    assert ':root[data-theme="dark"]' in css
    # Legacy token names stay public: downstream hosts map their palettes onto them.
    for token in (
        "--bg",
        "--surface",
        "--border",
        "--text",
        "--text-dim",
        "--accent",
        "--accent-dim",
        "--code-bg",
        "--green",
        "--red",
        "--orange",
    ):
        assert f"  {token}:" in css, token

    html = (output / "index.html").read_text()
    head = html.split("</head>", 1)[0]
    assert "localStorage.getItem" in head
    assert head.index("localStorage.getItem") < head.index("assets/dashboard.css")
    assert 'id="theme-toggle"' in html


def test_codesize_section_comes_after_workspace_content(workspace: Path, tmp_path: Path):
    """Code size is a maintainer report: it renders after the workspace content."""
    (workspace / "README.md").write_text("# Agent\n\nAbout this agent.\n")
    codesize = {
        "warnings": [],
        "thresholds": [1500],
        "over_threshold": {"1500": []},
        "largest": [],
        "packages": [],
        "ci_packages_supplied": False,
        "dependent_repo_count": 0,
        "trend_weeks": [],
    }
    output = tmp_path / "site"
    generate(workspace, output, codesize=codesize)
    html = (output / "index.html").read_text()
    pos = {
        sid: html.index(f'<section id="{sid}"')
        for sid in ("about", "guidance", "packages", "plugins", "codesize")
    }
    assert pos["about"] < pos["guidance"] < pos["packages"] < pos["plugins"] < pos["codesize"]


def test_text_excerpt_skips_badges_headings_and_code():
    text = (
        "---\ntitle: x\n---\n"
        "# Title\n\n"
        "[![badge](https://img.shields.io/x.svg)](https://example.com) <!--template-->\n\n"
        "> [!NOTE]\n> This is **the** [first](https://e.com) prose.\n\n"
        "```sh\nrm -rf /\n```\n"
        "- second line\n"
    )
    assert text_excerpt(text) == "This is the first prose. second line"
    long = text_excerpt("word " * 200, limit=50)
    assert len(long) == 50 and long.endswith("…")


def test_readme_preview_skips_badge_lines(tmp_path: Path):
    (tmp_path / "README.md").write_text(
        "# Agent\n\n[![ci](https://x/badge.svg)](https://x) <!--template-->\n\nThe real description.\n"
    )
    assert scan_readme(tmp_path)["preview"] == "The real description."


def test_readme_preview_is_the_first_paragraph(tmp_path: Path):
    """The preview stops at the first paragraph, not at 300 characters (#3721)."""
    (tmp_path / "README.md").write_text(
        "# Agent\n\nShort description\nwrapped.\n\n## Setup\n\n- clone the repo\n- run make\n"
    )
    assert scan_readme(tmp_path)["preview"] == "Short description wrapped."
    # Other excerpts still read past the first paragraph.
    assert text_excerpt("One.\n\nTwo.") == "One. Two."


def test_readme_preview_skips_setext_headings(tmp_path: Path):
    """`Title` over `=====` is a heading, not the first paragraph (#3729)."""
    (tmp_path / "README.md").write_text("Project\n=======\n\nA tool that does X.\n\nSetup\n-----\n")
    assert scan_readme(tmp_path)["preview"] == "A tool that does X."
    (tmp_path / "README.md").write_text("Project\n---\n\nA tool that does Y.\n")
    assert scan_readme(tmp_path)["preview"] == "A tool that does Y."
    assert text_excerpt("Title\n=====\nBody.") == "Body."
    # A multi-line heading paragraph goes whole.
    assert (
        text_excerpt("Fast agent toolkit\nfor your shell.\n---\n\nReal description.")
        == "Real description."
    )


def test_setext_scan_is_linear_on_a_long_wrapped_paragraph(tmp_path: Path):
    """The real README caller must handle long non-heading paragraphs (#3729)."""
    import subprocess
    import sys

    text = "\n".join("word " * 14 for _ in range(12000)) + "\n\nNext."
    (tmp_path / "README.md").write_text(text)
    # Bound a regression in a child so a quadratic scan cannot hang the suite.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from gptme_dashboard.generate import scan_readme; "
            "print(scan_readme(Path(__import__('sys').argv[1]))['preview'])",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert result.stdout.strip() == text_excerpt("word " * 100, limit=300)


def test_core_file_excerpts_are_opt_in(workspace: Path, tmp_path: Path):
    """Core files can be private notes: excerpts only with [dashboard] core_file_excerpts."""
    (workspace / "ABOUT.md").write_text("# About\n\nA secret-ish description of the agent.\n")
    (workspace / "gptme.toml").write_text('[prompt]\nfiles = ["ABOUT.md", "../outside.md"]\n')
    (tmp_path / "outside.md").write_text("must never be read\n")

    out = tmp_path / "off"
    data = generate(workspace, out)
    assert data["core_file_excerpts"] == {}
    assert "secret-ish" not in (out / "index.html").read_text()

    (workspace / "gptme.toml").write_text(
        '[prompt]\nfiles = ["ABOUT.md", "../outside.md"]\n\n[dashboard]\ncore_file_excerpts = true\n'
    )
    out = tmp_path / "on"
    data = generate(workspace, out)
    assert data["core_file_excerpts"] == {"ABOUT.md": "A secret-ish description of the agent."}
    html = (out / "index.html").read_text()
    assert '<td class="excerpt" title="A secret-ish description of the agent.">' in html


def test_journal_preview_stays_last_cell_of_its_row(workspace: Path, tmp_path: Path):
    """Hosts that publish the site post-process journal rows and blank the LAST cell
    (the preview) for entries that did not opt into export. Keep that shape."""
    (workspace / "journal" / "2026-03-13").mkdir(parents=True)
    (workspace / "journal" / "2026-03-13" / "session.md").write_text("Private preview text.\n")
    output = tmp_path / "site"
    generate(workspace, output)
    html = (output / "index.html").read_text()
    row = re.search(
        r"<tr[^>]*>(?:(?!</tr>).)*journal/2026-03-13/session\.html.*?</tr>", html, re.DOTALL
    )
    assert row is not None
    cells = re.findall(r"<td\b[^>]*>.*?</td>", row.group(0), re.DOTALL)
    assert "Private preview text." in cells[-1]


def test_phone_stack_wraps_long_names_instead_of_clipping(workspace: Path, tmp_path: Path):
    """In the phone layout every link in a stacked row stays inside the viewport.

    `scrollWidth <= innerWidth` alone is not enough: the page-level overflow
    containment clips a too-wide cell without scrolling the document.
    """
    import functools
    import http.server
    import socketserver
    import threading

    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    long_name = "monitoring-dashboard-theme-and-downstream-compatibility-verification"
    (workspace / "journal" / "2026-12-21").mkdir(parents=True)
    (workspace / "journal" / "2026-12-21" / f"{long_name}.md").write_text("Notes.\n")
    (workspace / "tasks").mkdir()
    (workspace / "tasks" / "t.md").write_text(
        "---\nstate: active\n---\n# " + "A very long task title that has to wrap " * 3 + "\n"
    )
    output = tmp_path / "site"
    generate(workspace, output)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

    server = socketserver.TCPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(output))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except PlaywrightError as exc:  # no browser binaries installed
                pytest.skip(f"chromium unavailable: {exc}")
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/index.html")
            overflow = page.evaluate(
                """() => [...document.querySelectorAll('table.stack td a')]
                    .map(a => [a.textContent.trim(), a.getBoundingClientRect().right])
                    .filter(([, right]) => right > window.innerWidth)"""
            )
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    assert overflow == [], f"links clipped at 390px: {overflow}"
