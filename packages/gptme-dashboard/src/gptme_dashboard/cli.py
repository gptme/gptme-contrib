"""CLI for gptme-dashboard."""

import json
import subprocess
import sys
import re
from pathlib import Path

import click


class DefaultGroup(click.Group):
    """Click group that defaults to 'generate' when no subcommand is given.

    This preserves backward compatibility: ``gptme-dashboard --workspace .``
    still works and maps to ``gptme-dashboard generate --workspace .``.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # If no args or first arg looks like an option (not a subcommand), prepend 'generate'
        if not args or (args[0].startswith("-") and args[0] not in ("--help", "-h")):
            args = ["generate"] + list(args)
        elif args[0] not in self.commands and args[0] not in ("--help", "-h"):
            args = ["generate"] + list(args)
        return super().parse_args(ctx, args)  # type: ignore[no-any-return]


@click.group(cls=DefaultGroup)
def main() -> None:
    """Dashboard generator and server for gptme workspaces."""


@main.command()
@click.option(
    "--workspace",
    type=click.Path(exists=True),
    default=".",
    show_default=True,
    help="Path to gptme workspace.",
)
@click.option(
    "--output",
    type=click.Path(),
    default=None,
    help="Output directory (default: <workspace>/_site). Generates both index.html and data.json.",
)
@click.option(
    "--templates",
    type=click.Path(),
    default=None,
    help="Custom Jinja2 template directory.",
)
@click.option(
    "--json",
    "print_json",
    is_flag=True,
    default=False,
    help="Print JSON data dump to stdout. Without --output, skips HTML generation.",
)
@click.option(
    "--sessions/--no-sessions",
    default=False,
    show_default=True,
    help=(
        "Scan recent agent sessions via gptme-sessions and include them in the "
        "dashboard.  Requires the gptme-sessions package to be installed."
    ),
)
@click.option(
    "--sessions-days",
    type=click.IntRange(min=1),
    default=30,
    show_default=True,
    help="Number of days back to scan for sessions (used with --sessions).",
)
@click.option(
    "--base-url",
    default="",
    help=(
        "Base URL for sitemap.xml generation (e.g. https://owner.github.io/repo/). "
        "Auto-detected from GitHub remote when omitted. "
        "Pass '-' to suppress sitemap generation."
    ),
)
@click.option(
    "--include-terminal-tasks",
    is_flag=True,
    default=False,
    help=(
        "Include done/cancelled tasks in the output. "
        "By default they are omitted to keep the initial payload small; "
        "their detail pages are always generated."
    ),
)
@click.option(
    "--task-stores-from-env",
    is_flag=True,
    help=(
        "Explicitly include named stores from GPTODO_TASKS_PATH. "
        "May include private tasks outside --workspace; check before publishing."
    ),
)
@click.option(
    "--codesize", "include_codesize", is_flag=True, help="Include the code-size section and trend."
)
@click.option(
    "--dependent-repo",
    "dependent_repos",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Count declared dependents in this agent checkout (repeatable, requires --codesize).",
)
@click.option(
    "--dependent-counts",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "Pre-scanned dependent counts: JSON {repos_scanned, counts} from an agent "
        "workspace (requires --codesize; mutually exclusive with --dependent-repo)."
    ),
)
@click.option(
    "--ci-packages",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON array of package directories selected by CI (requires --codesize).",
)
@click.option(
    "--stylesheet",
    "stylesheets",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "Host stylesheet linked after the built-in one on every page, e.g. to "
        "override the colour tokens (repeatable)."
    ),
)
@click.option(
    "--header-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Trusted HTML partial placed at the top of every page (e.g. the host's nav).",
)
@click.option(
    "--page",
    "pages",
    multiple=True,
    help=(
        "Glob (relative to the workspace) of hand-made pages to publish and list on "
        "the overview, in addition to [dashboard] pages (repeatable)."
    ),
)
@click.option(
    "--theme-key",
    default="",
    help="localStorage key for the light/dark choice, to share it with the host page.",
)
@click.option(
    "--cache-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help=(
        "Keep rendered Markdown in this folder, so that the next build only renders what "
        "changed. Entries a build does not use are deleted. Off by default."
    ),
)
def generate(
    workspace: str,
    output: str | None,
    templates: str | None,
    print_json: bool,
    sessions: bool,
    sessions_days: int,
    base_url: str,
    include_terminal_tasks: bool,
    task_stores_from_env: bool,
    include_codesize: bool,
    dependent_repos: tuple[Path, ...],
    dependent_counts: Path | None,
    ci_packages: Path | None,
    stylesheets: tuple[Path, ...],
    header_file: Path | None,
    pages: tuple[str, ...],
    theme_key: str,
    cache_dir: Path | None,
) -> None:
    """Generate a static dashboard and JSON data dump for a gptme workspace."""
    from gptme_dashboard.generate import generate as do_generate
    from gptme_dashboard.generate import generate_json
    from gptme_dashboard.task_stores import TaskStoreConfigError

    from gptme_dashboard.embed import _THEME_KEY_RE

    if theme_key and not _THEME_KEY_RE.match(theme_key):
        raise click.BadParameter(f"must match {_THEME_KEY_RE.pattern}", param_hint="--theme-key")

    ws = Path(workspace)
    tmpl = Path(templates) if templates is not None else None
    omit_terminal = not include_terminal_tasks

    if not include_codesize and (dependent_repos or dependent_counts or ci_packages is not None):
        raise click.UsageError(
            "--dependent-repo, --dependent-counts and --ci-packages require --codesize"
        )
    codesize_data = None
    if include_codesize:
        from gptme_dashboard.codesize_section import collect_codesize_section

        matrix = None
        if ci_packages is not None:
            try:
                names = json.loads(ci_packages.read_text(encoding="utf-8"))
                if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                    raise ValueError("expected an array of package directory names")
                matrix = set(names)
            except (OSError, ValueError) as exc:
                raise click.BadParameter(str(exc), param_hint="--ci-packages") from exc
        counts = None
        if dependent_counts is not None:
            from gptme_dashboard.codesize_section import load_dependent_counts

            try:
                counts = load_dependent_counts(dependent_counts)
            except ValueError as exc:
                raise click.BadParameter(str(exc), param_hint="--dependent-counts") from exc
        try:
            codesize_data = collect_codesize_section(
                ws, agent_repos=dependent_repos, ci_packages=matrix, dependent_counts=counts
            )
        except (OSError, ValueError) as exc:
            raise click.ClickException(f"Code-size section: {exc}") from exc

    try:
        if print_json and output is None:
            # Stdout-only JSON mode (for piping to jq, CI artifacts, etc.)
            click.echo(
                generate_json(
                    ws,
                    include_sessions=sessions,
                    sessions_days=sessions_days,
                    omit_terminal_tasks=omit_terminal,
                    codesize=codesize_data,
                    task_stores_from_env=task_stores_from_env,
                    pages=pages,
                )
            )
            return

        out = Path(output) if output is not None else ws / "_site"
        data = do_generate(
            ws,
            out,
            tmpl,
            include_sessions=sessions,
            sessions_days=sessions_days,
            base_url=base_url,
            omit_terminal_tasks=omit_terminal,
            codesize=codesize_data,
            task_stores_from_env=task_stores_from_env,
            stylesheets=stylesheets,
            header_html=header_file.read_text(encoding="utf-8") if header_file else "",
            theme_key=theme_key,
            pages=pages,
            cache_dir=cache_dir,
        )
        json_str = generate_json(ws, out, _data=data)
    except TaskStoreConfigError as exc:
        raise click.UsageError(str(exc)) from exc

    if print_json:
        sys.stdout.write(json_str + "\n")


@main.command()
@click.option(
    "--repo",
    "repo",
    type=click.Path(exists=True, file_okay=False),
    default=".",
    show_default=True,
    help="Repository (or workspace) to report on.",
)
@click.option(
    "--json",
    "print_json",
    is_flag=True,
    default=False,
    help="Print the report as JSON instead of markdown.",
)
@click.option(
    "--groups",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        "JSON file mapping path prefixes to group names, e.g. "
        '{"src/core": "core", "src/llm": "llm"}. Defaults to '
        "<repo>/codesize-groups.json when present."
    ),
)
@click.option(
    "--threshold",
    "thresholds",
    multiple=True,
    type=int,
    help=(
        "File-size threshold in lines to flag (repeatable). Default: 1500 and 3000, "
        "plus the threshold in <repo>/file-size-baseline.json when present."
    ),
)
@click.option(
    "--history-weeks",
    type=click.IntRange(min=0, max=104),
    default=8,
    show_default=True,
    help="Weekly git samples for the trend. 0 disables the history scan.",
)
@click.option(
    "--largest",
    type=click.IntRange(min=1),
    default=15,
    show_default=True,
    help="How many of the largest files and hotspots to list.",
)
@click.option("--code-only", is_flag=True, help="Exclude prose and configuration files.")
def codesize(
    repo: str,
    print_json: bool,
    groups: str | None,
    thresholds: tuple[int, ...],
    history_weeks: int,
    largest: int,
    code_only: bool,
) -> None:
    """Report where code is hard to understand, review or change.

    Leads with the largest source files, then over-threshold files, hotspots
    (size x churn), a per-group breakdown and a weekly trend sampled from git.
    """
    from gptme_dashboard.codesize import (
        DEFAULT_THRESHOLDS,
        build_report,
        parse_group_map,
        render_markdown,
    )

    group_map = None
    if groups is not None:
        try:
            group_map = parse_group_map(json.loads(Path(groups).read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise click.BadParameter(str(exc), param_hint="'--groups'") from exc

    report = build_report(
        Path(repo),
        group_map=group_map,
        thresholds=thresholds or DEFAULT_THRESHOLDS,
        history_weeks=history_weeks,
        largest_n=largest,
        code_only=code_only,
    )
    click.echo(report.to_json() if print_json else render_markdown(report))


@main.command()
@click.option(
    "--repo",
    "repo",
    type=click.Path(exists=True, file_okay=False),
    default=".",
    show_default=True,
    help="Git repository to scan.",
)
@click.option(
    "--json",
    "print_json",
    is_flag=True,
    default=False,
    help="Print the report as JSON instead of text.",
)
@click.argument("pathspecs", nargs=-1)
def deadcode(repo: str, print_json: bool, pathspecs: tuple[str, ...]) -> None:
    """Report unused-function candidates (needs the ``deadcode`` extra).

    PATHSPECS are git pathspecs selecting the tracked Python to scan together,
    e.g. ``scripts packages tests ':(exclude)packages/archive'``. Default: the
    whole repository. Candidates are not deletion proof.
    """
    try:
        from gptme_dashboard.deadcode import render_text, scan

        report = scan(Path(repo), pathspecs)
    except ModuleNotFoundError as exc:
        if exc.name != "vulture":
            raise
        raise click.ClickException(
            "deadcode needs vulture: pip install 'gptme-dashboard[deadcode]'"
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() or f"exit status {exc.returncode}"
        raise click.ClickException(f"git ls-files failed in {repo}: {detail}") from exc
    click.echo(json.dumps(report, indent=2) if print_json else render_text(report))


@main.command()
@click.option(
    "--workspace",
    type=click.Path(exists=True),
    default=".",
    show_default=True,
    help="Path to gptme workspace.",
)
@click.option(
    "--port",
    type=int,
    default=8042,
    show_default=True,
    help="Port to serve on.",
)
@click.option(
    "--host",
    type=str,
    default="127.0.0.1",
    show_default=True,
    help="Host to bind to.",
)
@click.option(
    "--allowed-host",
    "allowed_hosts",
    type=str,
    multiple=True,
    help=(
        "Extra hostname accepted in the Host header (repeatable), e.g. the name a "
        "reverse proxy serves the dashboard under. localhost, IP literals and a "
        "named --host are always accepted; other Host values get a 403 "
        "(DNS-rebinding protection)."
    ),
)
@click.option(
    "--output",
    type=click.Path(),
    default=None,
    help="Static site directory (default: <workspace>/_site).",
)
@click.option(
    "--org",
    "org_config",
    type=click.Path(exists=True),
    default=None,
    help=(
        "Path to org TOML config listing remote agent API endpoints. "
        "Enables /api/org aggregation endpoint and /org view page. "
        "Example: ~/.config/gptme/org.toml"
    ),
)
def serve(
    workspace: str,
    port: int,
    host: str,
    allowed_hosts: tuple[str, ...],
    output: str | None,
    org_config: str | None,
) -> None:
    """Serve the dashboard with live API endpoints.

    Generates the static site and serves it alongside API endpoints
    for session stats and agent status. Requires Flask:
    ``pip install gptme-dashboard[serve]``

    Pass --org <org.toml> to also enable the org view (agent grid) at /org.
    """
    from gptme_dashboard.server import create_app

    ws = Path(workspace)
    site = Path(output) if output else None
    org = Path(org_config) if org_config else None

    for name in allowed_hosts:
        # A URL or a wildcard would be stored as a name no request ever matches.
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*(:\d+)?", name):
            raise click.BadParameter(
                f"{name!r} is not a hostname; pass only the name, e.g. dash.example.com",
                param_hint="--allowed-host",
            )

    try:
        app = create_app(ws, site_dir=site, org_config=org, allowed_hosts=[host, *allowed_hosts])
    except ImportError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"Serving dashboard at http://{host}:{port}")
    click.echo(f"  Workspace: {ws.resolve()}")
    click.echo(f"  API: http://{host}:{port}/api/status")
    if org:
        click.echo(f"  Org view: http://{host}:{port}/org")
        click.echo(f"  Org API:  http://{host}:{port}/api/org")
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
