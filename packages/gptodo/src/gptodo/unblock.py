"""Auto-unblocking functionality for gptodo.

When a task is marked as done, automatically update dependent tasks:
1. Find all tasks with `requires: [<task_id>]` or `waiting_for: <task>`
2. Check if all dependencies are now satisfied
3. Clear `waiting_for` if it was pointing to the completed task, and release
   a waiting task with no remaining gate to todo
4. Report which tasks were unblocked
"""

import warnings
from pathlib import Path
from typing import Dict, List, Tuple

from gptodo.frontmatter_compat import frontmatter

from gptodo.utils import TaskInfo, build_dependency_universe, load_tasks
from gptodo.waiting import WaitType, parse_waiting_for


def find_dependent_tasks(
    completed_task_id: str,
    all_tasks: List[TaskInfo],
) -> List[TaskInfo]:
    """Find all tasks that depend on the completed task.

    A task depends on the completed task if:
    - `requires` contains the completed task ID
    - `depends` contains the completed task ID (accepted alias)
    - `waiting_for` contains the completed task ID (string, dict, or list format)

    Args:
        completed_task_id: ID/name of the task that was completed
        all_tasks: List of all tasks

    Returns:
        List of tasks that depend on the completed task
    """
    dependent_tasks = []

    for task in all_tasks:
        # Skip the completed task itself
        if task.id == completed_task_id or task.name == completed_task_id:
            continue

        # Check requires (canonical)
        if completed_task_id in task.requires:
            dependent_tasks.append(task)
            continue

        # Check depends (accepted alias)
        if completed_task_id in task.depends:
            dependent_tasks.append(task)
            continue

        # Check waiting_for field (supports string, dict, and list formats)
        conditions = parse_waiting_for(task.metadata)
        for condition in conditions:
            # For TASK type, check if ref matches the completed task
            if condition.type == WaitType.TASK and completed_task_id in condition.ref:
                dependent_tasks.append(task)
                break

    return dependent_tasks


def _fresh_state(task: TaskInfo) -> str | None:
    try:
        value = frontmatter.load(task.path).metadata.get("state")
        return value if isinstance(value, str) else None
    except OSError:
        return None


def dependencies_done(metadata: Dict, tasks: Dict, issue_cache: Dict | None = None) -> bool:
    """Whether every ``requires``/``depends`` entry is known to be finished."""
    for dep_name in list(metadata.get("requires") or []) + list(metadata.get("depends") or []):
        # A URL gate must be known closed before a state transition;
        # absent or unknown cache entries cannot prove it resolved.
        if isinstance(dep_name, str) and dep_name.startswith(("http://", "https://")):
            cached = (issue_cache or {}).get(dep_name)
            if not cached or cached.get("state") != "CLOSED":
                return False
            continue
        # An unknown dependency is assumed to still block.
        dep_task = tasks.get(dep_name)
        if dep_task is None or _fresh_state(dep_task) not in ("done", "cancelled"):
            return False
    return True


def release_if_unblocked(metadata: Dict, tasks: Dict, issue_cache: Dict | None = None) -> bool:
    """Move a waiting task's metadata to todo when nothing still blocks it.

    A ``wait:`` date, ``probe:`` or typed ``gate:`` has its own release path, so
    neither a finished dependency nor a cleared condition releases past one.
    """
    if metadata.get("state") != "waiting":
        return False
    if any(metadata.get(field) for field in ("waiting_for", "wait", "probe", "gate")):
        return False
    if not dependencies_done(metadata, tasks, issue_cache):
        return False
    metadata["state"] = "todo"
    for field in ("wait_kind", "recheck_after"):
        metadata.pop(field, None)
    return True


def auto_unblock_tasks(
    completed_task_ids: List[str],
    all_tasks: List[TaskInfo],
    tasks_dir: Path,
    issue_cache: Dict | None = None,
) -> List[Tuple[str, str]]:
    """Auto-unblock tasks that were waiting on completed tasks.

    Args:
        completed_task_ids: IDs/names of tasks that were marked done
        all_tasks: List of all tasks
        tasks_dir: Path to the tasks directory
        issue_cache: Optional cache of issue states for URL-based requires

    Returns:
        List of (task_id, action) tuples describing what was unblocked:
        - ("task-name", "cleared waiting_for")
        - ("task-name", "now ready")
    """
    unblocked: List[Tuple[str, str]] = []

    # Build task lookup dict. Archived prerequisites resolve too, so a task
    # whose other dependency was archived is not reported as still blocked.
    tasks_by_id = {t.id: t for t in all_tasks}
    tasks_by_name = {t.name: t for t in all_tasks}
    all_tasks_dict = build_dependency_universe({**tasks_by_id, **tasks_by_name}, tasks_dir)

    for completed_id in completed_task_ids:
        # Find tasks that depend on this completed task
        dependent_tasks = find_dependent_tasks(completed_id, all_tasks)

        for task in dependent_tasks:
            # Skip if task is already done/cancelled
            if task.state in ["done", "cancelled"]:
                continue

            changes_made = []

            from gptodo.lifecycle import mutate_task, TransitionError

            def prepare(post):
                completed = all_tasks_dict.get(completed_id)
                if completed is None or _fresh_state(completed) not in ("done", "cancelled"):
                    raise TransitionError("Completion was revoked")
                if post.metadata.get("state") in ("done", "cancelled"):
                    raise TransitionError("Dependent became terminal")
                before = dict(post.metadata)
                # Clear waiting_for if it was pointing to the completed task
                waiting_for = post.metadata.get("waiting_for", "")

                # Handle legacy string format
                if isinstance(waiting_for, str) and completed_id in waiting_for:
                    # Only clear if this was the only thing being waited on
                    # Check for exact match (with optional whitespace)
                    waiting_for_stripped = waiting_for.strip()
                    if waiting_for_stripped == completed_id:
                        # Exact match - clear both fields
                        post.metadata.pop("waiting_for", None)
                        post.metadata.pop("waiting_since", None)
                        changes_made.append("cleared waiting_for")
                    else:
                        # Partial match - task ID is mentioned but there's more text
                        # This could be multiple tasks or descriptive text like "PR #123 review"
                        # Don't clear, but note the dependency was resolved
                        changes_made.append(f"dependency {completed_id} resolved (still waiting)")

                # Handle structured formats (dict or list)
                elif isinstance(waiting_for, (dict, list)):
                    # Preserve the complete unresolved condition dictionaries,
                    # including caller evidence/extensions, not just the parser's
                    # reduced type/ref projection.
                    conditions = [waiting_for] if isinstance(waiting_for, dict) else waiting_for
                    remaining_conditions = []
                    cleared_any = False
                    for condition in conditions:
                        # A bare string is shorthand for a task condition.
                        if (isinstance(condition, str) and condition.strip() == completed_id) or (
                            isinstance(condition, dict)
                            and condition.get("type", "task") == "task"
                            and completed_id == condition.get("ref")
                        ):
                            cleared_any = True
                        else:
                            remaining_conditions.append(condition)

                    if cleared_any:
                        if not remaining_conditions:
                            # All conditions cleared
                            post.metadata.pop("waiting_for", None)
                            post.metadata.pop("waiting_since", None)
                            changes_made.append("cleared waiting_for")
                        else:
                            # Some conditions remain - update to remaining only
                            if len(remaining_conditions) == 1:
                                post.metadata["waiting_for"] = remaining_conditions[0]
                            else:
                                post.metadata["waiting_for"] = remaining_conditions
                            changes_made.append(
                                f"dependency {completed_id} resolved (still waiting)"
                            )

                # Resolving the last blocker releases a waiting task to todo,
                # even if waiting_for cleared on an earlier completion.
                was_waiting = post.metadata.get("state") == "waiting"
                released = release_if_unblocked(post.metadata, all_tasks_dict, issue_cache)

                # A task left waiting (gate, probe, wait) is not ready.
                if (
                    (released or not was_waiting)
                    and dependencies_done(post.metadata, all_tasks_dict, issue_cache)
                    and not post.metadata.get("waiting_for")
                    and "cleared waiting_for" not in changes_made
                ):
                    changes_made.append("now ready")
                if released:
                    changes_made.append("moved to todo")

                return [
                    ("set", key, post.metadata.get(key))
                    for key in before.keys() | post.metadata.keys()
                    if before.get(key) != post.metadata.get(key)
                ]

            try:
                mutate_task(
                    task.path, prepare=prepare, expected_state=task.state, completion_effects=False
                )
            except (TransitionError, OSError):
                continue
            if changes_made:
                unblocked.append((task.name, ", ".join(changes_made)))

    return unblocked


_FAN_IN_GATE_PREFIX = "Parent fails the done gate: "


def check_fan_in_completion(
    completed_task: TaskInfo,
    all_tasks: list,
    tasks_dir: Path,
) -> tuple[str, str] | None:
    """Check if a completed subtask causes its parent to complete (fan-in).

    When a spawned subtask completes, check if all sibling subtasks are done.
    If so, mark the parent task as done, completing the fan-in pattern.

    Args:
        completed_task: The task that was just completed
        all_tasks: List of all tasks for lookup
        tasks_dir: Path to the tasks directory

    Returns:
        Tuple of (parent_task_id, action) if parent was completed, None otherwise
    """
    # Check if this task was spawned from a parent
    if not completed_task.spawned_from:
        return None

    parent_id = completed_task.spawned_from

    # Build task lookup dict
    tasks_by_id = {t.id: t for t in all_tasks}
    tasks_by_name = {t.name: t for t in all_tasks}
    all_tasks_dict = {**tasks_by_id, **tasks_by_name}

    # Find the parent task
    parent_task = all_tasks_dict.get(parent_id)
    if not parent_task:
        return None

    # Skip if parent is already done/cancelled
    if parent_task.state in ["done", "cancelled"]:
        return None

    from gptodo.lifecycle import mutate_task, TransitionError, done_gate_blockers
    from gptodo.utils import parse_recur_interval

    def prepare(post):
        if post.metadata.get("state") in ("done", "cancelled"):
            raise TransitionError("Parent is already terminal")
        spawned = post.metadata.get("spawned_tasks", [])
        if not spawned:
            raise TransitionError("No spawned children")
        # Missing children fail closed. A stale loaded child cannot prove done.
        fresh_tasks = load_tasks(tasks_dir)
        fresh_lookup = {
            **{task.id: task for task in fresh_tasks},
            **{task.name: task for task in fresh_tasks},
        }
        for child_id in spawned:
            child = fresh_lookup.get(child_id)
            if child is None or _fresh_state(child) not in ("done", "cancelled"):
                raise TransitionError(f"Unfinished or missing child: {child_id}")
        # Same done gate as `edit --set state done`: a parent with open
        # checkboxes or an unverified success_criterion stays active.
        recur = post.metadata.get("recur")
        problems, unverified = done_gate_blockers(
            post.metadata,
            str(post.content),
            will_reset=bool(recur) and parse_recur_interval(str(recur)) is not None,
        )
        if problems or unverified:
            detail = list(problems)
            if unverified:
                detail.append("success_criterion has no `verified` evidence")
            raise TransitionError(_FAN_IN_GATE_PREFIX + "; ".join(detail))
        return [("set", "state", "done")]

    try:
        result = mutate_task(parent_task.path, prepare=prepare, expected_state=parent_task.state)
    except TransitionError as exc:
        # Nothing re-runs fan-in once the parent is fixed, so a gate hold must be visible.
        if str(exc).startswith(_FAN_IN_GATE_PREFIX):
            warnings.warn(
                f"Fan-in held for parent '{parent_task.id}': {exc}. "
                "Fix it, then close the parent with `edit --set state done`.",
                stacklevel=2,
            )
        return None
    except OSError:
        return None
    if result.effective_state != "done":
        return None
    return (parent_task.id, "all subtasks done (fan-in complete)")


def auto_unblock_with_fan_in(
    completed_task_ids: List[str],
    all_tasks: list,
    tasks_dir: Path,
    issue_cache: Dict | None = None,
) -> List[Tuple[str, str]]:
    """Auto-unblock tasks and handle fan-in completion aggregation.

    This is the main entry point that combines:
    1. Standard auto-unblocking (clearing waiting_for, checking deps)
    2. Fan-in completion (marking parent done when all subtasks complete)

    Args:
        completed_task_ids: IDs/names of tasks that were marked done
        all_tasks: List of all tasks
        tasks_dir: Path to the tasks directory
        issue_cache: Optional cache of issue states for URL-based requires

    Returns:
        List of (task_id, action) tuples describing what was unblocked/completed
    """
    results: List[Tuple[str, str]] = []

    # Build task lookup dict
    tasks_by_id = {t.id: t for t in all_tasks}
    tasks_by_name = {t.name: t for t in all_tasks}
    all_tasks_dict = {**tasks_by_id, **tasks_by_name}

    # Track newly completed parent tasks for recursive unblocking
    newly_completed = list(completed_task_ids)

    # First, check for fan-in completions
    for task_id in completed_task_ids:
        completed_task = all_tasks_dict.get(task_id)
        if completed_task:
            fan_in_result = check_fan_in_completion(completed_task, all_tasks, tasks_dir)
            if fan_in_result:
                results.append(fan_in_result)
                # Add parent to list for recursive unblocking
                newly_completed.append(fan_in_result[0])

    # Then do standard auto-unblocking for all completed tasks (including parents)
    unblock_results = auto_unblock_tasks(newly_completed, all_tasks, tasks_dir, issue_cache)
    results.extend(unblock_results)

    return results
