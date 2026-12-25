#!/usr/bin/env python3
"""
CLI for gptme-wrapped - run analytics without loading into gptme.

Usage:
    gptme-wrapped [command] [options]

Commands:
    page        Write the year as a page and open it (default)
    report      Show the report as text
    stats       Show raw statistics as JSON
    heatmap     Show activity heatmap
    export      Export to file (json/csv/html)
"""

import json
import logging
import os
import sys
import webbrowser
from pathlib import Path

import click


@click.group(invoke_without_command=True)
@click.pass_context
def main(ctx: click.Context) -> None:
    """gptme Wrapped - Year-end analytics for your gptme usage."""
    # Old logs hold malformed tool calls; the parser's warnings are not for this reader.
    # Restored on exit, so a caller in the same process keeps its logging.
    gptme_log = logging.getLogger("gptme")
    level = gptme_log.level
    gptme_log.setLevel(logging.CRITICAL)
    ctx.call_on_close(lambda: gptme_log.setLevel(level))
    if ctx.invoked_subcommand is None:
        ctx.invoke(page)


def _has_browser() -> bool:
    """Without a display, `webbrowser` would start a text browser in the terminal."""
    if sys.platform in ("darwin", "win32"):
        return True
    return any(os.environ.get(v) for v in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"))


@main.command()
@click.argument("year", type=int, required=False, default=None)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False, path_type=Path),
    help="File to write (default: gptme-wrapped-YEAR.html here)",
)
@click.option("--open/--no-open", "open_page", default=True, help="Open the browser")
def page(
    year: int | None = None, output: Path | None = None, open_page: bool = True
) -> None:
    """Write the year as a page and open it in the browser."""
    from .page import render_page
    from .stats import wrapped_stats

    stats = wrapped_stats(year)
    output = (output or Path(f"gptme-wrapped-{stats['year']}.html")).resolve()
    try:
        output.write_text(render_page(stats), encoding="utf-8")
    except OSError as e:
        raise click.ClickException(f"Can't write {output}: {e.strerror}") from e
    click.echo(f"{stats['conversations']:,} conversations in {stats['year']}: {output}")
    if open_page and _has_browser():
        webbrowser.open(output.as_uri())


@main.command()
@click.argument("year", type=int, required=False, default=None)
def report(year: int | None) -> None:
    """Show the report as text."""
    from .tools import wrapped_report

    print(wrapped_report(year))


@main.command()
@click.argument("year", type=int, required=False, default=None)
def stats(year: int | None) -> None:
    """Show raw statistics as JSON."""
    from .tools import wrapped_stats

    result = wrapped_stats(year)
    print(json.dumps(result, indent=2, default=str))


@main.command()
@click.argument("year", type=int, required=False, default=None)
def heatmap(year: int | None) -> None:
    """Show activity heatmap."""
    from .tools import wrapped_heatmap

    print(wrapped_heatmap(year))


@main.command()
@click.argument("year", type=int, required=False, default=None)
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["json", "csv", "html"]),
    default="json",
    help="Export format",
)
def export(year: int | None, fmt: str) -> None:
    """Export to file (json/csv/html)."""
    from .tools import wrapped_export

    print(wrapped_export(year, format=fmt))


if __name__ == "__main__":
    main()
