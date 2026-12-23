"""``seal`` packs finished transcripts into immutable bundles; ``prune`` frees the raw files."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import click

from . import prune, sealed_bundles, session_index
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
    default=sealed_bundles.DEFAULT_MAX_BUNDLE_BYTES >> 20,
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
        result = sealed_bundles.seal(
            session_index.discover_paths(None, roots),
            out_dir,
            older_than_days=older_than_days,
            max_bundle_bytes=max_bundle_mb << 20,
            dry_run=dry_run,
        )
    except (sealed_bundles.ArchiveError, OSError) as exc:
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


@click.command("prune")
@click.option(
    "--local-bundle",
    "bundles",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Sealed bundle on this host that replaces its raw transcripts; repeatable",
)
@click.option(
    "--link-dir",
    "link_dirs",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Also remove hard links to the same transcripts under this directory; repeatable. "
    "A transcript with a hard link that is not found stays, since removing it frees nothing",
)
@click.option("--apply", is_flag=True, help="Remove the files; the default only counts")
@click.option("--json", "as_json", is_flag=True, help="Output statistics as JSON")
def prune_command(
    bundles: tuple[Path, ...], link_dirs: tuple[Path, ...], apply: bool, as_json: bool
) -> None:
    """Remove raw transcripts that a verified local bundle replaces.

    Every member of every bundle is re-read against its sha256 first; one
    mismatch removes nothing. Sessions stay in the index, so search, read and
    sql keep working. Dry run unless --apply is given.
    """
    try:
        result = prune.prune_local_bundles(bundles, link_dirs=link_dirs, apply=apply)
    except (sealed_bundles.ArchiveError, session_index.SessionIndexError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(dataclasses.asdict(result)))
        return
    verb, freed = ("removed", "freed") if apply else ("would remove", "would free")
    click.echo(
        f"{verb} {result.files} files of {result.sessions} sessions, {freed} "
        f"{result.freed_bytes / 2**20:.1f} MiB on disk; {result.already_gone} already gone, "
        f"{len(result.kept)} kept"
    )
    for path, why in sorted(result.kept.items()):
        click.echo(f"  kept {path}: {why}")
