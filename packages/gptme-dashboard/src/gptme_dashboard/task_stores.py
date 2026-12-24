"""Task store discovery and dependency link resolution for gptme-dashboard."""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path


class TaskStoreConfigError(ValueError):
    """Invalid named-store configuration for dashboard generation."""


# Win32 device names, matched against the stem before the first '.' so
# `NUL`, `con`, and `nul.x` are all rejected. `console` and `COM10` stay valid.
# COM0/LPT0 are reserved alongside COM1-9/LPT1-9 (MSDN: Naming Files, Paths,
# and Namespaces).
_WIN32_DEVICE_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(0, 10)}
    | {f"lpt{i}" for i in range(0, 10)}
)


def validate_store_name(name: str) -> None:
    """Require a safe, non-reserved dashboard URL component."""
    # Win32 strips trailing dots from path components, so `work.` and `work`
    # are the same directory on NTFS even though casefold() treats them as distinct.
    # Device names (`CON`, `NUL`, `COM0`, `LPT0`, …) cannot be created as
    # normal directories, in any case and with or without an extension.
    stem = name.split(".", 1)[0].casefold()
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
        or name.endswith(".")
        or name.casefold() in (".", "..", "index.html")
        or stem in _WIN32_DEVICE_STEMS
    ):
        raise TaskStoreConfigError(f"invalid task store name {name!r}")


def _reject_casefolded_store_collisions(stores: list[tuple[str, Path]] | None) -> None:
    """Reject names that would collide as ``tasks/<store>/`` on APFS/NTFS."""
    if not stores:
        return
    seen: dict[str, str] = {}
    for name, _ in stores:
        key = name.casefold()
        previous = seen.get(key)
        if previous is not None:
            raise TaskStoreConfigError(
                f"task store name {name!r} collides with {previous!r} "
                "on case-insensitive filesystems"
            )
        seen[key] = name


def _caseless_nfc_key(name: str) -> str:
    """Caseless, normalization-insensitive key: NFC, casefold, NFC again.

    Casefold can reintroduce combining marks (``ΐ`` vs ``Ϊ́``), so the folded
    form is normalized too. Full Unicode casefold still equates ``ß`` and
    ``ss`` (NTFS over-reject); matching NTFS upcase belongs with the
    store-name check in a follow-up.
    """
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def reject_casefolded_task_id_collisions(tasks: list[dict]) -> None:
    """Reject ids that would collide as ``tasks/<store>/<id>.html`` on APFS/NTFS.

    Compared per store (the empty store is one group). Mixed-case ids that do
    not collide stay as authored; this is a reject, not a lowercase-normalize.
    """
    seen: dict[tuple[str, str], str] = {}
    for task in tasks:
        task_id = task["id"]
        store = task.get("store") or ""
        key = (store, _caseless_nfc_key(task_id))
        previous = seen.get(key)
        if previous is not None:
            where = f" in store {store!r}" if store else ""
            raise TaskStoreConfigError(
                f"task id {task_id!r} collides with {previous!r}{where} "
                "on case-insensitive filesystems"
            )
        seen[key] = task_id


def get_task_stores() -> list[tuple[str, Path]] | None:
    """Discover and validate all stores, including empty or missing directories."""
    try:
        stores = _discover_task_stores()
        for name, _ in stores or []:
            validate_store_name(name)
        _reject_casefolded_store_collisions(stores)
        return stores
    except ValueError as exc:
        raise TaskStoreConfigError(str(exc)) from exc


def _discover_task_stores() -> list[tuple[str, Path]] | None:
    """Return named task stores from ``GPTODO_TASKS_PATH``, or None for single-store.

    Uses ``gptodo.utils.get_task_stores`` when available; falls back to parsing
    ``GPTODO_TASKS_PATH`` directly (with ``GPTODO_TASKS_DIR`` taking precedence)
    when gptodo is not installed.
    """
    try:
        from gptodo.utils import get_task_stores as _gptodo_get_task_stores

        discovered: list[tuple[str, Path]] | None = _gptodo_get_task_stores()
        return discovered
    except ImportError:
        pass

    if os.environ.get("GPTODO_TASKS_DIR"):
        return None
    raw = os.environ.get("GPTODO_TASKS_PATH", "")
    if not raw.strip():
        return None
    stores: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, directory = entry.partition("=")
        name, directory = name.strip(), directory.strip()
        if not sep or not name or not directory:
            raise ValueError(f"GPTODO_TASKS_PATH entry {entry!r} must be NAME=DIR")
        if ":" in name:
            raise ValueError(f"GPTODO_TASKS_PATH store name {name!r} must not contain ':'")
        if name in seen:
            raise ValueError(f"GPTODO_TASKS_PATH store name {name!r} is listed twice")
        seen.add(name)
        stores.append((name, Path(directory).expanduser()))
    return stores or None


def task_source_path(md_file: Path, workspace: Path, store: str = "") -> str:
    """Return a legacy single-store path or a provenance-checked named-store source.

    External named-store files have no source in the workspace repository. Do not
    fabricate GitHub URLs or rewrite their body links against that repository.
    """
    # Preserve the pre-overlay contract for workspace/tasks, including symlinks
    # and submodules. Named stores alone require repository provenance checks.
    if not store:
        return f"tasks/{md_file.name}"
    root = workspace.resolve()
    source = md_file.resolve()
    try:
        relative = source.relative_to(root)
    except ValueError:
        return ""
    # A nested checkout/submodule is not part of the parent repository's tree.
    for directory in source.parents:
        if directory == root:
            break
        if (directory / ".git").exists():
            return ""
    return relative.as_posix()


def build_dependency_maps(
    tasks: list[dict],
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Build plain/``store:id`` and per-store dependency URL maps."""
    dependency_urls: dict[str, str] = {}
    dependency_urls_by_store: dict[tuple[str, str], str] = {}
    for task in tasks:
        if not task.get("store"):
            dependency_urls[task["id"]] = task["page_url"]
        if task.get("store"):
            dependency_urls[f"{task['store']}:{task['id']}"] = task["page_url"]
            dependency_urls_by_store[(task["store"], task["id"])] = task["page_url"]
    return dependency_urls, dependency_urls_by_store


def resolve_dependency_links(
    task: dict,
    root_prefix: str,
    dependency_urls: dict[str, str],
    dependency_urls_by_store: dict[tuple[str, str], str],
    dependency_sources: dict[str, str],
) -> dict[str, str]:
    """Resolve ``task['depends']`` to relative URLs, preferring same-store matches."""
    task_store = task.get("store", "")
    links: dict[str, str] = {}
    for dep in task["depends"]:
        if task_store and ":" in dep:
            # Qualified references cannot be shadowed by a local colon ID,
            # including when the referenced store/task does not exist.
            store, task_id = dep.split(":", 1)
            target = dependency_urls_by_store.get((store, task_id))
            links[dep] = root_prefix + target if target else ""
        elif task_store and (task_store, dep) in dependency_urls_by_store:
            links[dep] = root_prefix + dependency_urls_by_store[(task_store, dep)]
        elif dep in dependency_urls:
            links[dep] = root_prefix + dependency_urls[dep]
        else:
            # Unqualified IDs belong to the owning store. The legacy archive
            # fallback scans workspace/tasks, not an external named store.
            links[dep] = "" if task_store else dependency_sources.get(dep, "")
    return links
