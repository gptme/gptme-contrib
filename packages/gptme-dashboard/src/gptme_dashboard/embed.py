"""Embedding support: shared assets, host stylesheets and extra pages.

Split from :mod:`gptme_dashboard.generate`, which renders the workspace itself.
"""

from __future__ import annotations

import html
import json
import re
import shutil
import sys
from collections.abc import Iterable
from pathlib import Path

STATIC_DIR = Path(__file__).parent / "static"

# Version of the data.json contract (top-level keys and their item shapes).
# Bump when a key is removed or changes meaning; adding keys does not bump it.
DATA_SCHEMA_VERSION = 1

# Top-level output names the generator writes itself; extra pages may not use them.
_GENERATED_NAMES = frozenset(
    {
        "index.html",
        "data.json",
        "sitemap.xml",
        "feed.xml",
        "assets",
        "lessons",
        "skills",
        "tasks",
        "journal",
        "plugins",
        "packages",
        "summaries",
    }
)
_THEME_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def write_assets(output: Path, stylesheets: Iterable[Path] = ()) -> list[str]:
    """Copy the shared stylesheet, then any host stylesheets, to ``<output>/assets/``.

    Returns the asset names of the host stylesheets, in link order.
    """
    assets = output / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(STATIC_DIR / "dashboard.css", assets / "dashboard.css")
    names = []
    for i, css in enumerate(stylesheets):
        name = f"host-{i}.css"
        shutil.copyfile(css, assets / name)
        names.append(name)
    return names


def _html_title_and_description(path: Path) -> tuple[str, str]:
    """``<title>`` (else first ``<h1>``, else the file stem) and meta description."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:65536]
    except OSError:
        return path.stem, ""

    def _text(fragment: str) -> str:
        return " ".join(html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())

    title = ""
    for pattern in (r"<title[^>]*>(.*?)</title>", r"<h1[^>]*>(.*?)</h1>"):
        m = re.search(pattern, head, re.IGNORECASE | re.DOTALL)
        if m and _text(m.group(1)):
            title = _text(m.group(1))
            break
    desc = ""
    for tag in re.findall(r"<meta\b[^>]*>", head, re.IGNORECASE):
        attrs = {
            m.group(1).lower(): next(g for g in m.groups()[1:] if g is not None)
            for m in re.finditer(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>/]+))", tag)
        }
        if attrs.get("name", "").lower() == "description" and attrs.get("content"):
            desc = _text(attrs["content"])
            break
    return title or path.stem.replace("-", " ").replace("_", " "), desc


def _is_build_dir(directory: Path) -> bool:
    """Whether *directory* holds a build of this generator.

    ``generate()`` always writes ``assets/dashboard.css``; the CLI also writes a
    ``data.json`` carrying ``schema_version``. Either marks a build.
    """
    if (directory / "assets" / "dashboard.css").is_file():
        return True
    try:
        data = json.loads((directory / "data.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "schema_version" in data


def _inside_earlier_build(workspace: Path, path: Path, cache: dict[Path, bool]) -> bool:
    """Whether *path* sits below the workspace root in a directory of an earlier build."""
    for directory in path.relative_to(workspace).parents:
        if directory == Path("."):
            break
        if directory not in cache:
            cache[directory] = _is_build_dir(workspace / directory)
        if cache[directory]:
            return True
    return False


def scan_extra_pages(
    workspace: Path, patterns: object, warn: bool = True, exclude: Iterable[Path] = ()
) -> tuple[list[dict], list[str]]:
    """Resolve ``[dashboard] pages`` globs to files to publish alongside the site.

    Every match is copied to the same workspace-relative path in the output, so
    hand-made pages keep their relative links to each other and to their assets.
    Matched ``.html`` files are also listed on the overview. A match must be a
    regular file inside the workspace whose top-level name the generator does
    not write itself (compared case-insensitively, for APFS and NTFS), outside
    the default ``_site`` output, any *exclude* dir (the output of this run) and
    any earlier build: a broad glob must not re-publish a previous site.

    Returns ``(pages, files)``: listing entries and every relative path to copy.
    """
    if isinstance(patterns, str):
        patterns = [patterns]
    if not isinstance(patterns, list):
        return [], []
    root = workspace.resolve()
    skip_dirs = [(workspace / "_site").resolve(), *(Path(d).resolve() for d in exclude)]
    files: list[str] = []
    pages: list[dict] = []
    build_dirs: dict[Path, bool] = {}
    for pattern in patterns:
        if (
            not isinstance(pattern, str)
            or not pattern
            or pattern.startswith("/")
            or ".." in Path(pattern).parts
        ):
            if warn:
                print(f"Warning: ignoring [dashboard] pages entry {pattern!r}", file=sys.stderr)
            continue
        for path in sorted(workspace.glob(pattern)):
            try:
                resolved = path.resolve()
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    continue
                if any(path.parent.resolve().is_relative_to(d) for d in skip_dirs):
                    continue
            except OSError:
                continue
            rel = path.relative_to(workspace).as_posix()
            if rel in files:
                continue
            if _inside_earlier_build(workspace, path, build_dirs):
                continue
            if rel.split("/", 1)[0].lower() in _GENERATED_NAMES:
                if not warn:
                    continue
                print(
                    f"Warning: [dashboard] pages: {rel} would overwrite generated output; skipped",
                    file=sys.stderr,
                )
                continue
            files.append(rel)
            if path.suffix.lower() in (".html", ".htm"):
                title, description = _html_title_and_description(path)
                # Raw workspace-relative path: it is the exported data contract.
                # The template URL-quotes it when rendering the href.
                pages.append({"title": title, "description": description, "page_url": rel})
    return pages, files


def resolve_extra_pages(
    workspace: Path,
    configured: object,
    extra: Iterable[str] = (),
    exclude: Iterable[Path] = (),
) -> tuple[list[dict], list[str]]:
    """``[dashboard] pages`` (*configured*) plus host globs (*extra*), resolved.

    Warnings for the configured globs were already printed while collecting the
    workspace data, so they are repeated only when the host added globs.
    """
    extra = list(extra)
    if isinstance(configured, str):
        configured = [configured]
    patterns = [*configured, *extra] if isinstance(configured, list) else extra
    return scan_extra_pages(workspace, patterns, warn=bool(extra), exclude=exclude)
