"""``seal``: pack finished transcripts into immutable bundles (deletes nothing)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import click

from . import archive, session_index
from .discovery import ROOT_ENV_HELP, parse_root_specs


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
    type=click.FloatRange(min=0),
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

    Transcripts already listed in a manifest under --out are skipped. Nothing
    is deleted: the raw files stay where they are.
    """
    try:
        roots = parse_root_specs(root_specs)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--root") from exc
    try:
        result = archive.seal(
            session_index.discover_paths(None, roots),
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
    click.echo(
        f"{verb} {result.sealed} transcripts ({result.sealed_bytes / 2**20:.1f} MiB) "
        f"into {len(result.bundles)} bundles; {result.already_sealed} already sealed, "
        f"{result.too_recent} too recent, {result.changed} changed while reading, "
        f"{result.unreadable} unreadable"
    )
    for bundle in result.bundles:
        click.echo(f"  {bundle}")
