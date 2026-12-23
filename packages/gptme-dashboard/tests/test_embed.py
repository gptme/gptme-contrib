"""Hooks for hosts that embed the generated site in their own dashboard."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_dashboard.cli import main
from gptme_dashboard.generate import DATA_SCHEMA_VERSION, generate, generate_json


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "lessons" / "workflow").mkdir(parents=True)
    (ws / "lessons" / "workflow" / "a-lesson.md").write_text("# A Lesson\n\nBody.\n")
    (ws / "site" / "img").mkdir(parents=True)
    (ws / "site" / "explainer.html").write_text(
        "<html><head><title>Architecture &amp; flow</title>"
        '<meta name="description" content="How the parts fit."></head>'
        '<body><img src="img/diagram.svg"></body></html>'
    )
    (ws / "site" / "report.html").write_text("<h1>Weekly <em>report</em></h1>")
    (ws / "site" / "img" / "diagram.svg").write_text("<svg/>")
    (ws / "gptme.toml").write_text(
        '[agent]\nname = "Host Demo"\n\n[dashboard]\npages = ["site/*.html", "site/img/*"]\n'
    )
    return ws


def test_extra_pages_are_copied_and_listed(workspace: Path, tmp_path: Path):
    out = tmp_path / "out"
    data = generate(workspace, out)

    assert data["extra_pages"] == [
        {
            "title": "Architecture & flow",
            "description": "How the parts fit.",
            "page_url": "site/explainer.html",
        },
        {"title": "Weekly report", "description": "", "page_url": "site/report.html"},
    ]
    # Same relative layout, so the pages' own relative links keep working.
    assert (out / "site" / "explainer.html").read_text() == (
        workspace / "site" / "explainer.html"
    ).read_text()
    assert (out / "site" / "img" / "diagram.svg").is_file()
    html = (out / "index.html").read_text()
    assert '<section id="pages">' in html
    assert '<a href="site/explainer.html">Architecture &amp; flow</a>' in html
    assert html.index('href="#pages"') < html.index('href="#guidance"')


def test_extra_pages_stay_inside_workspace_and_off_generated_paths(
    workspace: Path, tmp_path: Path, capsys
):
    (tmp_path / "secret.html").write_text("<title>secret</title>")
    (workspace / "site" / "escape.html").symlink_to(tmp_path / "secret.html")
    (workspace / "tasks").mkdir()
    (workspace / "tasks" / "notes.html").write_text("<title>clash</title>")
    (workspace / "gptme.toml").write_text(
        '[dashboard]\npages = ["../*.html", "/etc/*", "site/*.html", "tasks/*.html", 3]\n'
    )
    out = tmp_path / "out"
    data = generate(workspace, out)

    urls = [p["page_url"] for p in data["extra_pages"]]
    assert urls == ["site/explainer.html", "site/report.html"]
    assert not (out / "site" / "escape.html").exists()
    assert not (out / "secret.html").exists()
    assert not (out / "tasks" / "notes.html").exists()
    err = capsys.readouterr().err
    assert "'../*.html'" in err and "'/etc/*'" in err
    assert "tasks/notes.html would overwrite generated output" in err


def test_host_stylesheet_header_and_theme_key(workspace: Path, tmp_path: Path):
    css = tmp_path / "host.css"
    css.write_text(":root { --accent: #c8621a; }\n")
    out = tmp_path / "out"
    generate(
        workspace,
        out,
        stylesheets=[css],
        header_html='<nav class="host-nav"><a href="/">home</a></nav><!--host-nav-->',
        theme_key="host-theme",
    )
    assert (out / "assets" / "host-0.css").read_text() == css.read_text()

    for page, prefix in (("index.html", ""), ("lessons/workflow/a-lesson.html", "../../")):
        html = (out / page).read_text()
        builtin = html.index(f'href="{prefix}assets/dashboard.css"')
        host = html.index(f'href="{prefix}assets/host-0.css"')
        assert builtin < host < html.index("</head>"), page
        # The partial is emitted verbatim (markers survive for the host to fill),
        # at the top of the page and before any page content.
        body = html.split("<body>", 1)[1]
        assert '<div class="host-header"><nav class="host-nav">' in body
        assert body.index("<!--host-nav-->") < body.index('class="topbar"')
        assert 'var KEY = "host-theme";' in html


def test_defaults_add_no_host_markup(workspace: Path, tmp_path: Path):
    out = tmp_path / "out"
    generate(workspace, out)
    html = (out / "index.html").read_text()
    assert "host-header" not in html.split("</head>", 1)[1]
    assert "assets/host-" not in html
    assert 'var KEY = "gptme-dashboard-theme";' in html


def test_data_json_has_schema_version(workspace: Path):
    data = json.loads(generate_json(workspace))
    assert data["schema_version"] == DATA_SCHEMA_VERSION == 1
    assert data["extra_pages"][0]["page_url"] == "site/explainer.html"


def test_cli_embedding_flags(workspace: Path, tmp_path: Path):
    css = tmp_path / "host.css"
    css.write_text(":root { --bg: #000; }\n")
    header = tmp_path / "header.html"
    header.write_text("<!--host-nav-->")
    out = tmp_path / "out"
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "generate",
            "--workspace",
            str(workspace),
            "--output",
            str(out),
            "--base-url",
            "-",
            "--stylesheet",
            str(css),
            "--header-file",
            str(header),
            "--theme-key",
            "erbot-theme",
        ],
    )
    assert result.exit_code == 0, result.output
    html = (out / "index.html").read_text()
    assert "assets/host-0.css" in html and "<!--host-nav-->" in html
    assert 'var KEY = "erbot-theme";' in html

    bad = runner.invoke(
        main,
        ["generate", "--workspace", str(workspace), "--output", str(out), "--theme-key", "a b"],
    )
    assert bad.exit_code == 2
    assert "--theme-key" in bad.output


def test_cli_page_flag_adds_to_toml_pages(workspace: Path, tmp_path: Path):
    """A host can declare pages without a gptme.toml in the workspace."""
    (workspace / "gptme.toml").unlink()
    out = tmp_path / "out"
    result = CliRunner().invoke(
        main,
        [
            "generate",
            "--workspace",
            str(workspace),
            "--output",
            str(out),
            "--base-url",
            "-",
            "--page",
            "site/report.html",
            "--page",
            "site/img/*",
        ],
    )
    assert result.exit_code == 0, result.output
    data = json.loads((out / "data.json").read_text())
    assert [p["page_url"] for p in data["extra_pages"]] == ["site/report.html"]
    assert (out / "site" / "img" / "diagram.svg").is_file()
    assert not (out / "site" / "explainer.html").exists()
    assert '<a href="site/report.html">Weekly report</a>' in (out / "index.html").read_text()


def test_cli_page_flag_in_stdout_json_mode(workspace: Path):
    """`--json` without `--output` lists `--page` matches too."""
    (workspace / "gptme.toml").unlink()
    result = CliRunner().invoke(
        main, ["generate", "--workspace", str(workspace), "--json", "--page", "site/report.html"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [p["page_url"] for p in data["extra_pages"]] == ["site/report.html"]


def test_broad_page_glob_does_not_republish_the_output(workspace: Path, tmp_path: Path):
    """`**/*.html` must not pick up the previous build (default `_site` or --output)."""
    (workspace / "gptme.toml").write_text('[dashboard]\npages = ["**/*.html"]\n')
    custom = workspace / "build" / "site"
    for out in (workspace / "_site", custom):
        generate(workspace, out)
        data = generate(workspace, out)  # second run sees the first run's pages
        urls = sorted(p["page_url"] for p in data["extra_pages"])
        assert urls == ["site/explainer.html", "site/report.html"], out
        assert not (out / out.relative_to(workspace)).exists()


def test_meta_description_any_attribute_order_and_quotes(workspace: Path, tmp_path: Path):
    (workspace / "site" / "explainer.html").write_text(
        "<title>A</title><meta content=\"Weekly summary\" name='description'>"
    )
    (workspace / "site" / "report.html").write_text(
        '<title>B</title><meta name="description" content="It\'s ready">'
    )
    data = generate(workspace, tmp_path / "out")
    assert [p["description"] for p in data["extra_pages"]] == ["Weekly summary", "It's ready"]


def test_extra_page_url_is_quoted(workspace: Path, tmp_path: Path):
    """A page name with URL syntax stays a relative link to that file (#3721)."""
    (workspace / "site" / "javascript:alert(1).html").write_text("<title>x</title>")
    (workspace / "site" / "notes#1.html").write_text("<title>n</title>")
    out = tmp_path / "out"
    data = generate(workspace, out)
    urls = {p["title"]: p["page_url"] for p in data["extra_pages"]}
    # data.json keeps the raw workspace-relative path; only the href is quoted.
    assert urls["x"] == "site/javascript:alert(1).html"
    assert urls["n"] == "site/notes#1.html"
    html_out = (out / "index.html").read_text()
    assert 'href="site/javascript%3Aalert%281%29.html"' in html_out
    # The copied file keeps its real name; the link resolves to it.
    assert (out / "site" / "notes#1.html").is_file()
    assert 'href="site/notes%231.html"' in (out / "index.html").read_text()


def test_generated_names_are_compared_case_insensitively(workspace: Path, tmp_path: Path, capsys):
    """On APFS/NTFS `Index.html` or `Assets/` would overwrite generated output (#3721)."""
    (workspace / "Index.html").write_text("<title>clash</title>")
    (workspace / "Assets").mkdir()
    (workspace / "Assets" / "x.html").write_text("<title>clash</title>")
    (workspace / "gptme.toml").write_text(
        '[dashboard]\npages = ["Index.html", "Assets/*.html", "site/report.html"]\n'
    )
    data = generate(workspace, tmp_path / "out")
    assert [p["page_url"] for p in data["extra_pages"]] == ["site/report.html"]
    err = capsys.readouterr().err
    assert "Index.html would overwrite generated output" in err
    assert "Assets/x.html would overwrite generated output" in err


def test_earlier_build_elsewhere_in_workspace_is_not_listed(workspace: Path, tmp_path: Path):
    """A build written to another output path is skipped, in the stdout path too (#3721)."""
    (workspace / "gptme.toml").write_text('[dashboard]\npages = ["**/*.html"]\n')
    # An earlier CLI run to another output path (the CLI writes data.json too).
    earlier = workspace / "build" / "site"
    result = CliRunner().invoke(
        main, ["generate", "--workspace", str(workspace), "--output", str(earlier)]
    )
    assert result.exit_code == 0, result.output
    assert (earlier / "data.json").is_file()
    expected = ["site/explainer.html", "site/report.html"]

    listed = json.loads(generate_json(workspace))["extra_pages"]
    assert sorted(p["page_url"] for p in listed) == expected
    data = generate(workspace, tmp_path / "out")
    assert sorted(p["page_url"] for p in data["extra_pages"]) == expected
    assert not (tmp_path / "out" / "build").exists()


def test_earlier_library_build_without_data_json_is_not_listed(workspace: Path, tmp_path: Path):
    """generate() writes no data.json; its assets/dashboard.css still marks a build (#3729)."""
    (workspace / "gptme.toml").write_text('[dashboard]\npages = ["**/*.html"]\n')
    earlier = workspace / "build" / "site"
    generate(workspace, earlier)
    assert not (earlier / "data.json").exists()
    data = generate(workspace, tmp_path / "out")
    assert sorted(p["page_url"] for p in data["extra_pages"]) == [
        "site/explainer.html",
        "site/report.html",
    ]
    assert not (tmp_path / "out" / "build").exists()


def test_a_page_dir_with_unrelated_data_json_is_still_listed(workspace: Path, tmp_path: Path):
    """Only a data.json with `schema_version` marks a build."""
    (workspace / "site" / "data.json").write_text('{"rows": []}')
    data = generate(workspace, tmp_path / "out")
    assert [p["page_url"] for p in data["extra_pages"]] == [
        "site/explainer.html",
        "site/report.html",
    ]
