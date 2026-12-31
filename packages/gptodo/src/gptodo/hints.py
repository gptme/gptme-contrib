"""What the views say when there is nothing to show: why, and what to do next."""

from __future__ import annotations

import glob
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List

from rich.console import Console
from rich.markup import escape

from gptodo.utils import (
    CONFIGS,
    TaskInfo,
    _terminal_at_head,
    task_has_waiting_blocker,
    task_is_waiting_for_date,
)

MAX_BLOCKED_SHOWN = 5


def dependency_blockers(
    task: TaskInfo,
    all_tasks: Dict[str, TaskInfo],
    issue_cache: Dict[str, Any] | None = None,
) -> List[str]:
    """Every dependency that keeps *task* out of ``ready``, in words.

    Same rules as ``is_task_ready``, which only answers yes or no.
    """
    reasons = []
    for req in task.requires or []:
        if isinstance(req, str) and req.startswith(("http://", "https://")):
            if ((issue_cache or {}).get(req) or {}).get("state") == "OPEN":
                reasons.append(f"{req} is open")
            continue
        dep = all_tasks.get(req)
        if dep is None:
            reasons.append(_missing_dependency(req, task.path.parent))
        elif req == task.name:
            reasons.append("it depends on itself")
        elif dep.state not in ("done", "cancelled"):
            suffix = ", and depends on this task" if task.name in (dep.requires or []) else ""
            reasons.append(f"{req} is {dep.state}{suffix}")
        elif dep.path is not None and not _terminal_at_head(Path(dep.path)):
            reasons.append(f"{req} is {dep.state}, but that change is not committed to git yet")
    return reasons


def _blockers(task: TaskInfo, all_tasks: Dict[str, TaskInfo], issue_cache: Any) -> List[str]:
    if task_has_waiting_blocker(task):
        return [f"waiting for: {task.metadata.get('waiting_for') or 'something (state: waiting)'}"]
    if task_is_waiting_for_date(task):
        return [f"hidden until {task.wait}"]
    return dependency_blockers(task, all_tasks, issue_cache)


def print_nothing_ready(
    console: Console,
    tasks: Iterable[TaskInfo],
    all_tasks: Dict[str, TaskInfo],
    issue_cache: Dict[str, Any] | None = None,
) -> None:
    """Name the open tasks that are not ready, each with its reason."""
    blocked = [(t, _blockers(t, all_tasks, issue_cache)) for t in tasks]
    blocked = [(t, reasons) for t, reasons in blocked if reasons]
    if not blocked:
        console.print("[dim]No open task matches. All tasks: gptodo status --full[/]")
        return
    for task, reasons in blocked[:MAX_BLOCKED_SHOWN]:
        console.print(f"  {escape(task.name)}: {escape('; '.join(reasons))}", soft_wrap=True)
    if len(blocked) > MAX_BLOCKED_SHOWN:
        console.print(f"  … and {len(blocked) - MAX_BLOCKED_SHOWN} more")


def has_task_files(tasks_dir: Path) -> bool:
    """Whether *tasks_dir* holds a file that is meant to be a task, readable or not."""
    return any(not CONFIGS["tasks"].is_special(p) for p in tasks_dir.glob("*.md"))


def print_no_tasks(console: Console, *tasks_dirs: Path) -> None:
    """An empty workspace: where gptodo looked, and how to make the first task.

    Without a directory (the caller was given files, none of them a task) only
    the fact is printed.
    """
    where = f" in {escape(', '.join(map(str, tasks_dirs)))}" if tasks_dirs else ""
    console.print(f"[yellow]No tasks found[/]{where}", soft_wrap=True)
    if any(map(has_task_files, tasks_dirs)):
        console.print("Some files there could not be read. Run: gptodo lint")
    elif tasks_dirs:
        console.print('Create the first one: gptodo add "My first task"')


def _missing_dependency(dep: str, tasks_dir: Path) -> str:
    """Why the loader does not know *dep*: no such file, or one it cannot read."""
    file = f"{glob.escape(dep.rpartition(':')[2])}.md"  # store:id with GPTODO_TASKS_PATH
    found = [*tasks_dir.glob(file), *tasks_dir.glob(f"archive/**/{file}")]
    if any(not CONFIGS["tasks"].is_special(p) for p in found):
        return f"{dep} could not be read (run: gptodo lint)"
    return f"{dep} does not exist (renamed or deleted?)"


def dependency_id(value: str, tasks_dir: Path, *, must_exist: bool = True) -> str:
    """The id for a dependency given as a file, like task arguments may be.

    ``beta.md``, ``tasks/beta.md`` and ``tasks/archive/2026/beta.md`` become
    ``beta``, unless *must_exist* and there is no such task. Dependencies match
    by id only, so stored as written they block forever. URLs, ids of another
    store and paths into another folder are returned unchanged.
    """
    path = Path(value)
    name = path.name.removesuffix(".md")
    if value == name:
        return value
    home = tasks_dir.resolve()
    folders = [path.parent.resolve(), (home / path.parent).resolve()]
    if path.parts[:1] == ("tasks",):  # as seen from the workspace root
        folders.append(home.joinpath(*path.parts[1:-1]).resolve())
    if not any(f == home or f.is_relative_to(home / "archive") for f in folders):
        return value
    file = f"{glob.escape(name)}.md"
    if must_exist and not any([*tasks_dir.glob(file), *tasks_dir.glob(f"archive/**/{file}")]):
        return value
    return name


# Latin letters that Unicode does not split into a base letter and an accent.
_UNSPLIT_LETTERS = str.maketrans(
    {
        **{"ø": "o", "æ": "ae", "œ": "oe", "ß": "ss", "þ": "th", "ð": "d", "đ": "d"},
        **{"ł": "l", "ħ": "h", "ŧ": "t", "ŋ": "ng", "ı": "i"},
    }
)


def title_slug(title: str, max_length: int = 50) -> str:
    """The id a title gets; empty without Latin letters or digits.

    Accented letters keep their base letter: "Köp mjölk" is ``kop-mjolk``.
    """
    split = unicodedata.normalize("NFKD", title.lower().translate(_UNSPLIT_LETTERS))
    plain = "".join(c for c in split if not unicodedata.combining(c))
    return _ascii_slug(plain, max_length)


def _ascii_slug(text: str, max_length: int) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:max_length].rstrip("-")


def not_found_detail(task_id: str, tasks_dir: Path) -> str:
    """What to add to "not found": the file cannot be read, or the id was a title."""
    name = Path(task_id).name.removesuffix(".md")
    file = tasks_dir / f"{name}.md"
    if file.is_file() and not CONFIGS["tasks"].is_special(file):  # a README is not a task
        return f" ({file} exists but could not be read; run: gptodo lint)"
    # A title may contain "/". Older ids dropped accented letters: "k-p-mj-lk".
    for slug in (title_slug(task_id), title_slug(name), _ascii_slug(task_id, 50)):
        if slug and slug != name and (tasks_dir / f"{slug}.md").is_file():
            return f" (did you mean {slug}?)"
    return ""


def dependency_warnings(
    task_name: str, added: Iterable[str], all_tasks: Dict[str, TaskInfo], tasks_dir: Path
) -> List[str]:
    """Problems with dependencies just added: unknown, itself, or a circle.

    Only for those that count (``depends`` is not read beside ``requires``) and
    that this workspace can judge: not URLs or ids of another store.
    """
    task = all_tasks.get(task_name)
    counted = task.requires if task else []
    warnings = []
    for dep in added:
        if dep not in counted or ":" in dep:
            continue
        dep_task = all_tasks.get(dep)
        if dep == task_name:
            warnings.append(f"{task_name} now depends on itself and can never become ready")
        elif dep_task is None:
            reason = _missing_dependency(dep, tasks_dir)
            warnings.append(f"{task_name} stays blocked: {reason}")
        elif path := dependency_chain(dep, task_name, all_tasks):
            circle = " -> ".join([task_name, *path])
            warnings.append(f"these tasks now wait for each other: {circle}")
    return warnings


def dependency_chain(start: str, goal: str, all_tasks: Dict[str, TaskInfo]) -> List[str]:
    """The chain of unfinished dependencies from *start* to *goal*, or an empty list.

    A finished task waits for nothing, so no chain leads through one.
    """
    stack, seen = [[start]], {start}
    while stack:
        path = stack.pop()
        task = all_tasks.get(path[-1])
        if task is None or task.state in ("done", "cancelled"):
            continue
        for dep in task.requires or []:
            if dep == goal:
                return [*path, dep]
            if dep not in seen:
                seen.add(dep)
                stack.append([*path, dep])
    return []
