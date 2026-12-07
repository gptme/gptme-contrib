#!/usr/bin/env python3
"""Collect per-package dependent counts from agent workspaces.

The published contrib dashboard counts declared dependents of its packages, but
CI only has the public checkout: the real workspaces are private. This script
runs on an agent host, scans the local workspaces, and writes aggregate counts
only — package name -> number of workspaces declaring it (a workspace that
declares a package in several manifests still counts once) — plus how many
workspaces were scanned. No workspace paths or repo names leave the host.

Usage:
    scripts/collect-dependent-counts.py \
        --workspace /home/bob/bob --workspace /home/bob/alice \
        --output .github/dependent-counts.json

The dashboard consumes the file via `gptme-dashboard generate --dependent-counts`.
"""

# mypy: disable-error-code=import-not-found

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent / "packages/gptme-dashboard/src")
)

from gptme_dashboard.codesize_section import (
    _dependencies,
    _manifests,
    _package_name,
    _read_manifest,
)


def count_workspace(workspace: Path) -> Counter[str]:
    """Count packages declared by at least one manifest in this workspace.

    This mirrors the ``--dependent-repo`` path in ``collect_codesize_section``,
    which unions the dependencies of every manifest in a repo before updating
    the counter: each workspace adds at most one dependent per package. Counting
    per manifest instead would inflate ``external_dependents`` and fire
    ``Upstream`` for a single workspace that depends on a package twice.

    The union deliberately keeps a manifest's self-declaration (a root manifest
    that depends on a package the same workspace owns), matching the collector,
    so both modes agree on which packages cross the ``Upstream`` threshold.
    """
    workspace = workspace.resolve()
    declared: set[str] = set()
    for manifest in _manifests(workspace):
        declared |= _dependencies(_read_manifest(manifest))
    return Counter(declared)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace",
        action="append",
        type=Path,
        required=True,
        help="Agent workspace to scan (repeatable).",
    )
    parser.add_argument(
        "--output", type=Path, help="Write JSON here instead of stdout."
    )
    parser.add_argument(
        "--filter-to",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help=(
            "Keep only packages declared in this checkout (default: the repo this "
            "script lives in), so third-party dependency names are not published."
        ),
    )
    args = parser.parse_args(argv)

    allowed: set[str] = set()
    if args.filter_to.is_dir():
        for manifest in _manifests(args.filter_to.resolve()):
            name = _package_name(
                _read_manifest(manifest).get("project", {}).get("name", "")
            )
            if name:  # a nameless manifest (e.g. a uv workspace root) is not a package
                allowed.add(name)
    if not allowed:
        # Publishing unfiltered counts would leak every third-party dependency
        # name the scanned workspaces declare, which is exactly what the filter
        # exists to prevent.
        print(
            f"error: no package names found in {args.filter_to}; "
            "refusing to publish unfiltered counts",
            file=sys.stderr,
        )
        return 1

    total: Counter[str] = Counter()
    scanned = 0
    filter_root = args.filter_to.resolve()
    # Count each distinct workspace once, and never the checkout being filtered to
    # (the collector in codesize_section.py excludes the scanned repo the same way).
    for workspace in dict.fromkeys(w.resolve() for w in args.workspace):
        if workspace == filter_root:
            continue
        if not workspace.is_dir():
            print(f"skip: {workspace} is not a directory", file=sys.stderr)
            continue
        manifests = _manifests(workspace.resolve())
        if not manifests:
            print(f"skip: {workspace} has no Python project manifest", file=sys.stderr)
            continue
        total.update(count_workspace(workspace))
        scanned += 1

    if not scanned:
        # `repos_scanned: 0` with an empty map is not "nothing depends on these
        # packages" — it is a scan that never ran. Publishing it would let a
        # mistyped --workspace mark every stale experimental package `Remove`.
        print("error: no workspace was scanned; refusing to publish", file=sys.stderr)
        return 1

    counts = {name: n for name, n in total.items() if name in allowed}
    payload = {"repos_scanned": scanned, "counts": dict(sorted(counts.items()))}
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
        print(
            f"wrote {args.output} ({scanned} workspace(s), {len(counts)} package(s))",
            file=sys.stderr,
        )
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
