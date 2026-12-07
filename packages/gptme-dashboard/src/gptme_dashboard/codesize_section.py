"""Package evidence for the dashboard's code-size section."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[no-redef]

from .codesize import DEFAULT_THRESHOLDS, build_report


def _package_name(requirement: str) -> str:
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement.strip())
    return re.sub(r"[-_.]+", "-", match[0]).lower() if match else ""


def _manifests(workspace: Path) -> list[Path]:
    paths = [workspace / "pyproject.toml", *sorted(workspace.glob("packages/*/pyproject.toml"))]
    # Agent brains often symlink contrib packages into their own workspace.
    # Reading those as dependents would count contrib's declarations again.
    return [path for path in paths if path.is_file() and path.resolve().is_relative_to(workspace)]


def _read_manifest(path: Path) -> dict:
    with path.open("rb") as manifest:
        data = tomllib.load(manifest)
    if not isinstance(data.get("project", {}), dict):
        raise ValueError(f"{path.name} has an invalid [project] table")
    return data


def _dependencies(manifest: dict) -> set[str]:
    """Every package a manifest declares, including dev-only declarations.

    PEP 735 ``[dependency-groups]`` and uv's legacy ``[tool.uv]
    dev-dependencies`` count too: a package used only there is still in use,
    and missing it earns a false ``Remove`` flag (gptme/gptme-contrib#2859).
    ``{include-group = ...}`` entries name groups, not packages, so are skipped.
    """
    project = manifest.get("project", {})
    requirements = list(project.get("dependencies", []))
    for optional in project.get("optional-dependencies", {}).values():
        requirements.extend(optional)
    for group in manifest.get("dependency-groups", {}).values():
        requirements.extend(group)
    requirements.extend(manifest.get("tool", {}).get("uv", {}).get("dev-dependencies", []))
    return {_package_name(req) for req in requirements if isinstance(req, str)}


def _maturity(project: dict) -> str:
    for classifier in project.get("classifiers", []):
        if classifier.startswith(
            ("Development Status :: 1", "Development Status :: 2", "Development Status :: 3")
        ):
            return "experimental"
        if classifier.startswith(("Development Status :: 5", "Development Status :: 6")):
            return "stable"
        if classifier.startswith("Development Status ::"):
            return "unspecified"
    version = str(project.get("version", ""))
    if re.fullmatch(r"[1-9][0-9]*(?:\.[0-9]+)*", version):
        return "stable"
    return "unspecified"


def load_dependent_counts(path: Path) -> dict:
    """Read a pre-scanned dependent-counts file written by an agent workspace.

    The shape is ``{"repos_scanned": N, "counts": {"package-name": N}}``. Only
    aggregate counts cross the boundary — private workspace names and paths stay
    with the scanning agent.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("dependent counts must be a JSON object")
    repos = data.get("repos_scanned")
    counts = data.get("counts")
    if not isinstance(repos, int) or isinstance(repos, bool) or repos < 1:
        # Zero workspaces scanned is not "nothing depends on these packages": it
        # would let every stale experimental package earn a false `Remove` flag.
        raise ValueError("dependent counts need a positive integer 'repos_scanned'")
    if not isinstance(counts, dict):
        raise ValueError("dependent counts need a 'counts' object")
    normalized: dict[str, int] = {}
    for name, value in counts.items():
        if not isinstance(name, str) or not isinstance(value, int) or isinstance(value, bool):
            raise ValueError("dependent counts must map package names to integers")
        if value < 0:
            raise ValueError("dependent counts cannot be negative")
        if value > repos:
            raise ValueError(
                f"dependent counts give {name!r} {value} dependents but only "
                f"{repos} workspace(s) were scanned"
            )
        key = _package_name(name)
        if key in normalized:
            # Silently overwriting would make the result depend on JSON key
            # order and could drop dependents, suppressing the Upstream flag.
            raise ValueError(
                f"dependent counts list {key!r} more than once "
                f"(raw names {name!r} and an earlier key normalize to the same package)"
            )
        normalized[key] = value
    return {"repos_scanned": repos, "counts": normalized}


def collect_codesize_section(
    workspace: Path,
    *,
    agent_repos: tuple[Path, ...] = (),
    ci_packages: set[str] | None = None,
    dependent_counts: dict | None = None,
) -> dict:
    """Use declared Python dependencies as evidence for package review."""
    workspace = workspace.resolve()
    paths = _manifests(workspace)
    manifests = {
        path.parent.relative_to(workspace).as_posix(): _read_manifest(path) for path in paths
    }
    projects = {key: manifest.get("project", {}) for key, manifest in manifests.items()}
    # Package evidence must stay per-package even when the detected profile is
    # brain/metarepo or a repo-level group map merges package directories.
    package_groups = {
        path: path if (workspace / Path(path).name).is_dir() else Path(path).name
        for path in projects
        if path.startswith("packages/")
    }
    report = build_report(workspace, code_only=True, group_map=package_groups)
    data = report.to_dict()
    del data["root"]

    internal: Counter[str] = Counter()
    for manifest in manifests.values():
        dependencies = _dependencies(manifest)
        dependencies.discard(_package_name(manifest.get("project", {}).get("name", "")))
        internal.update(dependencies)

    external: Counter[str] = Counter()
    checked_repos = {path.resolve() for path in agent_repos} - {workspace}
    if checked_repos and dependent_counts is not None:
        raise ValueError("pass either --dependent-repo or --dependent-counts, not both")
    for repo in sorted(checked_repos):
        repo_manifests = _manifests(repo)
        if not repo_manifests:
            raise ValueError("each --dependent-repo must contain a Python project manifest")
        external.update(set().union(*(_dependencies(_read_manifest(p)) for p in repo_manifests)))
    if dependent_counts is not None:
        external.update(dependent_counts["counts"])
        scanned_repos = dependent_counts["repos_scanned"]
    else:
        scanned_repos = len(checked_repos)
    scanned = bool(checked_repos) or dependent_counts is not None

    threshold = DEFAULT_THRESHOLDS[0]
    oversized = report.over_threshold[str(threshold)]
    package_rows = []
    prior_sample = (
        report.history[-2] if report.profile != "metarepo" and len(report.history) >= 2 else None
    )
    inactive_before = datetime.now(timezone.utc).date() - timedelta(days=90)
    for group in data["groups"]:
        package_project = projects.get(group["path"])
        if package_project is None or not group["path"].startswith("packages/"):
            continue

        name = _package_name(package_project.get("name", Path(group["path"]).name))
        maturity = _maturity(package_project)
        last_commit = group["last_commit"]
        flags = []
        if external[name] >= 2 and maturity == "stable":
            flags.append("Upstream")
        if (
            scanned
            and not internal[name]
            and not external[name]
            and maturity == "experimental"
            and last_commit
            and date.fromisoformat(last_commit) < inactive_before
        ):
            flags.append("Remove")
        if any(f.path.startswith(group["path"] + "/") for f in oversized):
            flags.append("Split")

        package_rows.append(
            {
                **group,
                "source_delta": (
                    group["source_lines"] - prior_sample.group_source_lines.get(group["name"], 0)
                    if prior_sample is not None
                    else None
                ),
                "internal_dependents": internal[name],
                "external_dependents": external[name] if scanned else None,
                "ci_selected": (
                    Path(group["path"]).name in ci_packages if ci_packages is not None else None
                ),
                "flags": flags,
            }
        )
    data["packages"] = package_rows
    data["agent_repos_scanned"] = scanned_repos
    data["comparison_week"] = prior_sample.week if prior_sample is not None else None
    return data
