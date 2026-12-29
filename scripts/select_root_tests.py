#!/usr/bin/env python3
"""Select root test files under tests/ affected by a diff.

Used by `.github/workflows/test-integration.yml` on pull_request and
merge_group runs so a change confined to one package or plugin does not
re-run ~150 unrelated root script suites (~5 min of runner time) while
preserving every test that could possibly be affected.

Conservative contract (never drop an affected test):
- Any change outside `packages/<name>/...` and `plugins/<name>/...`
  (scripts, tests, dotfiles, root configs, workflows, or root-level files
  under packages/ or plugins/) returns `ALL`.
- Any deleted file under `packages/` or `plugins/` returns `ALL`.
- Otherwise, returns every test file under `tests/` (including
  `tests/integration/`) that:
    1. Imports a module owned by an affected package/plugin (expanded
       with packages and plugins that import it, transitively),
    2. References a code file in `scripts/` or a helper in `tests/` that
       reaches an affected package/plugin, directly or through other
       scripts and helpers,
    3. Mentions an affected package/plugin directory, module or console
       script outside comments, or
    4. Scans `packages/` or `plugins/` repo-wide (licenses, entrypoints,
       Python floor, CI matrix/shard checks, etc.).

Matching is textual, so a name assembled at run time can still be missed.
The nightly full run in test-integration.yml is the backstop for that.

Usage:
    select_root_tests.py [--deleted-file FILE] [CHANGED_FILE...]
    printf '%s\n' packages/gptodo/src/gptodo/lib.py | select_root_tests.py --stdin
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from typecheck_dependents import imported_modules, with_dependents

# Patterns indicating a root test inspects packages/ or plugins/ repo-wide
# (rather than mocking a path string in a fixture).
_REPO_SCAN_PATTERNS = (
    re.compile(
        r"""(?:ROOT|REPO_ROOT|PACKAGES_DIR|PLUGINS_DIR)\s*/\s*["'](?:packages|plugins)["']"""
    ),
    re.compile(r"""\b(?:PACKAGES_DIR|PLUGINS_DIR)\b"""),
    re.compile(r"""(?:packages|plugins)/\*"""),
    re.compile(
        r"""\b(?:ci-list-packages-json|ci-list-plugins-json|verify-package-coverage|verify_package_coverage)\b"""
    ),
    re.compile(
        r"""\b(?:test_plugin_entrypoints|test_plugin_tool_conformance|test_package_licenses|test_workspace_python_floor|test_python_floor|test_lockfile_sources|test_publish_license_gate)\b"""
    ),
)

# Files under tests/ that enforce repo-wide package/plugin invariants even when
# they reach packages/ or plugins/ indirectly (e.g. via Makefile or a helper).
_ALWAYS_GLOBAL_PACKAGE_TESTS = {
    "tests/test_ci_matrix_package_coverage.py",
    "tests/test_ci_test_shards.py",
    "tests/test_package_licenses.py",
    "tests/test_publish_license_gate.py",
    "tests/test_python_floor.py",
    "tests/test_typecheck_dependents.py",
    "tests/test_verify_package_coverage.py",
    "tests/test_workspace_python_floor.py",
    "tests/test_lockfile_sources.py",
}

_ALWAYS_GLOBAL_PLUGIN_TESTS = {
    "tests/test_ci_test_shards.py",
    "tests/test_plugin_entrypoints_resolve.py",
    "tests/test_plugin_tool_conformance.py",
    "tests/test_python_floor.py",
    "tests/test_workspace_python_floor.py",
    "tests/test_lockfile_sources.py",
}

_DOC_SUFFIXES = {".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini"}


def _member_top_level_modules(member_dir: Path) -> set[str]:
    """Return top-level importable module names under `<member>/src/`."""
    src = member_dir / "src"
    if not src.is_dir():
        return set()
    mods: set[str] = set()
    for entry in src.iterdir():
        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        if entry.is_dir():
            mods.add(entry.name)
        elif entry.suffix == ".py":
            mods.add(entry.stem)
    return mods


def _extract_imports(text: str) -> set[str]:
    try:
        return set(imported_modules(text))
    except SyntaxError:
        return set()


def _strip_hash_comments(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _word_regex(terms: set[str]) -> re.Pattern[str] | None:
    cleaned = sorted({t for t in terms if t})
    if not cleaned:
        return None
    escaped = "|".join(re.escape(t) for t in cleaned)
    return re.compile(rf"(?<![A-Za-z0-9_-])(?:{escaped})(?![A-Za-z0-9_-])")


def _parse_member_path(path: str) -> tuple[str, str] | None:
    """Return ('packages'|'plugins', member_name) if path is inside a member dir."""
    parts = path.strip("/").split("/")
    if len(parts) >= 3 and parts[0] in ("packages", "plugins") and parts[1]:
        return parts[0], parts[1]
    return None


def _console_scripts(member_dir: Path) -> set[str]:
    """Return the command names in the member's `[project.scripts]` table."""
    pyproject = member_dir / "pyproject.toml"
    if not pyproject.is_file():
        return set()
    # Read by line rather than with tomllib, which Python 3.10 lacks.
    names: set[str] = set()
    in_table = False
    for line in pyproject.read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            in_table = line.strip() == "[project.scripts]"
        elif in_table and "=" in line and not line.startswith("#"):
            names.add(line.split("=", 1)[0].strip().strip("\"'"))
    return names


def _with_importing_plugins(
    plugins: set[str], modules: set[str], plugins_dir: Path
) -> set[str]:
    """Add every plugin that imports one of `modules`, or a plugin added here."""
    found = set(plugins)
    if not plugins_dir.is_dir():
        return found
    imports: dict[str, set[str]] = {}
    for plugin in plugins_dir.iterdir():
        if (plugin / "src").is_dir():
            imports[plugin.name] = set().union(
                *(
                    _extract_imports(path.read_text(encoding="utf-8", errors="ignore"))
                    for path in (plugin / "src").rglob("*.py")
                )
            )
    reached = set(modules)
    for name in found:
        reached |= _member_top_level_modules(plugins_dir / name)
    while True:
        new = {n for n, mods in imports.items() if n not in found and mods & reached}
        if not new:
            return found
        found |= new
        for name in new:
            reached |= _member_top_level_modules(plugins_dir / name)


def _code_files(repo_root: Path) -> dict[Path, str]:
    """Scripts and shared test helpers, with their comment-free text."""
    files = [
        path
        for path in (repo_root / "scripts").rglob("*")
        if path.suffix.lower() not in _DOC_SUFFIXES
    ]
    files += [
        path
        for path in (repo_root / "tests").rglob("*.py")
        if not path.name.startswith("test_")
    ]
    return {
        path: _strip_hash_comments(path.read_text(encoding="utf-8", errors="ignore"))
        for path in files
        if path.is_file() and "__pycache__" not in path.parts
    }


def _file_tokens(path: Path) -> set[str]:
    """Names by which other code can refer to this file."""
    tokens = {path.name}
    # A short or one-word stem of a shell script is too common a word.
    if len(path.stem) >= 6 and (path.suffix == ".py" or re.search("[-_]", path.stem)):
        tokens |= {path.stem, path.stem.replace("-", "_")}
    return tokens


def _affected_file_tokens(
    repo_root: Path, affected_modules: set[str], member_terms: set[str]
) -> set[str]:
    """Return the names of scripts and test helpers that reach an affected member.

    Follows references between those files until nothing new is found: a test
    may run a script that only runs another script that uses the package.
    """
    remaining = _code_files(repo_root)
    tokens: set[str] = set()
    frontier = set(member_terms)
    while pattern := _word_regex(frontier):
        hits = {
            path
            for path, text in remaining.items()
            if pattern.search(text)
            or (path.suffix == ".py" and _extract_imports(text) & affected_modules)
        }
        frontier = set()
        for path in hits:
            del remaining[path]
            frontier |= _file_tokens(path)
        tokens |= frontier
    return tokens


def _is_repo_wide_scanner(text: str) -> bool:
    return any(pat.search(text) for pat in _REPO_SCAN_PATTERNS)


def select_root_tests(
    changed_files: list[str],
    deleted_files: list[str],
    repo_root: Path,
) -> str | list[str]:
    """Return 'ALL' or a sorted list of repo-relative root test files to run."""
    changed = [f.strip() for f in changed_files if f.strip()]
    deleted = [f.strip() for f in deleted_files if f.strip()]
    if not changed and not deleted:
        return []

    if any(f.startswith(("packages/", "plugins/")) for f in deleted):
        return "ALL"

    changed_packages: set[str] = set()
    changed_plugins: set[str] = set()
    for f in changed:
        member = _parse_member_path(f)
        if member is None:
            return "ALL"
        kind, name = member
        if kind == "packages":
            changed_packages.add(name)
        else:
            changed_plugins.add(name)

    packages_dir = repo_root / "packages"
    plugins_dir = repo_root / "plugins"

    affected_packages = (
        set(with_dependents(sorted(changed_packages), packages_dir))
        if changed_packages and packages_dir.is_dir()
        else set(changed_packages)
    )
    package_modules: set[str] = set()
    for pkg in affected_packages:
        package_modules |= _member_top_level_modules(packages_dir / pkg)
    affected_plugins = _with_importing_plugins(
        changed_plugins, package_modules, plugins_dir
    )

    affected_modules = set(package_modules)
    affected_terms: set[str] = set()
    for member_dir in [packages_dir / p for p in affected_packages] + [
        plugins_dir / p for p in affected_plugins
    ]:
        affected_terms |= {member_dir.name, member_dir.name.replace("-", "_")}
        affected_terms |= _console_scripts(member_dir)
        affected_modules |= _member_top_level_modules(member_dir)
    affected_terms |= affected_modules

    name_pattern = _word_regex(affected_terms)
    script_tokens = _affected_file_tokens(repo_root, affected_modules, affected_terms)
    script_pattern = _word_regex(script_tokens)

    always_global: set[str] = set()
    if affected_packages:
        always_global |= _ALWAYS_GLOBAL_PACKAGE_TESTS
    if affected_plugins:
        always_global |= _ALWAYS_GLOBAL_PLUGIN_TESTS

    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []

    selected: list[str] = []
    for test_file in sorted(tests_dir.rglob("test_*.py")):
        rel = test_file.relative_to(repo_root).as_posix()
        if rel in always_global:
            selected.append(rel)
            continue
        text = test_file.read_text(encoding="utf-8", errors="ignore")
        if _extract_imports(text) & affected_modules:
            selected.append(rel)
            continue
        code_lines = _strip_hash_comments(text)
        if name_pattern is not None and name_pattern.search(code_lines):
            selected.append(rel)
            continue
        if script_pattern is not None and script_pattern.search(code_lines):
            selected.append(rel)
            continue
        if _is_repo_wide_scanner(text):
            selected.append(rel)
            continue

    return sorted(selected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("changed", nargs="*", help="Changed repo-relative paths")
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read changed repo-relative paths from stdin (one per line)",
    )
    parser.add_argument(
        "--deleted-file",
        type=Path,
        help="File containing deleted repo-relative paths (one per line)",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory",
    )
    args = parser.parse_args(argv)

    changed = list(args.changed)
    if args.stdin:
        changed.extend(sys.stdin.read().splitlines())
    deleted: list[str] = []
    if args.deleted_file and args.deleted_file.exists():
        deleted = args.deleted_file.read_text(encoding="utf-8").splitlines()

    result = select_root_tests(changed, deleted, args.repo_root)
    if result == "ALL":
        print("ALL")
    else:
        for path in result:
            print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
