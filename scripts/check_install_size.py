#!/usr/bin/env python3
"""Check that package install sizes don't exceed configured budgets.

Each package can set a max_install_mb in pyproject.toml [tool.gptme-contrib]:

    [tool.gptme-contrib]
    max_install_mb = 500  # Fail if install size exceeds this

This prevents silent regressions like the torch CUDA bloat (5.2GB) discovered
in gptme-contrib#1416.
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterator, Literal, Sequence

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


DEFAULT_BUDGETS = {
    "pure-python": 100,  # MB, for packages with no compiled deps
    "ml-optional": 2000,  # MB, for packages with optional ML deps
    "other": 500,  # MB, catch-all default
}


class CheckResult:
    """Result of check_packages.

    Evaluates as ``bool`` for backward-compatible ``if not check_packages(...)``
    checks (returns ``all_pass``).  Also supports tuple-unpacking as
    ``(all_pass, pre_measurement_failures, budget_overages)`` so callers that
    already unpack the tuple continue to work unchanged.

    Prefer attribute access for new code:
    - ``result.all_pass`` — overall pass/fail
    - ``result.config_errors`` — packages with invalid budget config
    - ``result.resolution_failures`` — packages whose dependencies could not be resolved
    - ``result.install_failures`` — packages that failed to install (after resolution)
    - ``result.budget_overages`` — packages that exceeded their size budget
    - ``result.pre_measurement_failures`` — config_errors + resolution_failures + install_failures (combined)
    """

    def __init__(
        self,
        all_pass: bool,
        config_errors: int,
        install_failures: int,
        budget_overages: int,
        resolution_failures: int = 0,
    ) -> None:
        for _name, _val in (
            ("config_errors", config_errors),
            ("resolution_failures", resolution_failures),
            ("install_failures", install_failures),
            ("budget_overages", budget_overages),
        ):
            if _val < 0:
                raise ValueError(f"{_name} must be non-negative, got {_val!r}")
        self.all_pass = all_pass
        self.config_errors = config_errors
        self.resolution_failures = resolution_failures
        self.install_failures = install_failures
        self.budget_overages = budget_overages

    @property
    def pre_measurement_failures(self) -> int:
        return self.config_errors + self.resolution_failures + self.install_failures

    def __bool__(self) -> bool:
        return self.all_pass

    def __iter__(self) -> Iterator:
        """Yield (all_pass, pre_measurement_failures, budget_overages) for tuple unpacking."""
        yield self.all_pass
        yield self.pre_measurement_failures
        yield self.budget_overages

    def __eq__(self, other: object) -> bool:
        if isinstance(other, bool):
            return self.all_pass == other
        if isinstance(other, tuple):
            return tuple(self) == other
        if isinstance(other, CheckResult):
            return (
                self.all_pass == other.all_pass
                and self.config_errors == other.config_errors
                and self.resolution_failures == other.resolution_failures
                and self.install_failures == other.install_failures
                and self.budget_overages == other.budget_overages
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(
            (
                self.all_pass,
                self.config_errors,
                self.resolution_failures,
                self.install_failures,
                self.budget_overages,
            )
        )

    def __repr__(self) -> str:
        return (
            f"CheckResult(all_pass={self.all_pass!r}, "
            f"config_errors={self.config_errors!r}, "
            f"resolution_failures={self.resolution_failures!r}, "
            f"install_failures={self.install_failures!r}, "
            f"budget_overages={self.budget_overages!r})"
        )


# Keywords in dependency lists that indicate an ML package (ml-optional budget)
_ML_DEP_KEYWORDS = ("torch", "tensorflow", "jax", "onnx", "transformers")


def _infer_package_category(config: dict) -> str:
    """Infer the budget category from pyproject.toml dependency lists.

    Returns one of: 'pure-python', 'ml-optional', 'other'.
    """
    deps: list[str] = config.get("project", {}).get("dependencies", [])
    optional_groups = config.get("project", {}).get("optional-dependencies", {})
    all_deps = deps + [d for group in optional_groups.values() for d in group]

    lowered = " ".join(all_deps).lower()
    if any(kw in lowered for kw in _ML_DEP_KEYWORDS):
        return "ml-optional"

    # No compiled deps heuristic: packages with no dependencies or only
    # pure-Python ones (no binary wheels) get the tighter 100MB limit.
    # We treat "no dependencies" as pure-Python to catch accidental bloat early.
    if not all_deps:
        return "pure-python"

    return "other"


def get_package_budget(pyproject_path: Path) -> int:
    """Extract max_install_mb from package pyproject.toml.

    Falls back to a category-inferred default when max_install_mb is not set:
      - packages with ML deps (torch, tensorflow, …) → 2000MB
      - packages with no declared dependencies → 100MB (pure-Python)
      - everything else → 500MB
    """
    if not pyproject_path.exists():
        return DEFAULT_BUDGETS["other"]

    with open(pyproject_path, "rb") as f:
        config = tomllib.load(f)
    budget = config.get("tool", {}).get("gptme-contrib", {}).get("max_install_mb")
    if budget is not None:
        return int(budget)
    category = _infer_package_category(config)
    return DEFAULT_BUDGETS[category]


def _is_resolution_failure(stderr: str) -> bool:
    """Return True when uv stderr indicates a dependency resolution failure.

    uv prints 'No solution found when resolving' for unsatisfiable constraints.
    Distinguishing these from generic install errors (network errors, permission
    failures, etc.) lets CI output say "failed to resolve" instead of the
    misleading "failed to install" when the index or lock is broken.
    """
    lower = stderr.lower()
    return "no solution found" in lower or ("resolv" in lower and "error" in lower)


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name.lower())


def _get_transitive_deps_of_git_packages(
    lock_path: Path, git_pkg_names: set[str], consumer_name: str | None = None
) -> set[str]:
    """Return the names in the version-aware git dependency closure."""
    return set(_get_git_dependency_versions(lock_path, git_pkg_names, consumer_name))


def _get_git_dependency_versions(
    lock_path: Path, git_pkg_names: set[str], consumer_name: str | None = None
) -> dict[str, set[str | None]]:
    """Return transitive dependency versions of the given git-sourced packages in uv.lock.

    When git+ lines are dropped from an exported requirements.txt, the lock-pinned
    versions of their deps can conflict with the PyPI-resolved version of the same
    package.  Callers use this to un-pin those deps so uv can re-resolve them
    alongside the PyPI version.

    This collects the full transitive closure, not only direct deps: if the PyPI
    release of a direct dep requires a newer version of one of its own deps, stale
    transitive pins would still prevent resolution.
    """
    if not git_pkg_names or not lock_path.exists():
        return {}
    try:
        with open(lock_path, "rb") as f:
            lock_data = tomllib.load(f)
    except Exception:
        return {}

    # Keep locked package entries distinct: merging by name follows edges from
    # unrelated versions/sources and can un-pin independent consumer requirements.
    packages = lock_data.get("package", [])
    by_name: dict[str, list[int]] = {}
    for index, pkg in enumerate(packages):
        name = _normalize_name(pkg.get("name", ""))
        by_name.setdefault(name, []).append(index)

    def matching_entries(dep: dict) -> Iterator[int]:
        name = _normalize_name(dep["name"])
        for index in by_name.get(name, []):
            candidate = packages[index]
            if "version" in dep and candidate.get("version") != dep["version"]:
                continue
            if "source" in dep and candidate.get("source") != dep["source"]:
                continue
            yield index

    def dependencies(index: int, extras: frozenset[str]) -> list[dict]:
        pkg = packages[index]
        edges = list(pkg.get("dependencies", []))
        for extra, extra_deps in pkg.get("optional-dependencies", {}).items():
            if _normalize_name(extra) in extras:
                edges.extend(extra_deps)
        return edges

    # uv export flattens extras away. Recover their selection from the consumer's
    # locked graph, not from whether a dependency happens to appear in the export:
    # an independent consumer requirement may share an unused extra's dependency.
    selected: dict[int, set[str]] = {}
    if consumer_name:
        pending: list[tuple[int, frozenset[str]]] = [
            (index, frozenset())
            for index in by_name.get(_normalize_name(consumer_name), [])
        ]
        seen: set[tuple[int, frozenset[str]]] = set()
        while pending:
            index, extras = pending.pop()
            if (index, extras) in seen:
                continue
            seen.add((index, extras))
            selected.setdefault(index, set()).update(extras)
            for dep in dependencies(index, extras):
                dep_extras = frozenset(_normalize_name(e) for e in dep.get("extra", []))
                pending.extend((i, dep_extras) for i in matching_entries(dep))

    roots: set[str] = set()
    queue: list[tuple[int, frozenset[str]]] = []
    for requirement in git_pkg_names:
        name, _, extra_text = requirement.partition("[")
        name = _normalize_name(name)
        roots.add(name)
        explicit_extras = {
            _normalize_name(e.strip())
            for e in extra_text.rstrip("]").split(",")
            if e.strip()
        }
        for index in by_name.get(name, []):
            if consumer_name and _normalize_name(consumer_name) in by_name:
                if index not in selected:
                    continue
            if not packages[index].get("source") or "git" in packages[index]["source"]:
                queue.append(
                    (index, frozenset(explicit_extras | selected.get(index, set())))
                )
    visited: set[tuple[int, frozenset[str]]] = set()
    deps: dict[str, set[str | None]] = {}
    while queue:
        current, extras = queue.pop()
        if (current, extras) in visited:
            continue
        visited.add((current, extras))
        for dep in dependencies(current, extras):
            name = _normalize_name(dep["name"])
            entries = list(matching_entries(dep))
            versions = deps.setdefault(name, set())
            if entries:
                # Do not relax alternate-registry pins into unrestricted index
                # lookups: unsafe-best-match could replace CPU/private artifacts.
                versions.update(
                    packages[index].get("version")
                    for index in entries
                    if packages[index]
                    .get("source", {})
                    .get("registry", "https://pypi.org/simple")
                    .rstrip("/")
                    == "https://pypi.org/simple"
                )
            else:
                # In incomplete locks, retain an explicit edge selector if present.
                versions.add(dep.get("version"))
            dep_extras = frozenset(_normalize_name(e) for e in dep.get("extra", []))
            queue.extend(
                (index, dep_extras | frozenset(selected.get(index, set())))
                for index in entries
            )

    # Exported exact pins do not encode registry identity. If an alternate
    # registry has the same name/version, retain that version on every platform
    # rather than relaxing a private artifact through a public namesake. Missing
    # version selectors (None) cannot safely bypass this ambiguity either.
    for name, versions in deps.items():
        protected_versions = {
            packages[index].get("version")
            for index in by_name.get(name, [])
            if packages[index]
            .get("source", {})
            .get("registry", "https://pypi.org/simple")
            .rstrip("/")
            != "https://pypi.org/simple"
        }
        if protected_versions:
            versions.discard(None)
            versions.difference_update(protected_versions)

    # Return only the deps, not the git packages themselves.
    return {name: versions for name, versions in deps.items() if name not in roots}


def measure_install_size(
    package_path: Path, package_name: str
) -> float | Literal["resolution_failure"] | None:
    """Install package in a temp venv and measure disk usage.

    First tries to export workspace-locked requirements via ``uv export --package``.
    This reads ``uv.lock`` and respects workspace-level ``[tool.uv.sources]`` and
    ``[tool.uv.index]`` settings (e.g. a CPU-only torch index), making the
    measurement consistent with what ``uv sync`` would actually install.

    Falls back to a direct ``uv pip install`` when the package is not yet in the
    workspace lock (e.g. a brand-new package being added). That fallback resolves
    from PyPI and may overestimate size for index-pinned packages.

    Returns:
        Size in MB on success, ``"resolution_failure"`` when uv cannot resolve
        dependencies, or ``None`` for other install errors (timeout, venv
        creation failure, network error, etc.).
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        venv_path = tmpdir / "venv"

        try:
            # Create venv with uv
            subprocess.run(
                ["uv", "venv", str(venv_path)],
                check=True,
                capture_output=True,
                timeout=60,
            )

            python_exe = venv_path / "bin" / "python"
            if not python_exe.exists():
                print(f"❌ Failed to create venv for {package_name}")
                return None

            # Try to export workspace-locked requirements. uv export reads uv.lock,
            # which includes [tool.uv.index] overrides (e.g. CPU-only torch index).
            # unsafe-best-match is required because PyTorch's CPU index mirrors
            # some non-torch packages with older versions; first-index would make
            # normal PyPI releases invisible once that mirror has any match.
            #
            # Note: we do NOT pass --emit-index-url here. Index URLs are not needed
            # in the generated requirements.txt because the subsequent uv pip install
            # runs with cwd=package_path.parent.parent (the workspace root), so uv
            # reads [tool.uv.index] from the workspace pyproject.toml directly and
            # applies the same pytorch-cpu index override without being told via
            # requirements-file headers. CI confirms: gptme-rag installs at ~1200MB
            # (CPU torch), not ~5GB (CUDA build from plain PyPI).
            export_result = subprocess.run(
                [
                    "uv",
                    "export",
                    "--format",
                    "requirements-txt",
                    "--package",
                    package_name,
                    "--no-dev",
                    "--no-hashes",
                    "--index-strategy",
                    "unsafe-best-match",
                ],
                cwd=package_path.parent.parent,
                capture_output=True,
                text=True,
                timeout=30,
            )

            if export_result.returncode == 0 and export_result.stdout.strip():
                # Filter out git+ URL lines before installing. The lock pins workspace
                # git deps (e.g. gptme) to a specific commit SHA, but installing the
                # package source alongside that requirements file causes a conflict:
                # the package's pyproject.toml (read via workspace sources) references
                # the same dep at @master. Dropping git+ lines lets uv resolve those
                # deps from the package's own declarations + workspace sources.
                #
                # When a git dep is dropped, its own lock-pinned version constraints
                # stay in the requirements.txt. If the PyPI release of that git package
                # has different constraints (e.g. gptme git needs anthropic^0.120 while
                # gptme 0.34.0 on PyPI needs anthropic>=1.8), the install fails with an
                # unsatisfiable constraint. Remove affected exact-pin lines entirely:
                # bare requirements would keep obsolete deps as mandatory roots.
                # The consumer and retained requirements still declare any shared
                # deps they need, so uv can resolve those against the PyPI release.
                all_raw_lines = export_result.stdout.splitlines()
                dropped_git_names = {
                    line.split(" @ ")[0].strip()
                    for line in all_raw_lines
                    if " @ git+" in line
                }
                git_dep_versions: dict[str, set[str | None]] = {}
                if dropped_git_names:
                    lock_path = package_path.parent.parent / "uv.lock"
                    git_dep_versions = _get_git_dependency_versions(
                        lock_path, dropped_git_names, package_name
                    )

                req_lines = []
                for line in all_raw_lines:
                    if " @ git+" in line or line.strip().startswith("git+"):
                        continue  # drop the git source pin
                    if git_dep_versions:
                        # Ignore markers only while matching exact pins. Retained
                        # requirements are emitted verbatim, including their markers.
                        constraint_part = line.strip().split(" ; ", 1)[0]
                        # Explicit artifact sources must not be replaced with index lookups.
                        if " @" in constraint_part:
                            req_lines.append(line)
                            continue
                        # Extract the package name from the constraint part
                        # (handles "name==version", "name>=version", "name @ url", etc.)
                        pkg_name = _normalize_name(
                            constraint_part.split("==")[0]
                            .split(">=")[0]
                            .split("<=")[0]
                            .split("!=")[0]
                            .split(" @")[0]
                            .strip()
                        )
                        versions = git_dep_versions.get(pkg_name, set())
                        _, separator, pinned_version = constraint_part.partition("==")
                        if separator and (
                            None in versions or pinned_version.strip() in versions
                        ):
                            # Do not force an obsolete git-only dependency to remain
                            # installed. Independent declarations still pull in shared
                            # dependencies, with their own constraints and markers.
                            continue
                    req_lines.append(line)
                req_file = tmpdir / "requirements.txt"
                req_file.write_text("\n".join(req_lines) + "\n", encoding="utf-8")
                install_cmd = [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(python_exe),
                    "--index-strategy",
                    "unsafe-best-match",
                    "--quiet",
                    "-r",
                    str(req_file),
                    str(package_path),
                ]
            else:
                # Package not in workspace lock; fall back to direct PyPI install.
                # This path ignores [tool.uv.index] and [tool.uv.sources] workspace
                # overrides, so measurements may overestimate for packages with custom
                # index pins (e.g. CPU-only torch). Run `uv lock` after adding the
                # package to get accurate measurements from the workspace lock.
                if export_result.returncode != 0:
                    print(
                        f"⚠ Lock export failed for {package_name}; using PyPI fallback "
                        f"(may overestimate — add to uv.lock for accurate measurement)"
                    )
                install_cmd = [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(python_exe),
                    "--index-strategy",
                    "unsafe-best-match",
                    "--quiet",
                    str(package_path),
                ]

            # cwd=workspace root so uv reads [tool.uv.index] (pytorch-cpu) from
            # pyproject.toml, making --emit-index-url on the export unnecessary.
            result = subprocess.run(
                install_cmd,
                cwd=package_path.parent.parent,
                capture_output=True,
                text=True,
                timeout=300,
            )

            if result.returncode != 0:
                print(f"❌ Installation failed for {package_name}")
                print(result.stderr)
                if _is_resolution_failure(result.stderr):
                    return "resolution_failure"
                return None

            # Measure venv disk usage with `du -sb` (bytes). du counts each
            # hard-linked inode once, which matters when uv hard-links cached
            # wheels into venvs. Note: -b uses lstat() for symlinks, reporting
            # the path length (a few bytes) rather than the target file size.
            # In practice this is fine: pip packages don't install large
            # external files as symlinks, and the Python interpreter symlink
            # (bin/python) is intentionally not counted since the interpreter
            # is not part of the package's dependency footprint.
            du_result = subprocess.run(
                ["du", "-sb", str(venv_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            size_mb = int(du_result.stdout.split()[0]) / (1024 * 1024)
            return size_mb

        except subprocess.TimeoutExpired:
            print(f"❌ Installation timed out for {package_name}")
            return None
        except Exception as e:
            print(f"❌ Error checking {package_name}: {e}")
            return None


def print_failure_summary(result: CheckResult) -> None:
    """Print only the failure classes that actually occurred.

    Uses precise labels for each class so the summary directs developers to the
    right place:
    - config errors → check pyproject.toml
    - resolution failures → check the dependency constraints / index configuration
    - install failures → check the install command / environment
    - budget overages → trim dependencies or raise the budget

    When all counts are zero (e.g. the ``--package`` filter matched nothing),
    the per-package error was already printed by :func:`check_packages`; emit a
    brief final line so the failure is never silent.
    """
    if (
        result.config_errors == 0
        and result.resolution_failures == 0
        and result.install_failures == 0
        and result.budget_overages == 0
    ):
        print("✗ No packages were checked (see output above for details)")
        return
    if result.config_errors > 0:
        plural = "package" if result.config_errors == 1 else "packages"
        print(
            f"✗ {result.config_errors} {plural} had invalid budget configuration in pyproject.toml "
            f"(see per-package output above)"
        )
    if result.resolution_failures > 0:
        plural = "package" if result.resolution_failures == 1 else "packages"
        print(
            f"✗ {result.resolution_failures} {plural} failed to resolve dependencies "
            f"(see per-package output above)"
        )
    if result.install_failures > 0:
        plural = "package" if result.install_failures == 1 else "packages"
        print(
            f"✗ {result.install_failures} {plural} failed to install "
            f"(see per-package output above)"
        )
    if result.budget_overages > 0:
        plural = "package" if result.budget_overages == 1 else "packages"
        print(f"✗ {result.budget_overages} {plural} exceeded their install-size budget")


def check_packages(
    packages_dir: Path,
    verbose: bool = False,
    only: str | Sequence[str] | None = None,
) -> CheckResult:
    """Check all packages in packages/ directory.

    Args:
        only: If set, check only this package (or sequence of package names).
            Measuring every package builds a venv each, so local and scoped CI
            runs can pass one or more targets.

    Returns:
        :class:`CheckResult` with counts for each failure class.
        Evaluates as ``bool`` for backward-compatible ``if not check_packages(...)`` use.
    """
    all_pass = True
    config_errors = 0
    resolution_failures = 0
    install_failures = 0
    budget_overages = 0
    packages_dir = packages_dir.resolve()

    package_paths = sorted(
        [p for p in packages_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
    )
    if only:
        requested = [only] if isinstance(only, str) else list(only)
        requested_set = set(requested)
        found_names = {p.name for p in package_paths}
        missing = sorted(requested_set - found_names)
        if missing:
            for name in missing:
                print(f"❌ No package named {name!r} in {packages_dir}")
            return CheckResult(False, 0, 0, 0)
        package_paths = [p for p in package_paths if p.name in requested_set]

    for package_path in package_paths:
        # Skip symlinks (they point to gptme-contrib submodule)
        if package_path.is_symlink():
            if verbose:
                print(f"⊘ {package_path.name:40} (symlink, skipped)")
            continue

        pyproject_path = package_path / "pyproject.toml"
        if not pyproject_path.exists():
            if verbose:
                print(f"⊘ {package_path.name:40} (no pyproject.toml)")
            continue

        try:
            budget_mb = get_package_budget(pyproject_path)
        except (ValueError, TypeError) as e:
            print(f"✗ {package_path.name:40} bad max_install_mb in pyproject.toml: {e}")
            all_pass = False
            config_errors += 1
            continue

        # Read the canonical distribution name from pyproject.toml [project] name.
        # Directory names and distribution names can diverge (e.g. hyphens vs
        # underscores), and `uv export --package` requires the registered name.
        try:
            with open(pyproject_path, "rb") as _f:
                _pkg_meta = tomllib.load(_f)
            package_name = _pkg_meta.get("project", {}).get("name") or package_path.name
        except Exception:
            package_name = package_path.name

        size_mb = measure_install_size(package_path, package_name)

        if size_mb == "resolution_failure":
            print(f"✗ {package_path.name:40} failed to resolve dependencies")
            all_pass = False
            resolution_failures += 1
            continue

        if size_mb is None:
            print(f"✗ {package_path.name:40} installation failed")
            all_pass = False
            install_failures += 1
            continue

        status = "✓" if size_mb <= budget_mb else "✗"
        pct = (size_mb / budget_mb * 100) if budget_mb > 0 else 0
        print(
            f"{status} {package_path.name:40} {size_mb:8.1f}MB / {budget_mb:5}MB ({pct:5.1f}%)"
        )

        if size_mb > budget_mb:
            all_pass = False
            budget_overages += 1

    return CheckResult(
        all_pass,
        config_errors,
        install_failures,
        budget_overages,
        resolution_failures=resolution_failures,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--package",
        action="append",
        help="Check only this package (repeatable; default: all packages)",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).parent.parent
    packages_dir = repo_root / "packages"

    if shutil.which("uv") is None:
        print("❌ uv not found on PATH — required to resolve workspace sources")
        sys.exit(1)

    print("Checking package install sizes...")
    print()

    selected: str | list[str] | None = None
    if args.package:
        selected = args.package[0] if len(args.package) == 1 else args.package
    result = check_packages(packages_dir, args.verbose, selected)

    if result:
        print()
        print("✓ All packages within budget")
        sys.exit(0)
    else:
        print()
        print_failure_summary(result)
        sys.exit(1)
