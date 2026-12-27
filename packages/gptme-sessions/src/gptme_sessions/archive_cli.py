"""``seal`` packs finished transcripts into immutable bundles; ``prune`` frees the raw files."""

from __future__ import annotations

import dataclasses
import json
import math
import sqlite3
from pathlib import Path
from typing import Any

import click
from click.core import ParameterSource

from . import archive, prune, session_index
from .discovery import ROOT_ENV_HELP, parse_root_specs


class _Days(click.FloatRange):
    """A number of days >= 0. ``FloatRange`` alone lets ``nan`` and ``inf`` through."""

    def __init__(self) -> None:
        super().__init__(min=0)

    def convert(
        self, value: Any, param: click.Parameter | None, ctx: click.Context | None
    ) -> float:
        days = float(super().convert(value, param, ctx))
        if not math.isfinite(days * 86400):
            self.fail(f"{value} is not a finite number of days.", param, ctx)
        return days


@click.command("seal")
@click.option(
    "--out",
    "out_dir",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for bundles and manifests",
)
@click.option(
    "--older-than",
    "older_than_days",
    type=_Days(),
    default=7.0,
    show_default=True,
    help="Seal only transcripts with no writes for this many days",
)
@click.option(
    "--max-bundle-mb",
    type=click.IntRange(min=1),
    default=archive.DEFAULT_MAX_BUNDLE_BYTES >> 20,
    show_default=True,
    help="Start a new bundle past this many uncompressed MiB",
)
@click.option(
    "--root",
    "root_specs",
    multiple=True,
    metavar="HARNESS=PATH",
    help="Seal PATH (globs ok) instead of HARNESS's default log root; repeatable. "
    "Default roots follow env vars: " + ROOT_ENV_HELP,
)
@click.option("--dry-run", is_flag=True, help="Count what would be sealed; write nothing")
@click.option("--json", "as_json", is_flag=True, help="Output statistics as JSON")
def seal_command(
    out_dir: Path,
    older_than_days: float,
    max_bundle_mb: int,
    root_specs: tuple[str, ...],
    dry_run: bool,
    as_json: bool,
) -> None:
    """Pack finished transcripts into xz bundles with a sha256 manifest.

    Files the harness keeps with a session are sealed too: subagent transcripts,
    tool output, gptme's config and branches. So are gptme's eval runs, which the
    other commands leave out. Files already listed in a manifest
    under --out are skipped. Nothing is deleted: the raw files stay where they are.
    """
    try:
        roots = parse_root_specs(root_specs)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--root") from exc
    try:
        result = archive.seal(
            session_index.discover_paths(None, roots, include_evals=True),
            out_dir,
            older_than_days=older_than_days,
            max_bundle_bytes=max_bundle_mb << 20,
            dry_run=dry_run,
        )
    except (archive.ArchiveError, OSError) as exc:
        # Bundles finished earlier in this run keep their manifests; a rerun resumes.
        raise click.ClickException(str(exc)) from exc
    if as_json:
        data = dataclasses.asdict(result)
        data["bundles"] = [str(b) for b in result.bundles]
        click.echo(json.dumps(data))
        return
    verb = "would seal" if dry_run else "sealed"
    # A dry run plans no bundles, so it has no number to give.
    into = "" if dry_run else f" into {len(result.bundles)} bundles"
    click.echo(
        f"{verb} {result.sealed} transcripts ({result.sealed_bytes / 2**20:.1f} MiB)"
        f"{into}; {result.already_sealed} already sealed, "
        f"{result.too_recent} too recent, {result.changed} changed while reading, "
        f"{result.unreadable} unreadable"
    )
    files = result.session_files
    if any(dataclasses.astuple(files)):
        click.echo(
            f"{verb} {files.sealed} files kept with them ({files.sealed_bytes / 2**20:.1f} MiB); "
            f"{files.already_sealed} already sealed, {files.too_recent} too recent, "
            f"{files.changed} changed while reading, {files.unreadable} unreadable"
        )
    for bundle in result.bundles:
        click.echo(f"  {bundle}")


@click.command("prune")
@click.option(
    "--local-bundle",
    "bundles",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Sealed bundle on this host that replaces its raw transcripts; repeatable",
)
@click.option(
    "--receipt",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON list of transcripts and bundles that are safe elsewhere, written by your backup",
)
@click.option(
    "--link-dir",
    "link_dirs",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Also remove hard links to the same transcripts under this directory; repeatable. "
    "A transcript with a hard link that is not found stays, since removing it frees nothing",
)
@click.option(
    "--older-than",
    "older_than_days",
    type=_Days(),
    default=7.0,
    show_default=True,
    help="With --receipt, remove only transcripts with no writes for this many days",
)
@click.option("--apply", is_flag=True, help="Remove the files; the default only counts")
@click.option("--json", "as_json", is_flag=True, help="Output statistics as JSON")
def prune_command(
    bundles: tuple[Path, ...],
    receipt: Path | None,
    link_dirs: tuple[Path, ...],
    older_than_days: float,
    apply: bool,
    as_json: bool,
) -> None:
    """Remove raw transcripts that exist elsewhere.

    With --local-bundle, every member of every bundle is re-read against its
    sha256 first; one mismatch removes nothing. With --receipt, only listed
    files whose size and sha256 match are removed. Sessions stay in the index, so search, read and
    sql keep working. Dry run unless --apply is given.
    """
    if bool(bundles) == (receipt is not None):
        raise click.UsageError("give either --local-bundle or --receipt")
    older_than = click.get_current_context().get_parameter_source("older_than_days")
    if bundles and older_than is not ParameterSource.DEFAULT:
        raise click.UsageError("--older-than applies only to --receipt")
    try:
        if receipt is not None:
            result = prune.prune_by_receipt(
                receipt, link_dirs=link_dirs, apply=apply, older_than_days=older_than_days
            )
        else:
            result = prune.prune_local_bundles(bundles, link_dirs=link_dirs, apply=apply)
    except (archive.ArchiveError, session_index.SessionIndexError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(dataclasses.asdict(result)))
        return
    verb, freed = ("removed", "freed") if apply else ("would remove", "would free")
    click.echo(
        f"{verb} {result.files} files of {result.sessions} sessions"
        f"{f' and {result.bundles} bundles' if receipt else ''}, {freed} "
        f"{result.freed_bytes / 2**20:.1f} MiB on disk; {result.already_gone} already gone, "
        f"{len(result.kept)} kept"
    )
    if result.evals:
        click.echo(f"  kept {result.evals} eval runs: the index leaves them out")
    for path, why in sorted(result.kept.items()):
        click.echo(f"  kept {path}: {why}")
