"""Named task stores (GPTODO_TASKS_PATH): routing commands to the owning store.

Reads merge every store; writes act in the store that owns the task. See
gptme-contrib#2667.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import click

from gptodo.utils import (
    DirectoryConfig,
    StateChecker,
    TaskInfo,
    _LazyArchiveTasks,
    build_dependency_universe,
    find_repo_root,
    get_task_stores,
    load_store_tasks,
    load_tasks,
)


_OWNING_STORE = "gptodo.owning_store"
_CALLER_ROOT = "gptodo.caller_root"


def select_store(stores: List[Tuple[str, Path]], name: str | None) -> Tuple[str, Path]:
    """Pick a store by name; without a name, the first store is the default.

    Raises ValueError on an unknown name.
    """
    if name is None:
        return stores[0]
    for store in stores:
        if store[0] == name:
            return store
    known = ", ".join(n for n, _ in stores)
    raise ValueError(f"unknown store {name!r} (known: {known})")


def _is_bare_filename(task_id: str, stores: List[Tuple[str, Path]]) -> bool:
    """True for ``deploy.md`` typed as a name rather than as a path to a file.

    Only a name that names no existing file is rewritten. A real file outside
    every store stays a path, so it is refused instead of silently editing a
    same-named task in a store. A numeric ``<n>.md`` is rewritten only when
    a store holds that task, so a missing filename cannot select a list row.
    """
    if not task_id.endswith(".md") or Path(task_id).name != task_id:
        return False
    if any(task_id.startswith(f"{name}:") for name, _ in stores):
        return False
    if task_id.removesuffix(".md").isdigit() and not any(
        (directory / task_id).exists() for _, directory in stores
    ):
        return False
    return not Path(task_id).expanduser().exists()


def route_task_ids(
    task_ids: List[str], stores: List[Tuple[str, Path]]
) -> Tuple[Tuple[str, Path], List[str]]:
    """Find the one store that owns ``task_ids`` and return it with bare ids.

    ``store:id`` names the store explicitly. A plain id resolves to the store
    whose directory holds ``<id>.md``, else to the store whose archive holds it;
    an id in several stores is ambiguous.
    A plain id found nowhere routes to the default (first) store, so the
    command reports it as not found there. A numeric id is the number ``list``
    shows over the merged stores; it resolves to that task's store and name. A ``.md`` path routes to the store
    whose directory contains it; a path outside every store is refused. A bare ``<id>.md`` that names no
    existing file is a name, resolved like the plain id. Writes act on one store per invocation, so ids owned by
    different stores are refused.

    Raises ValueError on an unknown store, an ambiguous id, a path outside
    every store, or mixed stores.
    """
    owners: Dict[str, Tuple[str, Path]] = {}
    bare_ids: List[str] = []
    by_date: List[TaskInfo] | None = None
    for task_id in task_ids:
        if _is_bare_filename(task_id, stores):
            task_id = task_id.removesuffix(".md")
        name, sep, rest = task_id.partition(":")
        # A task named like a number (2.md) wins over row numbering, as in
        # single-store commands, so an all-digit name is never misrouted.
        if task_id.isdigit() and not any((s[1] / f"{task_id}.md").exists() for s in stores):
            # ``list`` numbers the merged tasks of every store by creation date,
            # so resolve the number the same way and route to its owner.
            if by_date is None:
                by_date = sorted(load_store_tasks(stores), key=lambda t: t.created)
            idx = int(task_id) - 1
            if 0 <= idx < len(by_date):
                task = by_date[idx]
                store = select_store(stores, task.store)
                bare_ids.append(task.name)
            else:
                store = stores[0]
                bare_ids.append(task_id)
        elif (
            sep
            and any(n == name for n, _ in stores)
            and (not task_id.endswith(".md") or Path(rest).name == rest)
        ):
            store = select_store(stores, name)
            bare_ids.append(rest)
        elif task_id.endswith(".md"):
            path = Path(task_id).expanduser().resolve()
            matches = [s for s in stores if path.is_relative_to(s[1].expanduser().resolve())]
            if not matches:
                # Commands resolve a path by its basename inside the store they
                # act on, so a default-store fallback would edit a same-named
                # task there instead of the file that was named.
                raise ValueError(f"{task_id} is not inside any store in GPTODO_TASKS_PATH")
            # Nested stores both contain the path; the innermost one owns it.
            store = max(matches, key=lambda s: len(s[1].expanduser().resolve().parts))
            bare_ids.append(task_id)
        else:
            matches = [s for s in stores if (s[1] / f"{task_id}.md").exists()]
            if not matches:
                # Not live anywhere: route to the store that archived it, as
                # single-store ``show`` finds ``archive/**/<id>.md`` (#3074).
                matches = [
                    s
                    for s in stores
                    if _LazyArchiveTasks({}, s[1] / "archive").has_archived(task_id)
                ]
            if len(matches) > 1:
                options = ", ".join(f"{n}:{task_id}" for n, _ in matches)
                raise ValueError(
                    f"task {task_id!r} exists in several stores; use one of: {options}"
                )
            store = matches[0] if matches else stores[0]
            bare_ids.append(task_id)
        owners[store[0]] = store
    if len(owners) > 1:
        names = ", ".join(sorted(owners))
        raise ValueError(
            f"these tasks live in different stores ({names}); edit one store at a time"
        )
    (store,) = owners.values()
    return store, bare_ids


def set_tasks_dir_for_command(directory: Path) -> None:
    """Point GPTODO_TASKS_DIR at one store until the command finishes."""
    if directory.name != "tasks":
        # Every single-store command reads ``find_repo_root() / "tasks"``, so a
        # store directory with another name would silently read the wrong place.
        raise click.UsageError(
            f"store directory {directory} must be named 'tasks' to be written to"
        )
    old = os.environ.get("GPTODO_TASKS_DIR")
    # Routing repoints find_repo_root() at the store; keep the caller's own
    # workspace so the agent name is not read from another agent's gptme.toml.
    meta = click.get_current_context().meta
    meta.setdefault(_CALLER_ROOT, find_repo_root(Path.cwd()))
    os.environ["GPTODO_TASKS_DIR"] = str(directory)

    def restore() -> None:
        if old is None:
            os.environ.pop("GPTODO_TASKS_DIR", None)
        else:
            os.environ["GPTODO_TASKS_DIR"] = old

    click.get_current_context().call_on_close(restore)


def caller_repo_root(routed_root: Path) -> Path:
    """The workspace the user invoked gptodo from, before store routing."""
    root: Path = click.get_current_context().meta.get(_CALLER_ROOT, routed_root)
    return root


def use_owning_store(task_ids: list[str]) -> list[str]:
    """Act on the store that owns ``task_ids`` (GPTODO_TASKS_PATH overlay).

    Returns the ids with any ``store:`` prefix stripped. Without
    GPTODO_TASKS_PATH this is a no-op, so the single-store case is unchanged.
    """
    try:
        stores = get_task_stores()
        if not stores:
            return list(task_ids)
        (name, directory), bare_ids = route_task_ids(list(task_ids), stores)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    set_tasks_dir_for_command(directory)
    click.get_current_context().meta[_OWNING_STORE] = name
    return bare_ids


def owning_store_id(task_id: str) -> str:
    """``store:id`` for the store this command was routed to, else the plain id.

    Matches the id ``add`` prints, so callers can correlate request and response.
    """
    store = click.get_current_context().meta.get(_OWNING_STORE)
    # A path selector (``team/tasks/deploy.md``) names the same task as the
    # success path's ``deploy``, so both report the same id.
    name = Path(task_id).stem if task_id.endswith(".md") else task_id
    return f"{store}:{name}" if store else name


def is_claimed(task: TaskInfo, claimed: set[str]) -> bool:
    """Whether a coordination claim covers ``task``.

    Claims are keyed by plain id, so a store-keyed task also matches its bare
    name. An equal id in another store is hidden too: skipping a free task is
    cheaper than two sessions working one.
    """
    bare = task.name.removeprefix(f"{task.store}:") if task.store else task.name
    return task.name in claimed or bare in claimed


def get_task_stores_or_usage_error() -> list[tuple[str, Path]] | None:
    try:
        return get_task_stores()
    except ValueError as e:
        raise click.UsageError(str(e)) from e


def use_named_store(name: str | None) -> str | None:
    """Act on ``--store NAME`` (default: the first store).

    Returns the selected store's name, or None in the single-store case.
    """
    try:
        stores = get_task_stores()
        if not stores:
            if name is not None:
                raise ValueError("--store needs GPTODO_TASKS_PATH")
            return None
        selected, directory = select_store(stores, name)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    set_tasks_dir_for_command(directory)
    return selected


def check_all_stores(
    repo_root: Path, config: DirectoryConfig, *, include_subtasks: bool = True
) -> Dict[str, List[TaskInfo]]:
    """Categorize tasks by state; with GPTODO_TASKS_PATH, across every store.

    Each store is checked on its own and the per-state lists are concatenated,
    with every task tagged by its store. Other directory types are unchanged.
    """
    try:
        stores = get_task_stores()
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    if not stores or config.type_name != "tasks":
        return StateChecker(repo_root, config).check_all(include_subtasks=include_subtasks)
    merged: Dict[str, List[TaskInfo]] = {}
    for name, directory in stores:
        checker = StateChecker(repo_root, config, base_dir=directory)
        for state, tasks in checker.check_all(include_subtasks=include_subtasks).items():
            for task in tasks:
                task.store = name
            merged.setdefault(state, []).extend(tasks)
    return merged


def _store_keyed(task: TaskInfo, store: str, store_names: frozenset[str]) -> TaskInfo:
    """Copy ``task`` with its name and task deps addressed as ``store:id``.

    A plain dep id resolves within the task's own store; ``other:id`` names a
    task in another store and is kept. URLs are kept. The copy is in-memory
    only, so name-keyed readiness, graph and sequence code can run over the
    merged stores without equal ids in two stores colliding.
    """

    def key(dep: str) -> str:
        if dep.startswith(("http://", "https://")):
            return dep
        prefix, sep, _ = dep.partition(":")
        if sep and prefix in store_names:
            return dep
        return f"{store}:{dep}"

    return dataclasses.replace(
        task,
        name=f"{store}:{task.name}",
        store=store,
        requires=[key(d) for d in task.requires],
        depends=[key(d) for d in task.depends],
    )


class _StoreUniverse(Dict[str, TaskInfo]):
    """``store:id`` lookup over several stores, archived tasks included.

    Live tasks are held keyed by ``store:id``. A miss falls back to that
    store's own lazy archive lookup, so a dependency archived in its store
    resolves exactly as it does for a single store.
    """

    def __init__(
        self,
        live: Dict[str, TaskInfo],
        archives: Dict[str, _LazyArchiveTasks],
        store_names: frozenset[str],
    ) -> None:
        super().__init__(live)
        self._archives = archives
        self._store_names = store_names

    def _load(self, name: str) -> Optional[TaskInfo]:
        store, sep, task_id = name.partition(":")
        archive = self._archives.get(store) if sep else None
        if archive is None:
            return None
        task = archive.get(task_id)
        if task is None:
            return None
        keyed = _store_keyed(task, store, self._store_names)
        self[name] = keyed
        return keyed

    def copy(self) -> "_StoreUniverse":
        """Keep archive resolution through ``simulate_sequence``'s snapshot."""
        return _StoreUniverse(self, self._archives, self._store_names)

    def get(self, name: str, default: Any = None) -> Any:
        existing = super().get(name)
        if existing is not None:
            return existing
        return self._load(name) or default

    def __getitem__(self, name: str) -> TaskInfo:
        try:
            return super().__getitem__(name)
        except KeyError:
            task = self._load(name)
            if task is None:
                raise
            return task

    def __contains__(self, name: object) -> bool:
        if super().__contains__(name):
            return True
        return isinstance(name, str) and self._load(name) is not None


def load_store_keyed_tasks(
    stores: List[Tuple[str, Path]],
) -> Tuple[List[TaskInfo], Dict[str, TaskInfo]]:
    """Merged stores as ``store:id``-named tasks plus their dependency universe.

    For commands that resolve dependencies by name (``next``). Plain dep ids
    resolve within the owning store; ``requires: other:id`` resolves across
    stores. Tasks are copies; nothing is written.
    """
    store_names = frozenset(name for name, _ in stores)
    tasks: List[TaskInfo] = []
    archives: Dict[str, _LazyArchiveTasks] = {}
    for name, directory in stores:
        live = load_tasks(directory)
        archives[name] = build_dependency_universe({t.name: t for t in live}, directory)
        tasks.extend(_store_keyed(t, name, store_names) for t in live)
    return tasks, _StoreUniverse({t.name: t for t in tasks}, archives, store_names)
