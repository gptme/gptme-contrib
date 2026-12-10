"""Task store discovery and dependency link resolution for gptme-dashboard."""

from __future__ import annotations

import os
from pathlib import Path


def get_task_stores() -> list[tuple[str, Path]] | None:
    """Return named task stores from ``GPTODO_TASKS_PATH``, or None for single-store.

    Uses ``gptodo.utils.get_task_stores`` when available; falls back to parsing
    ``GPTODO_TASKS_PATH`` directly (with ``GPTODO_TASKS_DIR`` taking precedence)
    when gptodo is not installed.
    """
    try:
        from gptodo.utils import get_task_stores as _gptodo_get_task_stores

        return _gptodo_get_task_stores()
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
    """Return a workspace-relative path when possible, else a logical tasks path."""
    try:
        return md_file.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        if store:
            return f"tasks/{store}/{md_file.name}"
        return f"tasks/{md_file.name}"


def build_dependency_maps(
    tasks: list[dict],
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Build plain/``store:id`` and per-store dependency URL maps."""
    dependency_urls: dict[str, str] = {}
    dependency_urls_by_store: dict[tuple[str, str], str] = {}
    for task in tasks:
        dependency_urls.setdefault(task["id"], task["page_url"])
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
        if task_store and (task_store, dep) in dependency_urls_by_store:
            links[dep] = root_prefix + dependency_urls_by_store[(task_store, dep)]
        elif dep in dependency_urls:
            links[dep] = root_prefix + dependency_urls[dep]
        else:
            links[dep] = dependency_sources.get(dep, "")
    return links
