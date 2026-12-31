"""Which tasks ``gptodo expire`` may reap.

A task expires when it sat untouched in the queue for the whole window. The clock
is the latest of:

- ``created``
- its last change (``modified`` field, file mtime, last git commit), so a task that
  was just returned to the queue, by whatever route, gets a full window
- a ``wait:`` date, once that has passed

Reading these never writes to a task file. All comparisons are in UTC, from the raw
frontmatter: ``load_tasks`` converts ``created`` to naive local time, which would
shift the boundary by the machine's UTC offset.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Dict, Iterable, List, Optional, Set

from gptodo.archive import _git, _git_commit_times, _last_change, _to_utc
from gptodo.utils import TaskInfo, load_tasks

# States `expire --state` accepts. Live states (active, waiting, ready_for_review)
# are never reaped: age there is a symptom, not queue rot.
EXPIRE_ELIGIBLE_STATES: List[str] = ["backlog", "todo", "someday"]

# States reaped by default. `someday` is where deliberate maybes are parked.
EXPIRE_DEFAULT_STATES: List[str] = ["backlog", "todo"]

# Default window (quiet days) after which an eligible task expires.
EXPIRE_DEFAULT_DAYS: int = 90

_KEPT_PRIORITIES = ("high", "urgent")
_CLOSED_STATES = ("done", "cancelled", "expired")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _dependencies(tasks: Iterable[TaskInfo]) -> Set[str]:
    """Names of what ``tasks`` depend on."""
    return {str(dep) for task in tasks for dep in [*task.requires, *task.depends]}


def restore_needed(tasks_dir: Path, expired: List[TaskInfo]) -> Set[str]:
    """Put back the tasks this run ``expired`` that an unfinished task depends on after all.

    Each task is written under its own lock, so one of a circle can be edited, and
    thereby kept, while the others expire. A dependency can also be added meanwhile.
    Returns the names of the tasks that did not stay expired.
    """
    from yaml import YAMLError

    from gptodo.lifecycle import TransitionError, mutate_task

    left = {task.name: task for task in expired}
    restored: Set[str] = set()
    # Read again: a dependency can be added to any task during the run.
    fresh = load_tasks(tasks_dir) if left else []
    needed = _dependencies(task for task in fresh if task.state not in _CLOSED_STATES)
    while names := needed & left.keys():
        for task in [left.pop(name) for name in names]:
            # A task that is no longer `expired` was already revived by someone else.
            with suppress(TransitionError, FileNotFoundError, YAMLError):
                mutate_task(
                    task.path,
                    patch={"state": task.state, "expired_from": None, "expired_at": None},
                    expected_state="expired",
                )
        restored |= names
        needed = _dependencies(task for task in fresh if task.name in names)
    return restored


def without_needed(candidates: List[TaskInfo], all_tasks: Iterable[TaskInfo]) -> List[TaskInfo]:
    """Leave out candidates that an unfinished task depends on.

    Tasks that depend on each other in a circle can't keep each other: the circle goes
    as a whole, or stays as a whole if one of its tasks is no candidate or is needed
    from outside.
    """
    dependents: Dict[str, Set[str]] = {}
    for task in all_tasks:
        if task.state not in _CLOSED_STATES:
            for dep in [*task.requires, *task.depends]:
                dependents.setdefault(str(dep), set()).add(task.name)

    kept = {task.name: task for task in candidates}

    def in_a_circle(name: str) -> bool:
        """Whether all that depends on the task is also, through others, needed by it."""
        needs: Set[str] = set()
        todo = [name]
        while todo:
            task = kept[todo.pop()]
            for dep in map(str, [*task.requires, *task.depends]):
                if dep in kept and dep not in needs:
                    needs.add(dep)
                    todo.append(dep)
        return dependents[name] <= needs

    # A task that stays keeps what it depends on, so look again until nothing changes.
    while needed := [name for name in kept if name in dependents and not in_a_circle(name)]:
        for name in needed:
            del kept[name]
    return list(kept.values())


def quiet_since(
    task: TaskInfo, *, in_git: bool = False, git_times: Optional[Dict[str, int]] = None
) -> Optional[datetime]:
    """When the task was last touched or became workable (UTC); None if unreadable."""
    changed = _last_change(task, in_git, git_times)
    if changed is None:
        return None
    stamps = [changed]
    for value in (task.metadata.get("created"), task.wait):
        stamp = _to_utc(value) if value is not None else None
        if stamp is not None:
            stamps.append(stamp)
    return max(stamps)


def is_expirable(
    task: TaskInfo,
    cutoff: datetime,
    states: Collection[str],
    *,
    in_git: bool = False,
    git_times: Optional[Dict[str, int]] = None,
) -> bool:
    """Whether ``task`` by itself may be reaped: eligible, not marked as kept, quiet
    since ``cutoff``. What depends on it is up to `without_needed`.

    A future ``wait:`` is later than any cutoff, so it needs no check of its own.
    """
    if task.state not in states or task.recur:
        return False
    if str(task.priority or "").lower() in _KEPT_PRIORITIES:
        return False
    # `value:` says why a task matters; `internal` is the one kind that does not
    # claim more than ordinary work.
    value = task.metadata.get("value")
    if value is not None and not (isinstance(value, dict) and value.get("kind") == "internal"):
        return False
    quiet = quiet_since(task, in_git=in_git, git_times=git_times)
    return quiet is not None and quiet <= cutoff


class ExpiryPolicy:
    """One run's rules, used both to pick candidates and again under the write lock."""

    def __init__(
        self,
        tasks_dir: Path,
        all_tasks: List[TaskInfo],
        cutoff: datetime,
        states: Collection[str],
    ) -> None:
        self.cutoff = cutoff
        self.states = states
        self.in_git = False
        self.git_times: Optional[Dict[str, int]] = None
        # Reading git history is slow on a large repo: only do it for tasks that
        # frontmatter and mtime already call quiet.
        self.candidates = without_needed([t for t in all_tasks if self.allows(t)], all_tasks)
        if self.candidates and _git(tasks_dir, "rev-parse", "--is-inside-work-tree"):
            self.in_git = True
            self.git_times = _git_commit_times(tasks_dir)
            self.candidates = without_needed(
                [task for task in self.candidates if self.allows(task)], all_tasks
            )

    def allows(self, task: TaskInfo) -> bool:
        return is_expirable(
            task,
            self.cutoff,
            self.states,
            in_git=self.in_git,
            git_times=self.git_times,
        )

    def quiet_since(self, task: TaskInfo) -> datetime:
        quiet = quiet_since(task, in_git=self.in_git, git_times=self.git_times)
        assert quiet is not None  # only called for candidates
        return quiet
