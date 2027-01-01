#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "click>=8.0.0",
#     "rich>=13.0.0",
#     "python-frontmatter>=1.1.0",
#     "tabulate>=0.9.0",
#     "tomli>=2.0.1; python_version < '3.11'",
# ]
# [tool.uv]
# exclude-newer = "2024-04-01T00:00:00Z"
# ///

"""Task verification and status CLI for gptme agents.

Features:
- Status views
- Task metadata verification
- Dependency validation
- Link checking
"""

import json
import logging
import math
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Dict,
    List,
    NoReturn,
    Set,
)

import click
from gptodo.claims import get_claimed_task_ids
from gptodo.frontmatter_compat import frontmatter
from rich.console import Console
from rich.markup import escape as markup_escape
from rich.table import Table
from tabulate import tabulate
import yaml  # type: ignore[import-untyped]

# Import agent registry (Phase 1 of multi-agent coordination)
from gptodo.agents import (
    DEFAULT_HEARTBEAT_TIMEOUT_MINUTES,
    cleanup_stale_agents,
    list_agents,
)

# Import checker functionality (Issue #255: Claude Code-inspired patterns)
from gptodo.checker import (
    VALID_TRANSITIONS,
    CheckerConfig,
    poll_task_completion,
    run_checker,
)

from gptodo import __version__
from gptodo.hints import (
    dependency_chain,
    dependency_id,
    dependency_warnings,
    has_task_files,
    not_found_detail,
    print_no_tasks,
    print_nothing_ready,
    title_slug,
)

# Import dependency tree visualization (Issue #255)
from gptodo.deptree import (
    build_dependency_graph,
    compute_unblocking_power,
    detect_circular_dependencies,
    get_dependency_tree,
    render_dag_mermaid,
    render_full_dag_ascii,
)

# Import core business logic from lib
from gptodo.lib import (
    fetch_github_issues,
    fetch_linear_issues,
    generate_task_content,
    generate_task_filename,
    map_priority_from_labels,
    yaml_inline,
)

# Import subagent functionality (Issue #255: Multi-Agent Collaboration)
from gptodo.subagent import (
    SESSION_STATUSES,
    CoordinationUnavailable,
    check_session,
    cleanup_sessions,
    get_session_output,
    kill_session,
    list_sessions,
    spawn_agent,
)

# Import greedy sequential ("what's next, then next") simulation
from gptodo import expiry
from gptodo.archive import _to_utc
from gptodo.expiry import (
    EXPIRE_DEFAULT_DAYS,
    EXPIRE_DEFAULT_STATES,
    EXPIRE_ELIGIBLE_STATES,
)
from gptodo.sequence import SequenceStep, shortfall_note, simulate_sequence

# Import unblocking functionality with fan-in support

# Import interactive browse helpers (fzf list/TUI scripts and pager fallback)
from gptodo.browse import (
    browse_fzf,
    browse_pager,
    filter_browse_tasks,
    get_browse_lines,
    normalize_browse_state,
)
from gptodo.gate import parse_gate
from gptodo.gate_sweep import MAX_INTERVAL
from gptodo.lint_paths import LintPathResolver
from gptodo.probe_receipts import last_probe_check

# Import utilities directly from utils
# Using absolute imports (not relative) for uv script compatibility
from gptodo.stores import (
    caller_repo_root,
    check_all_stores,
    get_task_stores_or_usage_error,
    is_claimed,
    load_store_keyed_tasks,
    owning_store_id,
    route_task_ids,
    use_named_store,
    use_owning_store,
)
from gptodo.utils import (
    # Constants
    CONFIGS,
    DEPRECATED_FRONTMATTER_FIELDS,
    STATE_EMOJIS,
    STATE_STYLES,
    # Data classes
    DirectoryConfig,
    TaskInfo,
    # Phase 5: Effective state CLI (bob#240)
    compute_effective_state,
    # URLs
    extract_external_urls,
    tracked_issue_keys,
    tracking_key,
    fetch_github_issue_details,
    fetch_github_issue_state,
    fetch_linear_issue_state,
    fetch_url_state,
    # Core utilities
    build_dependency_universe,
    check_links,
    skipped_subtask_items,
    fill_subtask_counts,
    find_repo_root,
    get_task_stores,
    load_store_tasks,
    task_store_key,
    get_blocking_reasons,
    _as_list,
    _terminal_at_head,
    # Cache
    get_cache_path,
    has_new_activity,
    SELECTABLE_STATES,
    is_selectable,
    is_task_ready,
    is_valid_recur_value,
    resets_on_done,
    KNOWN_FRONTMATTER_FIELDS,
    lint_frontmatter_fields,
    resolve_known_frontmatter_fields,
    task_has_waiting_blocker,
    task_is_waiting_for_date,
    task_gate_deadline_passed,
    task_wait_gate_passed,
    task_matches_pool_filter,
    task_pool,
    load_cache,
    load_tasks,
    normalize_state,
    # Phase 4: Effective state computation (bob#240)
    parse_tracking_ref,
    resolve_tasks,
    task_to_dict,
    update_cache,
)

# Import generate-queue command (migrated from argparse to Click)
from gptodo.generate_queue import generate_queue

# Import worktree workflow (Issue #246)
from gptodo.worktree import (
    cleanup_merged_worktrees,
    create_pr_from_worktree,
    create_worktree,
    get_worktree_status,
    list_worktrees,
    merge_worktree,
    remove_worktree,
)

# Keep console instance for CLI output
console = Console()


# Printed whenever a task is parked into waiting. A wait whose blocker is a step
# the caller could take itself is a silent stall: ask before the park lands.
PARK_SELF_CHECK = (
    "{name} is now waiting. Can you do this yourself? Then do it and set the task back "
    "to todo. If not, record what ends the wait: --set waiting_for 'who or what', "
    "--set wait DATE, or --set probe 'COMMAND' that succeeds once it is over."
)


def _print_park_self_check(name: str) -> None:
    click.echo(PARK_SELF_CHECK.format(name=name), err=True)


DEFAULT_LIST_LIMIT = 50


@click.group()
@click.version_option(__version__, prog_name="gptodo")
@click.option("-v", "--verbose", is_flag=True, help="Show debug messages.")
@click.option(
    "--tasks-dir",
    type=click.Path(exists=False, file_okay=False, resolve_path=True),
    envvar="GPTODO_TASKS_DIR",
    help="Path to tasks directory (overrides auto-detection). Can also be set via GPTODO_TASKS_DIR env var.",
)
def cli(verbose, tasks_dir):
    """gptodo: tasks as Markdown files in your git repository.

    \b
    First steps:
      gptodo add "Write the README"            create tasks/write-the-readme.md
      gptodo next                              what to work on
      gptodo edit write-the-readme --set state done

    \b
    Features:
    - Status views (list, show, status, next, ready)
    - Task metadata editing (edit): state, priority, tags, dependencies, and more
    - Recurring tasks (recur: 7d, weekly, monthly, yearly, or cron expressions)
    - Dependency validation and blocking analysis (effective, check-waiting, dep)
    - Sub-agent spawning and management (spawn, sessions, run)
    - GitHub/Linear issue import and syncing (import, fetch, sync)
    - Task locking, claims, and stale detection
    - Link checking and task integrity verification

    \b
    Frontmatter fields (set via `gptodo edit TASK --set field value`):
        state: backlog|todo|active|waiting|ready_for_review|done|cancelled|someday|draft
        priority: high|medium|low
        task_type: project|action
        assigned_to: any name
        created: ISO 8601 date/datetime
        recur: 7d|14d|24h|weekly|monthly|yearly|cron-expression (recurring tasks)
        wait: ISO 8601 date/datetime (hide from queue until this date)
        next_action: string (GTD)
        waiting_for: string (GTD)
        waiting_since: date (GTD)
        parent: string (parent task ID)
        success_criterion: string (verifiable "done" gate)
        verified: string (what was measured, where, the value, the date)
        tracking_issue: string (human URL of the live coordination issue/PR)
        upstream_coordination_id: string (machine claim key, e.g. github:OWNER/REPO#NUM)
        depends: list (dependencies; requires is an accepted alias)
        requires: list (dependency references)
        tags: list
        tracking: list (external issue/PR URLs)
        related: list
        output_types: list

    Documentation: https://github.com/gptme/gptme-contrib/tree/master/packages/gptodo
    """
    log_level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=log_level, format="%(levelname)s: %(message)s")

    # Set GPTODO_TASKS_DIR if provided via CLI
    # This allows find_repo_root to pick it up.
    # Restore the old value on context close to avoid leaking into subsequent
    # in-process CliRunner calls in tests.
    if tasks_dir:
        _old_tasks_dir = os.environ.get("GPTODO_TASKS_DIR")
        os.environ["GPTODO_TASKS_DIR"] = tasks_dir

        def _restore_tasks_dir_env() -> None:
            if _old_tasks_dir is None:
                os.environ.pop("GPTODO_TASKS_DIR", None)
            else:
                os.environ["GPTODO_TASKS_DIR"] = _old_tasks_dir

        click.get_current_context().call_on_close(_restore_tasks_dir_env)


def _plain(value: object) -> str:
    """Text from a task file, escaped so Rich prints it instead of parsing it.

    Frontmatter values can be any YAML type, so convert first.
    """
    return markup_escape(str(value))


def _gate_receipt_line(task: TaskInfo) -> str | None:
    """The last ``gate sweep`` receipt for *task*, or a never-checked note for a gate."""
    from gptodo.gate_sweep import task_receipt_line

    return task_receipt_line(task)


def _add_gate_rows(table: Table, task: TaskInfo) -> None:
    raw = task.metadata.get("gate")
    if isinstance(raw, dict):
        parts = [str(raw.get("kind", "?"))]
        for field in ("ref", "actor", "deadline", "on_timeout", "escalated"):
            if raw.get(field) is not None:
                parts.append(f"{field}={raw[field]}")
        table.add_row("Gate", markup_escape(" ".join(parts)))
    receipt = _gate_receipt_line(task)
    if receipt:
        table.add_row("Gate check", markup_escape(receipt))


@cli.command("show")
@click.argument("task_id", required=False)
@click.option("--render/--raw", default=False, help="Render markdown content")
def show_(task_id, render):
    """Show detailed information about a task.

    If task_id is not provided, it will show the first task found.
    """
    if task_id:
        (task_id,) = use_owning_store([task_id])
    show(task_id, render=render)


def show(task_id, render=False, tasks_dir: Path | None = None):
    """Show detailed information about a task.

    ``tasks_dir`` overrides the auto-detected ``tasks/`` directory, for callers
    that already know which store owns the task (``next`` over
    ``GPTODO_TASKS_PATH``, where a store need not be named ``tasks``).
    """
    if render:
        from rich.theme import Theme

        # Use FZF_PREVIEW_COLUMNS if available (set by fzf for preview commands)
        # so Rich wraps at the correct width — prevents fzf wrap arrows and
        # ensures code block backgrounds extend to full width
        preview_width = int(os.environ.get("FZF_PREVIEW_COLUMNS") or 0) or None
        console = Console(
            force_terminal=True,
            width=preview_width,
            theme=Theme(
                {
                    "markdown.h1": "bold bright_cyan",
                    "markdown.h2": "bold bright_green",
                    "markdown.h3": "bold bright_yellow",
                    "markdown.h4": "bold bright_magenta",
                    "markdown.code": "on grey23",
                }
            ),
        )
    else:
        console = Console()
    repo_root = find_repo_root(Path.cwd())
    if tasks_dir is None:
        tasks_dir = repo_root / "tasks"

    if not task_id:
        console.print("[red]Error: Task ID or filename required[/]")
        sys.exit(1)

    task = None
    if not task_id.isdigit():
        task_name = task_id[:-3] if task_id.endswith(".md") else task_id
        task_name = Path(task_name).name  # prevent path traversal via ../
        direct_path = tasks_dir / f"{task_name}.md"
        if direct_path.is_file():
            direct_tasks = load_tasks(tasks_dir, single_file=direct_path)
            if not direct_tasks:  # the loader has logged why
                detail = not_found_detail(task_id, tasks_dir)
                console.print(f"[red]Error: Task {_plain(task_id)} not found{_plain(detail)}[/]")
                sys.exit(1)
            task = direct_tasks[0]

    if task is None:
        # Fall back to full task load for numeric IDs or unknown names.
        tasks = load_tasks(tasks_dir)
        # A name can still match an archived task when no live task is left.
        if not tasks and task_id.isdigit():
            console.print("[red]No tasks found[/]")
            sys.exit(1)

        # Sort tasks by creation date for consistent ID mapping
        tasks.sort(key=lambda t: t.created)

        if task_id.isdigit():
            idx = int(task_id) - 1
            if 0 <= idx < len(tasks):
                task = tasks[idx]
        else:
            task_name = task_id[:-3] if task_id.endswith(".md") else task_id
            matching = [t for t in tasks if t.name == task_name]
            if matching:
                task = matching[0]

    if task is None and not task_id.isdigit():
        # Archived tasks (tasks/archive/**) are shown by name, after live ones.
        task_name = Path(task_id[:-3] if task_id.endswith(".md") else task_id).name
        task = build_dependency_universe({}, tasks_dir).get(task_name)
        if task is not None:
            task = (load_tasks(task.path.parent, single_file=task.path) or [task])[0]

    if not task:
        detail = not_found_detail(task_id, tasks_dir)
        console.print(f"[red]Error: Task {_plain(task_id)} not found{_plain(detail)}[/]")
        sys.exit(1)

    # Create rich table for metadata
    table = Table(show_header=False, box=None)
    table.add_column("Key", style="bold")
    table.add_column("Value")

    # Add metadata rows. A store outside the repo root (GPTODO_TASKS_PATH) has
    # no relative path, so show it in full rather than raising.
    file_display = (
        str(task.path.relative_to(repo_root))
        if task.path.is_relative_to(repo_root)
        else str(task.path)
    )
    table.add_row("File", file_display)
    table.add_row("State", _plain(task.state or "unknown"))
    table.add_row("Created", task.created_ago)
    table.add_row("Modified", task.modified_ago)
    if task.priority:
        table.add_row("Priority", STATE_EMOJIS.get(task.priority) or _plain(task.priority))
    if task.tags:
        table.add_row("Tags", markup_escape(", ".join(task.tags)))
    if task.requires:
        table.add_row("Requires", markup_escape(", ".join(task.requires)))
    if task.metadata.get("waiting_for"):
        table.add_row("Waiting for", _plain(task.metadata["waiting_for"]))
    if task.wait:
        table.add_row("Wait until", _plain(task.wait))
    if task.subtasks.total > 0:
        skipped_note = f", {task.subtasks.skipped} skipped" if task.subtasks.skipped else ""
        table.add_row(
            "Subtasks",
            f"{task.subtasks.completed}/{task.subtasks.total} completed{skipped_note}",
        )
    if task.issues:
        table.add_row("Issues", markup_escape(", ".join(task.issues)))
    if task.success_criterion:
        table.add_row("Success Criterion", _plain(task.success_criterion))
    _add_gate_rows(table, task)
    if task.state == "waiting":
        last_probe = last_probe_check(repo_root, task.name)
        if last_probe:
            table.add_row("Last probe", markup_escape(last_probe))

    # Print metadata table
    console.print("\n[bold]Task Metadata:[/]")
    console.print(table)

    # Print content
    console.print("\n[bold]Content:[/]")
    post = frontmatter.load(task.path)  # Reload to get content
    if render:
        from rich.markdown import Markdown

        console.print(Markdown(post.content))
    else:
        console.out(post.content, highlight=True)


@cli.command("effective")
@click.argument("task_id")
def effective_(task_id: str):
    """Show the effective state of a task including blocking reasons.

    The effective state considers both the task's actual state AND its
    dependencies. A task may be 'blocked' (virtual state) if its
    dependencies are not resolved.

    This is useful for debugging why a task shows as ready/blocked.
    """
    effective(task_id)


def effective(task_id: str):
    """Show effective state of a task."""
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Load all tasks
    tasks = load_tasks(tasks_dir, include_subtasks=False)
    if not tasks:
        console.print("[red]No tasks found[/]")
        sys.exit(1)

    # Build task dictionary
    all_tasks: Dict[str, TaskInfo] = {t.name: t for t in tasks}

    try:
        (task,) = resolve_tasks([task_id], tasks, tasks_dir)
    except ValueError as e:
        console.print(f"[red]{_plain(e)}[/]")
        sys.exit(1)

    # Load issue cache if available
    cache_path = get_cache_path(repo_root)
    issue_cache = load_cache(cache_path)

    # Compute effective state
    eff_state = compute_effective_state(task, all_tasks, issue_cache)
    blocking_reasons = get_blocking_reasons(task, all_tasks, issue_cache)

    # Display results
    console.print(f"\n[bold]Task:[/] {task.name}")
    console.print(f"[bold]File:[/] {_plain(task.path)}", soft_wrap=True)

    # Style the states - STATE_STYLES returns (style, emoji) tuples
    actual_style_tuple = STATE_STYLES.get(task.state or "unknown")
    eff_style_tuple = STATE_STYLES.get(eff_state or "unknown")
    actual_style = actual_style_tuple[0] if actual_style_tuple else "white"
    eff_style = eff_style_tuple[0] if eff_style_tuple else "white"
    actual_state = task.state or "unknown"

    console.print(f"\n[bold]Actual State:[/]  [{actual_style}]{_plain(actual_state)}[/]")
    console.print(f"[bold]Effective State:[/] [{eff_style}]{_plain(eff_state or 'unknown')}[/]")

    if blocking_reasons:
        console.print("\n[bold yellow]Blocking Reasons:[/]")
        for reason in blocking_reasons:
            console.print(f"  • {_plain(reason)}")
    else:
        if task.requires:
            console.print(f"\n[green]✓ All {len(task.requires)} dependencies resolved[/]")
        else:
            console.print("\n[dim]No dependencies defined[/]")

    # Show requirements summary
    if task.requires:
        console.print("\n[bold]Requirements:[/]")
        for req in task.requires:
            if isinstance(req, str) and req.startswith(("http://", "https://")):
                # URL requirement
                cached = issue_cache.get(req) if issue_cache else None
                if cached:
                    state = cached.get("state", "unknown")
                    style = "green" if state in ("CLOSED", "MERGED") else "yellow"
                    console.print(f"  • [{style}]{_plain(req)}[/] ({state})")
                else:
                    console.print(f"  • [dim]{_plain(req)}[/] (not cached)")
            else:
                # Task requirement
                dep_task = all_tasks.get(req)
                if dep_task:
                    dep_state = dep_task.state or "unknown"
                    dep_style_tuple = STATE_STYLES.get(dep_state)
                    dep_style = dep_style_tuple[0] if dep_style_tuple else "white"
                    console.print(f"  • [{dep_style}]{_plain(req)}[/] ({_plain(dep_state)})")
                else:
                    console.print(f"  • [red]{_plain(req)}[/] (missing)")


@cli.command("explain")
@click.argument("task_id")
def explain_(task_id: str):
    """Explain why a task is or is not ready to work on.

    Walks through each readiness filter in order and shows which ones pass
    or fail, so you can diagnose why 'gptodo ready' does not surface a task.

    Leases of other sessions (``ready --skip-claimed``) are not checked here.
    """
    explain_readiness(task_id)


def explain_readiness(task_id: str) -> None:
    """Walk through readiness filters for a task and print the verdict."""
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    tasks = load_tasks(tasks_dir, include_subtasks=False)
    if not tasks:
        console.print("[red]No tasks found[/]")
        sys.exit(1)

    all_tasks: Dict[str, TaskInfo] = {t.name: t for t in tasks}

    # Exact name match first; fall back to stem-only match when the caller
    # passes a bare .md filename ("my-task.md" → "my-task").  Restrict to:
    #   • .md extension only (not arbitrary suffixes like .txt)
    #   • no path separators (a path like "dir/my-task.md" might refer to a
    #     different task than the local "my-task", so don't strip dir components)
    _is_bare_md = task_id.endswith(".md") and "/" not in task_id and "\\" not in task_id
    stem = Path(task_id).stem if _is_bare_md else None
    task = all_tasks.get(task_id) or (all_tasks.get(stem) if stem else None)

    if not task:
        console.print(f"[red]Task not found: {task_id}[/]")
        sys.exit(1)

    cache_path = get_cache_path(repo_root)
    issue_cache = load_cache(cache_path)

    console.print(f"\n[bold]Task:[/] {task.name}")
    console.print(f"[bold]File:[/] {task.path.relative_to(repo_root)}")
    console.print(f"[bold]State:[/] {_plain(task.state or 'unknown')}")
    _receipt_line = _gate_receipt_line(task)
    if _receipt_line:
        console.print(f"[bold]Gate check:[/] {markup_escape(_receipt_line)}")
    console.print()
    console.print("[bold]Readiness filters:[/]")

    WORKABLE = {"backlog", "todo", "active", "ready_for_review"}
    all_pass = True

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal all_pass
        icon = "[green]✓[/]" if passed else "[red]✗[/]"
        suffix = f" — {markup_escape(detail)}" if detail else ""
        console.print(f"  {icon} {label}{suffix}")
        if not passed:
            all_pass = False

    # 1. State filter
    state = normalize_state(task.state or "", warn=False) if task.state else ""
    if state in ("done", "cancelled"):
        check("state", False, f"terminal state ({state}) — work is complete or cancelled")
    elif state == "expired":
        check("state", False, "expired — went stale without being finished; revive it first")
    elif state == "someday":
        check("state", False, "someday — explicitly deferred, not in ready pool")
    elif state == "draft":
        check("state", False, "draft — in-progress plan, not released to the ready pool")
    elif state == "waiting" and is_selectable(task):
        check("state", True, "waiting, but its wait date has passed")
    elif state == "waiting":
        waiting_for = str(task.metadata.get("waiting_for") or "").strip()
        detail = f"waiting_for={waiting_for!r}" if waiting_for else "state=waiting"
        check("state / waiting_for", False, detail)
    elif state in WORKABLE:
        check("state", True, state)
    else:
        check("state", False, f"unrecognised state ({state!r})")

    if not all_pass:
        # State already failed; remaining checks irrelevant
        console.print()
        console.print("[red]VERDICT: NOT READY[/]")
        return

    # 2. waiting_for prose on a non-waiting task
    if task.metadata.get("waiting_for"):
        waiting_for = str(task.metadata["waiting_for"]).strip()
        check(
            "waiting_for", False, f"{waiting_for!r} (set on non-waiting task → treated as blocker)"
        )
    else:
        check("waiting_for", True, "not set")

    # 3. Pool filter — applies to ALL states including ready_for_review.
    # gptodo ready applies pool filtering before the readiness check, even for
    # ready_for_review tasks (see ready() lines 2729-2733): a frontier-pool task
    # in ready_for_review is excluded by the default general-pool filter just like
    # any other pool. Mirror that here so explain doesn't contradict ready.
    pool = task_pool(task)
    if pool == "frontier":
        check(
            "pool",
            False,
            "pool=frontier — requires a frontier-tier session (e.g. gptodo ready --pool frontier)",
        )
    else:
        check("pool", True, f"pool={pool!r}")

    # ready_for_review bypass: gptodo ready skips wait-date and dependency checks
    # for this state (work is done; only waiting_for and pool matter). Mirror that
    # here so explain doesn't contradict the command it is diagnosing.
    if state == "ready_for_review":
        check(
            "wait date / dependencies",
            True,
            "skipped — ready_for_review work is done; pool and waiting_for are the only gates",
        )
        console.print()
        if all_pass:
            console.print("[green]VERDICT: READY[/] (gptodo-level filters pass)")
        else:
            console.print("[red]VERDICT: NOT READY[/]")
        return

    # 4. wait: date gate
    if task_is_waiting_for_date(task):
        wait_val = task.wait
        detail = f"wait gate not yet open (wait={wait_val.isoformat() if wait_val else '?'})"
        check("wait date", False, detail)
    else:
        if task.wait is not None:
            check("wait date", True, f"gate open (wait={task.wait})")
        else:
            check("wait date", True, "not set")

    # 4 & 5. Dependencies (task-based and URL-based)

    requires = task.requires or []
    # Same lookup as ready/next: archived prerequisites still resolve.
    dep_universe = build_dependency_universe(all_tasks, tasks_dir)
    if not requires:
        check("dependencies", True, "none")
    else:
        blocked: list[str] = []
        missing: list[str] = []
        open_urls: list[str] = []
        resolved: list[str] = []
        uncached_urls: list[str] = []

        for req in requires:
            if isinstance(req, str) and req.startswith(("http://", "https://")):
                cached = issue_cache.get(req) if issue_cache else None
                if cached:
                    url_state = cached.get("state", "unknown")
                    if url_state == "OPEN":
                        open_urls.append(f"{req} ({url_state})")
                    else:
                        resolved.append(f"{req} ({url_state})")
                else:
                    uncached_urls.append(req)
            else:
                dep_task = dep_universe.get(req)
                if dep_task is None:
                    missing.append(req)
                elif dep_task.state not in ("done", "cancelled"):
                    blocked.append(f"{req} ({dep_task.state})")
                elif not _terminal_at_head(Path(dep_task.path)):
                    blocked.append(f"{req} ({dep_task.state}, but not committed to git yet)")
                else:
                    resolved.append(f"{req} ({dep_task.state})")

        if blocked or missing or open_urls:
            parts = []
            if blocked:
                parts.append("blocked_by=" + ", ".join(blocked))
            if missing:
                parts.append("missing=" + ", ".join(missing))
            if open_urls:
                parts.append("open_url=" + ", ".join(open_urls))
            check("dependencies", False, "; ".join(parts))
        else:
            summary_parts = []
            if resolved:
                summary_parts.append(f"{len(resolved)} resolved")
            if uncached_urls:
                summary_parts.append(f"{len(uncached_urls)} URL(s) not cached (assumed unblocked)")
            check(
                "dependencies",
                True,
                ", ".join(summary_parts) if summary_parts else f"{len(requires)} resolved",
            )

    console.print()
    if all_pass:
        console.print("[green]VERDICT: READY[/] (gptodo-level filters pass)")
    else:
        console.print("[red]VERDICT: NOT READY[/]")


@cli.command("list")
@click.option(
    "--sort",
    type=click.Choice(["state", "date", "name", "completion"]),
    default="date",
    help="Sort by state, creation date, name, or completion percentage",
)
@click.option(
    "--active-only",
    is_flag=True,
    help="Only show new and active tasks",
)
@click.option(
    "--context",
    type=str,
    default=None,
    help="Filter by context tag (e.g., @coding, @research)",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.option(
    "--jsonl",
    "output_jsonl",
    is_flag=True,
    help="Output as JSONL (one task per line) - compact for LLM consumption",
)
@click.option(
    "--pool",
    "pool_filter",
    default="general",
    help="Only show tasks in this pool. Use 'all' to see every pool, 'frontier' for frontier only. Default: 'general' (non-default pools hidden).",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
@click.option(
    "--limit",
    type=click.IntRange(min=0),
    default=None,
    help=(
        "Show at most N tasks (0 = unlimited): the newest N for --sort date, "
        "the first N otherwise. Default: 50 for the table, unlimited for --json/--jsonl."
    ),
)
def list_(sort, active_only, context, output_json, output_jsonl, pool_filter, exclude_pool, limit):
    """List tasks in a table (at most 50 by default; --json/--jsonl are unbounded)."""
    console = Console()
    try:
        stores = get_task_stores()
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    if stores:
        # GPTODO_TASKS_PATH: read every named store as one overlay
        all_tasks = load_store_tasks(stores)
    else:
        repo_root = find_repo_root(Path.cwd())
        all_tasks = load_tasks(repo_root / "tasks")
    if not all_tasks:
        if output_json:
            print("No tasks found", file=sys.stderr)
            print(json.dumps({"tasks": [], "count": 0}, indent=2))
            return
        if output_jsonl:
            print("No tasks found", file=sys.stderr)
            return  # Empty output for JSONL
        console.print("[red]No tasks found[/]")
        return

    # Create stable enumerated ID mapping based on creation date for ALL tasks
    tasks_by_date = sorted(all_tasks, key=lambda t: t.created)
    # Key by store:id so equal ids in different stores do not collide; in the
    # single-store case the key is the plain id.
    name_to_enum_id = {task_store_key(task): i for i, task in enumerate(tasks_by_date, 1)}
    # Keep a mapping of all task names for dependency resolution
    all_tasks_dict = {task_store_key(task): task for task in all_tasks}

    def resolve_dep(task, dep: str) -> str:
        """Plain ids resolve within the task's own store first."""
        if task.store and f"{task.store}:{dep}" in all_tasks_dict:
            return f"{task.store}:{dep}"
        return dep

    # Filter tasks if active-only flag is set
    tasks = all_tasks
    if active_only:
        tasks = [task for task in all_tasks if task.state in ["backlog", "todo", "active"]]
        if not tasks:
            if output_json:
                print("No new or active tasks found", file=sys.stderr)
                print(json.dumps({"tasks": [], "count": 0}, indent=2))
                return
            if output_jsonl:
                print("No new or active tasks found", file=sys.stderr)
                return
            console.print("[yellow]No new or active tasks found[/]")
            return
        if not output_json and not output_jsonl:
            console.print("[blue]Showing only new and active tasks[/]\n")

    # Filter by context if specified
    if context:
        # Normalize context tag (add @ if missing)
        context_tag = context if context.startswith("@") else f"@{context}"
        tasks = [task for task in tasks if context_tag in (task.tags or [])]
        if not tasks:
            if output_json:
                print(f"No tasks found with context tag '{context_tag}'", file=sys.stderr)
                print(json.dumps({"tasks": [], "count": 0}, indent=2))
                return
            if output_jsonl:
                print(f"No tasks found with context tag '{context_tag}'", file=sys.stderr)
                return
            console.print(f"[yellow]No tasks found with context tag '{context_tag}'[/]")
            return
        if not output_json and not output_jsonl:
            console.print(f"[blue]Showing tasks with context tag '{context_tag}'[/]\n")

    # Apply pool filter (default: general only; --pool all to see every pool)
    tasks = [
        task
        for task in tasks
        if task_matches_pool_filter(task, pool=pool_filter, exclude_pool=exclude_pool)
    ]
    if not tasks:
        if output_json:
            print("No tasks found matching pool filter", file=sys.stderr)
            print(json.dumps({"tasks": [], "count": 0}, indent=2))
            return
        if output_jsonl:
            print("No tasks found matching pool filter", file=sys.stderr)
            return
        console.print("[yellow]No tasks found matching pool filter[/]")
        return

    # Sort tasks for display based on option
    if sort == "state":
        tasks.sort(key=lambda t: (t.state or "", t.created))
    elif sort == "name":
        tasks.sort(key=lambda t: t.name)
    elif sort == "completion":
        # Calculate completion percentage, grouping tasks with no subtasks at the bottom
        def completion_key(t):
            if t.subtasks.total == 0:
                return (0, t.created)  # Group at bottom, sort by date within group
            completion_pct = t.subtasks.completed / t.subtasks.total
            return (
                1,
                completion_pct,
                t.created,
            )  # Sort by completion %, newest first within same %

        # Sort in reverse order to get:
        # 1. Tasks with subtasks first (1 > 0)
        # 2. Higher completion percentages first
        # 3. Newer tasks first within same percentage
        tasks.sort(key=completion_key, reverse=True)
    else:  # default: date
        tasks.sort(key=lambda t: t.created)

    # Bound the output. Machine formats stay complete unless --limit is explicit.
    filtered_tasks = tasks
    if limit is None:
        limit = 0 if (output_json or output_jsonl) else DEFAULT_LIST_LIMIT
    omitted = 0
    if limit and len(tasks) > limit:
        omitted = len(tasks) - limit
        tasks = tasks[-limit:] if sort == "date" else tasks[:limit]

    # JSONL output - one task per line (compact for LLM consumption)
    if output_jsonl:
        for task in tasks:
            print(json.dumps(task_to_dict(task)))
        if omitted:
            print(f"{omitted} more task(s) omitted (--limit {limit})", file=sys.stderr)
        return

    # JSON output for machine consumption
    if output_json:
        result = {
            "tasks": [task_to_dict(t) for t in tasks],
            "count": len(tasks),
        }
        if omitted:
            result["omitted"] = omitted
        print(json.dumps(result, indent=2))
        return

    # Create display rows
    display_rows = []
    for task in tasks:
        # Get stable enumerated ID for task
        enum_id = name_to_enum_id[task_store_key(task)]
        display_name = task_store_key(task)

        # Calculate completion info
        if task.subtasks.total > 0:
            completion_pct = (task.subtasks.completed / task.subtasks.total) * 100
            completion_str = f"{completion_pct:>3.0f}%"
            name_with_count = f"{display_name} {task.subtasks}"
        else:
            completion_str = "  -"
            name_with_count = display_name

        # Format dependencies with enumerated IDs or task info
        if task.requires:
            dep_ids = []
            for dep in task.requires:
                dep = resolve_dep(task, dep)
                if dep in all_tasks_dict:
                    dep_task = all_tasks_dict[dep]
                    # If dependency is in filtered list, show its ID
                    if not active_only or dep_task.state in ["backlog", "todo", "active"]:
                        dep_ids.append(str(name_to_enum_id[dep]))
                    else:
                        # Show task name and state for filtered out dependencies
                        state_emoji = STATE_EMOJIS.get(dep_task.state or "untracked", "•")
                        dep_ids.append(f"{dep} ({state_emoji})")
                else:
                    dep_ids.append(f"{dep} (missing)")
            deps_str = ", ".join(dep_ids)
        else:
            deps_str = ""

        # Add row with state emoji
        state_emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
        display_rows.append(
            [
                state_emoji,
                f"{enum_id}. {name_with_count}",
                task.created_ago,
                STATE_EMOJIS.get(task.priority or "") or task.priority or "",
                completion_str,
                deps_str,
            ]
        )

    # Print table
    headers = ["", "Task", "Created", "Priority", "Complete", "Deps"]
    # Only show dependencies column if any task has dependencies
    has_deps = any(task.requires for task in tasks)
    if not has_deps:
        display_rows = [row[:-1] for row in display_rows]
        headers = headers[:-1]

    # Set column alignments and widths
    colaligns = ["left", "left", "left", "center"]
    colwidths = [2, None, None, None]
    if has_deps:
        colaligns.append("left")
        colwidths.append(20)

    console.print(
        "\n"
        + markup_escape(
            tabulate(
                display_rows,
                headers=headers,
                tablefmt="simple",
                maxcolwidths=colwidths,
                colalign=colaligns,
            )
        )
    )

    # Print legend for tasks with dependencies
    if has_deps:
        tasks_with_deps = [
            (task, name_to_enum_id[task_store_key(task)]) for task in tasks if task.requires
        ]
        if tasks_with_deps:
            console.print("\nDependencies:")
            for task, enum_id in tasks_with_deps:
                dep_strs = []
                for dep in task.requires:
                    dep = resolve_dep(task, dep)
                    if dep in all_tasks_dict:
                        dep_task = all_tasks_dict[dep]
                        # If dependency is in filtered list, show its ID
                        if not active_only or dep_task.state in ["backlog", "todo", "active"]:
                            dep_strs.append(f"{dep} ({name_to_enum_id[dep]})")
                        else:
                            # Show task name and state for filtered out dependencies
                            state_emoji = STATE_EMOJIS.get(dep_task.state or "untracked", "•")
                            dep_strs.append(f"{dep} ({state_emoji})")
                    else:
                        dep_strs.append(f"{dep} (missing)")
                dep_str = ", ".join(dep_strs)
                console.print(f"  {task_store_key(task)} ({enum_id}) -> {markup_escape(dep_str)}")

    # Print summary over the whole filtered set, not just the displayed page.
    state_counts: Dict[str, int] = {}
    for task in filtered_tasks:
        emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
        state_counts[emoji] = state_counts.get(emoji, 0) + 1

    summary = [f"{count} {state}" for state, count in state_counts.items()]
    console.print(f"\nTotal: {len(filtered_tasks)} tasks ({', '.join(summary)})")
    if omitted:
        console.print(f"{omitted} more task(s) omitted; --limit 0 shows all.")


@cli.command("browse-list", hidden=True)
@click.option(
    "--sort",
    "sort_key",
    type=click.Choice(["date", "priority", "modified", "name"]),
    default="date",
    help="Sort order for tasks",
)
@click.option("--state", "filter_state", type=str, default=None, help="Filter by state")
@click.option("--project", type=str, default=None, help="Filter by project")
@click.option("--all", "show_all", is_flag=True, help="Include done/cancelled tasks")
def browse_list_cmd(sort_key, filter_state, project, show_all):
    """Output formatted task lines for fzf consumption (internal use)."""
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"
    lines = get_browse_lines(
        tasks_dir,
        sort_key,
        normalize_browse_state(filter_state),
        project,
        show_all,
    )
    for line in lines:
        click.echo(line)


@cli.command("browse")
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    help="Include all task states (default: open tasks only)",
)
@click.option(
    "--project",
    type=str,
    default=None,
    help="Filter by project name",
)
@click.option(
    "--state",
    "filter_state",
    type=str,
    default=None,
    help="Filter by specific task state",
)
@click.option(
    "--no-fzf",
    "no_fzf",
    is_flag=True,
    help="Force pager output (skip fzf even if available)",
)
def browse(show_all, project, filter_state, no_fzf):
    """Interactively browse task contents.

    Uses fzf for interactive selection with a live preview pane.
    Falls back to a paged view if fzf is not installed or --no-fzf is used.

    By default, shows open tasks: backlog, todo, active, waiting, and
    ready_for_review. Use --all to include every task state.

    In fzf mode, press ? to open the command palette with all available actions.

    Requires fzf 0.37.0 or newer (border/preview labels and the
    change-preview-label action are used unconditionally). Live preview
    refresh on terminal resize needs fzf 0.46.0+ and is enabled
    automatically when available.
    """
    import shutil

    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Decide mode: fzf or pager
    use_fzf = not no_fzf and shutil.which("fzf")
    normalized_state = normalize_browse_state(filter_state)

    if use_fzf:
        browse_fzf(
            repo_root,
            show_all=show_all,
            project=project,
            filter_state=normalized_state,
        )
    else:
        all_tasks = load_tasks(tasks_dir)
        if not all_tasks:
            console.print("[yellow]No tasks found[/]")
            return
        # Filter for pager mode
        tasks = filter_browse_tasks(all_tasks, normalized_state, project, show_all)
        if not tasks:
            console.print("[yellow]No tasks found matching filters[/]")
            return
        tasks.sort(key=lambda t: t.created)
        browse_pager(tasks, repo_root)


def print_status_section(
    console: Console,
    title: str,
    items: List[TaskInfo],
    show_state: bool = False,
    count_subtasks: bool = False,
):
    """Print a section of the status output.

    ``count_subtasks`` counts the checkboxes of the listed tasks first, for tasks
    loaded without counts.
    """
    if not items:
        return

    # Sort items by creation date (newest first)
    items = sorted(items, key=lambda x: x.created, reverse=True)

    # Get style for this section
    state_name = title.split()[-1].lower()
    style, emoji = STATE_STYLES.get(state_name, ("white", "•"))

    # Limit backlog tasks to 5, show count of remaining
    if state_name == "backlog":
        if len(items) > 5:
            display_items = items[:5]
            remaining = len(items) - 5
        else:
            display_items = items
            remaining = 0
    else:
        display_items = items
        remaining = 0

    # Print header with count and emoji
    emoji = STATE_EMOJIS.get(state_name, "•")
    console.print(f"\n{emoji} {title.upper()} ({len(items)}):")

    if count_subtasks:
        fill_subtask_counts(display_items)

    # Print items
    for task in display_items:
        # Format display string
        subtask_str = f" {task.subtasks}" if task.subtasks.total > 0 else ""
        priority_str = markup_escape(f" [{task.priority}]") if task.priority else ""

        # Get state info if needed
        state_info = ""
        if show_state:
            # Use "untracked" for None state, with fallback to default style
            state = task.state or "untracked"
            _, state_text = STATE_STYLES.get(state, ("white", "•"))
            state_info = f", {state_text}"

        # Print task info
        console.print(
            f"  {task_store_key(task)}{subtask_str}{priority_str} ({task.created_ago}{state_info})"
        )

        # Show issues inline
        if task.issues:
            console.print(f"    ! {markup_escape(', '.join(task.issues))}")

    # Show remaining count for new tasks
    if remaining > 0:
        console.print(f"  ... and {remaining} more")


def print_summary(console: Console, results: Dict[str, List[TaskInfo]], config: DirectoryConfig):
    """Print summary statistics."""
    total = 0
    state_counts: Dict[str, int] = {}

    # Count tasks by state
    for state, items in results.items():
        count = len(items)
        if count > 0:
            total += count
            state_counts[state] = count

    # Build summary strings
    summary_parts = []

    # Add regular states first
    for state in config.states:
        if count := state_counts.get(state, 0):
            style, state_text = STATE_STYLES.get(state, ("white", "•"))
            emoji = STATE_EMOJIS.get(state, "•")
            summary_parts.append(f"{count} {emoji}")

    # Add special categories
    if count := state_counts.get("untracked", 0):
        summary_parts.append(f"{count} ❓")
    if count := state_counts.get("issues", 0):
        summary_parts.append(f"{count} ⚠️")

    # Print compact summary
    if summary_parts:
        console.print(f"\n{config.emoji} Summary: {total} total ({', '.join(summary_parts)})")


def _build_status_json(dir_type: str, results: Dict[str, List[TaskInfo]]) -> Dict[str, Any]:
    """Build a JSON-serializable status payload for one directory type.

    Shape:
        {
          "type": "tasks",
          "tasks": [<task_to_dict>, ...],   # every task, all states
          "summary": {
            "total": int,
            "by_state": {"active": int, "backlog": int, ...},
            "issues": int,      # tasks with validation problems
            "untracked": int,   # files with no state
          }
        }

    Each task in check_all() lands in exactly one bucket, so the flattened
    "tasks" list has no duplicates and `total` equals its length.
    """
    config = CONFIGS[dir_type]
    by_state: Dict[str, int] = {}
    tasks: List[Dict[str, Any]] = []

    for state in config.states:
        items = results.get(state, [])
        if items:
            by_state[state] = len(items)
            tasks.extend(task_to_dict(t) for t in items)

    issues = results.get("issues", [])
    untracked = results.get("untracked", [])
    tasks.extend(task_to_dict(t) for t in issues)
    tasks.extend(task_to_dict(t) for t in untracked)

    # Tasks with validation issues are bucketed separately in check_all() and
    # excluded from state buckets, so we count them into by_state here to keep
    # by_state consistent with tasks[] (both should reflect actual task state).
    for task in issues:
        if task.state:
            by_state[task.state] = by_state.get(task.state, 0) + 1

    return {
        "type": dir_type,
        "tasks": tasks,
        "summary": {
            "total": len(tasks),
            "by_state": by_state,
            "issues": len(issues),
            "untracked": len(untracked),
        },
    }


def _build_status_summary_from_task_dicts(tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build the status JSON summary from a serialized task list."""
    by_state: Dict[str, int] = {}
    issues = 0
    untracked = 0

    for task in tasks:
        state = task.get("state")
        has_issues = bool(task.get("has_issues"))
        if state:
            by_state[state] = by_state.get(state, 0) + 1
        elif not has_issues:
            untracked += 1
        if has_issues:
            issues += 1

    return {
        "total": len(tasks),
        "by_state": by_state,
        "issues": issues,
        "untracked": untracked,
    }


def _filter_status_results_by_pool(
    results: Dict[str, List[TaskInfo]],
    *,
    pool_filter: str | None,
    exclude_pool: str | None,
) -> Dict[str, List[TaskInfo]]:
    """Filter a status result-set by task pool without changing bucket shape."""
    if pool_filter is None and exclude_pool is None:
        return results

    filtered: Dict[str, List[TaskInfo]] = {}
    for bucket, items in results.items():
        filtered[bucket] = [
            task
            for task in items
            if task_matches_pool_filter(
                task,
                pool=pool_filter,
                exclude_pool=exclude_pool,
            )
        ]
    return filtered


COMPACT_STATES = ("backlog", "todo", "active", "ready_for_review")


def _is_compact(compact: bool | None, dir_type: str) -> bool:
    """Resolve ``--compact/--full``; without either, only tasks are compact.

    The compact states are task states, so other types would list nothing.
    """
    return dir_type == "tasks" if compact is None else compact


def _note_compact_default(results: Dict[str, List[TaskInfo]]) -> None:
    """Say on stderr that the default view left tasks out, and how to see them."""
    hidden = sum(
        len(results.get(state, []))
        for state in CONFIGS["tasks"].states
        if state not in COMPACT_STATES
    )
    if hidden:
        click.echo(f"{hidden} more task(s) not listed; use --full for all task states.", err=True)


def check_directory(
    console: Console,
    dir_type: str,
    repo_root: Path,
    compact: bool = False,
    summary_only: bool = False,
    pool_filter: str | None = None,
    exclude_pool: str | None = None,
) -> Dict[str, List[TaskInfo]]:
    """Check and display status for a single directory type.

    ``summary_only`` prints just the header and the summary line, skipping the
    per-state task listing (used by ``--summary``, whose contract is "only show
    summary"). The summary itself always prints, so callers must not print it a
    second time.
    """
    config = CONFIGS[dir_type]
    # The short views list few of the tasks: count checkboxes only for those.
    count_all = not (compact or summary_only)
    results = check_all_stores(repo_root, config, include_subtasks=count_all)
    results = _filter_status_results_by_pool(
        results,
        pool_filter=pool_filter,
        exclude_pool=exclude_pool,
    )

    # Print header with type-specific color. No trailing newline: the first
    # section (and the summary) already lead with a blank line, so a trailing
    # one here would double the gap under the header.
    style, _ = STATE_STYLES.get(config.states[0], ("white", "•"))
    console.print(f"\n[bold {style}]{config.emoji} {config.type_name.title()} Status[/]")

    if not summary_only:
        # Check if filtering resulted in no matching tasks
        all_tasks_flat = [t for lst in results.values() for t in lst]
        if (pool_filter is not None or exclude_pool is not None) and not all_tasks_flat:
            console.print("  [dim]No tasks match the pool filter.[/]")
        else:
            # Print sections in order
            if results["issues"]:
                print_status_section(
                    console,
                    "Issues Found",
                    results["issues"],
                    show_state=True,
                    count_subtasks=compact,
                )

            if results["untracked"]:
                print_status_section(
                    console,
                    "Untracked Files",
                    results["untracked"],
                    count_subtasks=compact,
                )

            # Determine which states to show based on compact mode.
            # Compact = the active work funnel: untriaged, triaged, in-flight,
            # and awaiting verification. Exclude blocked, deferred, and terminal
            # states so the short view stays focused on real work.
            states_to_show = (
                [s for s in COMPACT_STATES if s in config.states] if compact else config.states
            )

            # Print active states in order
            for state in states_to_show:
                if state in config.states and results.get(state):
                    print_status_section(
                        console,
                        state,
                        results[state],
                        count_subtasks=compact,
                    )

    # Print summary; if filtering resulted in all empty buckets, show explicit message
    all_tasks_flat = [t for lst in results.values() for t in lst]
    if (pool_filter is not None or exclude_pool is not None) and not all_tasks_flat:
        if summary_only:
            console.print("  [dim]No tasks match the pool filter.[/]")
    else:
        print_summary(console, results, config)

    # Discoverability: show hidden non-default pool counts so they are never silently orphaned.
    if pool_filter is None and exclude_pool is None:
        all_tasks_flat = [t for lst in results.values() for t in lst]
        non_default = [t for t in all_tasks_flat if task_pool(t) != "general"]
        if non_default:
            pool_totals: Dict[str, list] = {}
            for t in non_default:
                p = task_pool(t)
                if p not in pool_totals:
                    pool_totals[p] = [0, 0]  # [total, actionable]
                pool_totals[p][0] += 1
                if t.state in ("backlog", "todo", "active"):
                    pool_totals[p][1] += 1
            parts = ", ".join(
                f"{p}: {counts[0]} ({counts[1]} actionable)"
                for p, counts in sorted(pool_totals.items())
            )
            console.print(
                f"  [dim]Other pools: {parts} (use --pool {next(iter(pool_totals))} to view)[/]"
            )

    return results


def print_total_summary(console: Console, all_results: Dict[str, Dict[str, List[TaskInfo]]]):
    """Print summary of all directory types."""
    table = Table(title="\n📊 Total Summary", show_header=False, title_style="bold")
    table.add_column("Category", style="bold")
    table.add_column("Count", justify="right")
    table.add_column("Details", justify="left")

    total_items = 0
    total_issues = 0

    # Process each directory type
    for dir_type, results in all_results.items():
        config = CONFIGS[dir_type]

        # Calculate totals
        type_total = sum(len(items) for items in results.values())
        type_issues = len(results.get("issues", []))
        total_items += type_total
        total_issues += type_issues

        if type_total == 0:
            continue

        # Build state summary
        state_summary = []
        for state in config.states:
            if count := len(results.get(state, [])):
                emoji = STATE_EMOJIS.get(state, "•")
                state_summary.append(f"{count} {emoji}")

        # Add special categories
        if count := len(results.get("untracked", [])):
            state_summary.append(f"{count} ❓")
        if type_issues:
            state_summary.append(f"{type_issues} ⚠️")

        # Add row to table
        table.add_row(
            config.emoji + " " + config.type_name,
            str(type_total),
            " ".join(state_summary),
        )

    # Add separator and total row
    if total_items > 0:
        table.add_row("", "", "")  # Empty row as separator
        table.add_row(
            "[bold]Total[/]",
            str(total_items),
            f"[yellow]{total_issues} issues[/]" if total_issues else "",
        )

        console.print(table)


def _detect_github_repo() -> str | None:
    """Auto-detect GitHub repo from current git remote via gh CLI."""
    import subprocess

    try:
        result = subprocess.run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return None


def _show_github_issues(
    console: Console,
    repo_root: Path,
    github_repo: str | None,
    compact: bool,
) -> None:
    """Show open GitHub issues that don't have matching task files.

    Fetches open issues from the GitHub repo, filters out any that are
    already tracked via the `tracking` field in existing task files,
    and displays the remainder as untracked GitHub issues.
    """
    # Detect repo if not provided
    if not github_repo:
        github_repo = _detect_github_repo()
        if not github_repo:
            console.print(
                "[yellow]Could not detect GitHub repo. Use --repo owner/name to specify.[/]"
            )
            return

    # Load existing tasks to find already-tracked issue URLs. With
    # GPTODO_TASKS_PATH, an issue tracked in any store counts (#3075).
    stores = get_task_stores_or_usage_error()
    # Only `tracking` owns an issue; a related/blocks reference does not, so
    # status and import agree on what is untracked (gptme-contrib#3155).
    tracked = tracked_issue_keys(
        [directory for _, directory in stores] if stores else [repo_root / "tasks"]
    )

    # Fetch open issues from GitHub
    gh_issues = fetch_github_issues(
        repo=github_repo, state="open", labels=[], assignee=None, limit=500
    )
    if not gh_issues:
        console.print(f"\n🐙 No open GitHub issues in {github_repo}")
        return

    # Filter out already-tracked issues
    untracked = [issue for issue in gh_issues if tracking_key(issue["tracking_ref"]) not in tracked]

    # Display
    tracked_count = len(gh_issues) - len(untracked)
    if untracked:
        console.print(
            f"\n🐙 GitHub Issues — {github_repo} "
            f"({len(untracked)} untracked, {tracked_count} already in tasks):"
        )
        for issue in untracked:
            labels_str = ""
            if issue.get("labels"):
                labels_str = markup_escape(" [" + ", ".join(issue["labels"]) + "]")
            console.print(f"  #{issue['number']}  {markup_escape(issue['title'])}{labels_str}")

        if not compact:
            console.print(
                f"\n  [dim]Import with: gptodo import --source github --repo {github_repo}[/]"
            )
    else:
        console.print(
            f"\n🐙 GitHub Issues — {github_repo}: "
            f"all {len(gh_issues)} open issues tracked in tasks ✓"
        )


def _display_task_path(path: Path, repo_root: Path) -> Path:
    """Return a repo-relative path when possible, preserving external paths."""
    try:
        return path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return path


def _last_committed_author(path: Path, repo_root: Path) -> str:
    """Return the file's last committed author, or an honest fallback."""
    display_path = _display_task_path(path, repo_root)
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%an", "--", str(display_path)],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return "unknown/uncommitted"
    author = result.stdout.strip() if result.returncode == 0 else ""
    return author or "unknown/uncommitted"


@cli.command()
@click.option("--type", type=click.Choice(list(CONFIGS.keys())), default="tasks")
@click.option("--all", is_flag=True, help="Check all directory types")
@click.option(
    "--compact/--full",
    "compact",
    default=None,
    help="List only open work (backlog, todo, active, ready_for_review), or all states. "
    "Default: --compact for tasks, --full for other types. "
    "Backlog retains its five-item preview; use list --limit 0 to enumerate every task.",
)
@click.option("--summary", is_flag=True, help="Only show summary")
@click.option("--issues", is_flag=True, help="Only show items with issues")
@click.option(
    "--github",
    is_flag=True,
    help="Include open GitHub issues not yet tracked as task files",
)
@click.option(
    "--repo",
    "github_repo",
    default=None,
    help="GitHub repo for --github (default: auto-detect via gh CLI)",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Emit machine-readable JSON instead of rendered output (stable contract for scripts)",
)
@click.option(
    "--pool",
    "pool_filter",
    default=None,
    help="Only show tasks in this pool (e.g. 'frontier', 'general')",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
def status(
    type, all, compact, summary, issues, github, github_repo, output_json, pool_filter, exclude_pool
):
    """Show status of tasks and other tracked items."""
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    # Machine-readable output: stable contract for scripts (avoids grepping
    # rich-rendered human output, which depends on emoji/formatting). The
    # display-only flags (--compact/--full/--summary/--issues/--github) are ignored;
    # consumers filter the full task list themselves.
    if output_json:
        if all:
            payload: Dict[str, Any] = {"all": True, "types": {}}
            for type_name in CONFIGS.keys():
                results = check_all_stores(repo_root, CONFIGS[type_name])
                payload["types"][type_name] = _build_status_json(type_name, results)
        else:
            results = check_all_stores(repo_root, CONFIGS[type])
            payload = _build_status_json(type, results)
        # Apply pool filter to JSON task list (post-processing; avoids touching check_all())
        if pool_filter is not None or exclude_pool is not None:

            def _pool_of_task_dict(t: Dict[str, Any]) -> str:
                return str(t.get("pool", "general"))

            def _passes(t: Dict[str, Any]) -> bool:
                p = _pool_of_task_dict(t)
                if pool_filter is not None and p != pool_filter:
                    return False
                if exclude_pool is not None and p == exclude_pool:
                    return False
                return True

            if "types" in payload:
                for v in payload["types"].values():
                    v["tasks"] = [t for t in v["tasks"] if _passes(t)]
                    v["summary"] = _build_status_summary_from_task_dicts(v["tasks"])
            else:
                payload["tasks"] = [t for t in payload["tasks"] if _passes(t)]
                payload["summary"] = _build_status_summary_from_task_dicts(payload["tasks"])
        print(json.dumps(payload, indent=2))
        return

    # Collect results from all directories
    all_results = {}

    if all:
        # Check all directory types
        for type_name in CONFIGS.keys():
            results = check_directory(
                console,
                type_name,
                repo_root,
                _is_compact(compact, type_name),
                summary_only=summary,
                pool_filter=pool_filter,
                exclude_pool=exclude_pool,
            )
            if results:  # Only include directories with items
                all_results[type_name] = results

            # Add separator between types if not last
            if type_name != list(CONFIGS.keys())[-1]:
                console.print("\n" + "─" * 50)

        # Print total summary at the end
        if len(all_results) > 1:
            console.print("\n" + "─" * 50)
            print_total_summary(console, all_results)

    else:
        # Check single directory type
        results = check_directory(
            console,
            type,
            repo_root,
            _is_compact(compact, type),
            summary_only=summary,
            pool_filter=pool_filter,
            exclude_pool=exclude_pool,
        )
        if results:
            all_results[type] = results
        if type == "tasks" and not get_task_stores_or_usage_error():
            if not has_task_files(repo_root / "tasks"):
                print_no_tasks(console, repo_root / "tasks")

    if compact is None and not summary and "tasks" in all_results:
        _note_compact_default(all_results["tasks"])

    # Additional filtering based on options
    if issues:
        # Show only items with issues across all types
        has_issues = False
        for dir_type, results in all_results.items():
            if issue_items := results.get("issues", []):
                has_issues = True
                config = CONFIGS[dir_type]
                console.print(f"\n{config.emoji} {dir_type.title()} Issues:")
                for item in issue_items:
                    issue_text = markup_escape(", ".join(item.issues))
                    console.print(f"  • {task_store_key(item)}: {issue_text}")

        if not has_issues:
            console.print("\n[green]No issues found![/]")

    # Note: --summary is handled inside check_directory (summary_only), which
    # prints the summary once. Re-printing it here would duplicate it.

    # Show GitHub issues not yet tracked as task files
    if github:
        _show_github_issues(console, repo_root, github_repo, bool(compact))
    elif github_repo:
        console.print("[yellow]Warning: --repo has no effect without --github[/]")


@cli.command()
@click.option("--fix", is_flag=True, help="Try to fix simple issues")
@click.option(
    "--done-unresolved",
    is_flag=True,
    help="List done tasks that still carry open or skipped checklist items "
    "(newest first) instead of running integrity checks",
)
@click.option(
    "--scoped-only",
    is_flag=True,
    help="When task files are provided, skip eager loading of all tasks/*.md and "
    "resolve live/archived dependencies on demand (skips out-of-scope parse warnings)",
)
@click.argument("task_files", nargs=-1, type=click.Path())
def check(fix: bool, done_unresolved: bool, scoped_only: bool, task_files: list[str]):
    """Check task integrity and relationships.

    If task files are provided, only check those files.
    Otherwise, check all tasks in the tasks directory.
    """
    console = Console()

    # Find repo root and tasks directory
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    use_lazy_live = bool(scoped_only and task_files and not done_unresolved)
    global_load_errors: list[tuple[Path, str]] = []
    if use_lazy_live:
        all_tasks: list[TaskInfo] = []
    else:
        # Load all tasks to build complete task_ids set for dependency checking.
        # Capture per-file load errors so we can surface invisible tasks (files that
        # fail to parse, e.g. broken YAML frontmatter, are otherwise silently dropped
        # by load_tasks and the user sees a misleading "All N tasks verified" report).
        all_tasks = load_tasks(
            tasks_dir,
            errors_out=global_load_errors,
            # Only the full check and --done-unresolved read the subtask counts of
            # this set; a scoped check counts its own files when it loads them.
            include_subtasks=done_unresolved or not task_files,
        )
        if not all_tasks and not global_load_errors:
            console.print("[yellow]No tasks found in tasks directory![/]")
            return

    if done_unresolved:
        offenders = sorted(
            (
                t
                for t in all_tasks
                if t.state == "done" and (t.subtasks.pending > 0 or t.subtasks.skipped > 0)
            ),
            key=lambda t: t.modified,
            reverse=True,
        )
        if not offenders:
            console.print("[green]No done tasks with open or skipped items.[/]")
            return
        console.print(
            f"[bold]{len(offenders)} done task(s) with open or skipped items[/] (newest first):"
        )
        for t in offenders:
            console.print(
                f"  {t.name}  {t.subtasks.completed}/{t.subtasks.total} done, "
                f"{t.subtasks.pending} open, {t.subtasks.skipped} skipped"
            )
        return

    # Dependency resolution must also see archived tasks (tasks/archive/**),
    # which the non-recursive glob above skips — otherwise any live task that
    # depends on a completed, archived task fails with a false "not found".
    # Archived tasks are only consulted for dependency-existence and cycle
    # resolution, never pulled into validation output, and are resolved on
    # demand (see build_dependency_universe): eagerly parsing an ~8.6k-file
    # archive cost ~1.6s on every single-file pre-commit check, while only the
    # few names a validated task actually requires are ever looked up.
    dependency_universe = build_dependency_universe(
        {task.id: task for task in all_tasks},
        tasks_dir,
        preserve_load_order=True,
        lazy_live_dir=tasks_dir if use_lazy_live else None,
    )

    # Determine which tasks to validate
    scoped_load_errors: list[tuple[Path, str]] = []
    warning_load_errors: list[tuple[Path, str]] = []
    if task_files:
        # Only validate the specified files
        tasks_to_validate = []
        scoped_paths: set[Path] = set()
        for file in task_files:
            path = Path(file)
            # Handle different path formats from pre-commit
            if path.is_absolute():
                # Already absolute, use as-is
                pass
            elif str(path).startswith("tasks/"):
                # Path includes tasks/ prefix, resolve from repo root
                path = repo_root / path
            else:
                # Just filename, resolve from tasks_dir
                path = tasks_dir / path
            scoped_paths.add(path.resolve())
            try:
                file_errors: list[tuple[Path, str]] = []
                file_tasks = load_tasks(path.parent, single_file=path, errors_out=file_errors)
                scoped_load_errors.extend(file_errors)
                if file_tasks:
                    tasks_to_validate.extend(file_tasks)
                else:
                    console.print(f"[yellow]Warning: No valid task found in {file}[/]")
            except Exception as e:
                console.print(f"[red]Error reading {file}: {e}[/]")
        if not tasks_to_validate and not scoped_load_errors and not global_load_errors:
            console.print("[yellow]No valid tasks to validate![/]")
            return
        warning_load_errors = [
            error for error in global_load_errors if error[0].resolve() not in scoped_paths
        ]
        blocking_load_errors = scoped_load_errors
    else:
        # Validate all tasks
        tasks_to_validate = all_tasks
        blocking_load_errors = global_load_errors

    # A malformed task file still exists for relationship checks. Treating its
    # id as missing would turn a non-blocking out-of-scope parse warning into a
    # blocking dependency error on an otherwise valid scoped task.
    # An archived file that fails to parse still exists, for the same reason.
    task_ids = {task.id for task in all_tasks}
    task_ids.update(path.stem for path, _ in global_load_errors)
    task_ids.update(path.stem for path, _ in scoped_load_errors)

    if use_lazy_live:
        for task in tasks_to_validate:
            # Only seed live Markdown files, never other explicit input formats.
            if task.path.parent == tasks_dir and task.path.match("*.md"):
                dependency_universe[task.id] = task

    def dependency_exists(dep: str) -> bool:
        return (
            dep in task_ids
            or dependency_universe.has_live(dep)
            or dependency_universe.has_archived(dep)
        )

    # Track dependencies in tasks being validated
    tasks_with_deps = [task for task in tasks_to_validate if task.requires]

    def has_cycle(task_id: str, visited: Set[str], path: Set[str]) -> bool:
        """Check for circular dependencies."""
        if task_id in path:
            return True
        if task_id in visited:
            return False
        visited.add(task_id)
        path.add(task_id)
        # Find task object to get its dependencies (search in the full
        # dependency universe, including archived tasks)
        task = dependency_universe.get(task_id)
        if task:
            for dep in task.requires:
                if has_cycle(dep, visited, path):
                    return True
        path.remove(task_id)
        return False

    # Group issues by type
    validation_issues: list[str] = []
    dependency_issues: list[str] = []
    cycle_issues: list[str] = []

    # Collect validation issues from tasks being validated
    for task in tasks_to_validate:
        if task.issues:
            validation_issues.extend(f"{task.id}: {issue}" for issue in task.issues)

    # Check for missing dependencies
    for task in tasks_with_deps:
        for dep in task.requires:
            if not dependency_exists(dep):
                dependency_issues.append(f"{task.id}: Dependency '{dep}' not found")

    # Check for circular dependencies
    for task in tasks_with_deps:
        if has_cycle(task.id, set(), set()):
            circle = dependency_chain(task.id, task.id, dependency_universe)
            chain = f": {' -> '.join(circle)}" if circle else ""
            cycle_issues.append(f"Circular dependency detected involving task {task.id}{chain}")

    # Check for broken links in task content
    link_issues: list[str] = []
    for task in tasks_to_validate:
        try:
            post = frontmatter.load(task.path)
            broken = check_links(post.content, task.path, repo_root)
            link_issues.extend(f"{task.id}: {b}" for b in broken)
        except Exception as e:
            link_issues.append(f"{task.id}: Error reading file: {e}")

    # Report results by category
    has_issues = False

    if blocking_load_errors:
        has_issues = True
        console.print(
            f"\n[bold red]Unloadable Task Files ({len(blocking_load_errors)}) — "
            "these were silently dropped from selection:[/]"
        )
        for unloadable_path, err in blocking_load_errors:
            display_path = _display_task_path(unloadable_path, repo_root)
            console.print(f"  • {markup_escape(str(display_path))}: {markup_escape(err)}")

    if warning_load_errors:
        console.print(
            f"\n[bold yellow]WARNING: Out-of-scope unloadable task files "
            f"({len(warning_load_errors)}) — scoped validation continues:[/]"
        )
        for unloadable_path, err in warning_load_errors:
            display_path = _display_task_path(unloadable_path, repo_root)
            author = _last_committed_author(unloadable_path, repo_root)
            console.print(
                f"  • {markup_escape(str(display_path))} "
                f"(last committed author: {markup_escape(author)})"
            )
            console.print(f"    {markup_escape(err)}")

    if validation_issues:
        has_issues = True
        console.print("\n[bold red]Validation Issues:[/]")
        for issue in validation_issues:
            console.print(f"  • {_plain(issue)}")

    if dependency_issues:
        has_issues = True
        console.print("\n[bold red]Dependency Issues:[/]")
        for issue in dependency_issues:
            console.print(f"  • {_plain(issue)}")

    if cycle_issues:
        has_issues = True
        console.print("\n[bold red]Circular Dependencies:[/]")
        for issue in cycle_issues:
            console.print(f"  • {_plain(issue)}")

    if link_issues:
        has_issues = True
        console.print("\n[bold red]Broken Links:[/]")
        for issue in link_issues:
            console.print(f"  • {_plain(issue)}")

    if has_issues:
        if fix:
            console.print("\n[yellow]Auto-fix not implemented yet[/]")
            console.print("Suggested fixes:")
            console.print("  • Add missing frontmatter fields")
            console.print("  • Fix invalid state values")
            console.print("  • Update or remove invalid dependencies")
            console.print("  • Break circular dependencies")
            console.print("  • Fix or remove broken links")
        sys.exit(1)
    else:
        total = len(tasks_to_validate)
        with_subtasks = sum(1 for t in tasks_to_validate if t.subtasks.total > 0)
        console.print(
            f"\n[bold green]✓ All {total} tasks verified successfully! "
            f"({with_subtasks} with subtasks)[/]"
        )


@cli.command("check-waiting")
@click.option("--fix", is_flag=True, help="Clear resolved waiting conditions")
@click.option("--verbose", "-v", is_flag=True, help="Show detailed status")
def check_waiting(fix: bool, verbose: bool):
    """Check structured waiting_for conditions and report status.

    Checks external conditions that tasks are waiting on:
    - pr_ci: PR CI checks passing
    - pr_merged: PR merged status
    - comment: Comment matching pattern
    - time: Specific time passed

    Example waiting_for in task frontmatter:

        waiting_for:
          type: pr_ci
          ref: "gptme/gptme#1217"
    """
    from gptodo.waiting import (
        WaitType,
        check_condition,
        clear_resolved_conditions,
        parse_waiting_for,
    )

    console = Console()

    # With GPTODO_TASKS_PATH, check every store; --fix writes to task.path,
    # which is already the owning store.
    stores = get_task_stores_or_usage_error()
    if stores:
        all_tasks = load_store_tasks(stores)
    else:
        all_tasks = load_tasks(find_repo_root(Path.cwd()) / "tasks")
    if not all_tasks:
        console.print("[yellow]No tasks found in tasks directory![/]")
        return

    # Track results
    resolved_count = 0
    pending_count = 0
    skipped_count = 0
    changes_made = []

    console.print("[bold]Checking structured waiting_for conditions...[/]\n")

    for task in all_tasks:
        # Skip completed tasks
        if task.state in ["done", "cancelled"]:
            continue

        # Parse waiting_for conditions
        conditions = parse_waiting_for(task.metadata)
        if not conditions:
            continue

        # Skip task-only dependencies (handled by unblock.py)
        checkable = [c for c in conditions if c.type != WaitType.TASK]
        if not checkable:
            skipped_count += 1
            if verbose:
                console.print(
                    f"[dim]{task_store_key(task)}: Only task deps (handled by unblock.py)[/]"
                )
            continue

        # Check each condition
        all_resolved = True
        status_parts = []
        for cond in checkable:
            checked = check_condition(cond)
            if checked.resolved:
                status_parts.append(f"[green]✓ {checked.type.value}[/]")
            else:
                all_resolved = False
                err = checked.error or "pending"
                status_parts.append(f"[yellow]⏳ {checked.type.value}: {markup_escape(err)}[/]")

        # Report status
        status_str = ", ".join(status_parts)
        if all_resolved:
            if fix:
                if not clear_resolved_conditions(task.path, task.metadata.get("waiting_for")):
                    pending_count += 1
                    console.print(
                        f"[yellow]⏳ {task_store_key(task)}: Conditions changed; recheck required[/]"
                    )
                    continue
                changes_made.append(task_store_key(task))
                console.print(
                    "  [cyan]→ Removed resolved external conditions; task deps retained[/]"
                )
            resolved_count += 1
            console.print(f"[green]✓ {task_store_key(task)}[/]: {status_str}")
        else:
            pending_count += 1
            console.print(f"[yellow]⏳ {task_store_key(task)}[/]: {status_str}")

    gated = [t for t in all_tasks if t.state == "waiting" and "gate" in t.metadata]
    if gated:
        console.print("\n[bold]Gate receipts (gptodo gate sweep):[/]")
        for task in gated:
            receipt = _plain(_gate_receipt_line(task))
            console.print(f"  {task_store_key(task)}: {receipt}")

    # Summary
    console.print("\n[bold]Summary:[/]")
    console.print(f"  Resolved: [green]{resolved_count}[/]")
    console.print(f"  Pending: [yellow]{pending_count}[/]")
    if skipped_count and verbose:
        console.print(f"  Skipped (task deps): [dim]{skipped_count}[/]")

    if changes_made:
        console.print(
            f"\n[cyan]Removed resolved external conditions on {len(changes_made)} task(s):[/]"
        )
        for task_id in changes_made:
            console.print(f"  • {task_id}")


@cli.command("watch")
@click.option(
    "--interval",
    "-i",
    default=300,
    type=int,
    help="Check interval in seconds (default: 300 = 5 min)",
)
@click.option("--fix/--no-fix", default=True, help="Auto-clear resolved conditions")
@click.option("--once", is_flag=True, help="Run once and exit (for testing)")
@click.option("--verbose", "-v", is_flag=True, help="Show detailed status")
def watch(interval: int, fix: bool, once: bool, verbose: bool):
    """Daemon mode: continuously monitor waiting conditions.

    Periodically checks all tasks with structured waiting_for conditions
    and auto-clears resolved conditions. Designed for continuous operation.

    Examples:
        # Run with default 5-minute interval
        gptodo watch

        # Check every 2 minutes
        gptodo watch --interval 120

        # Single check (useful for cron/testing)
        gptodo watch --once

        # Report only, don't modify tasks
        gptodo watch --no-fix
    """
    import signal
    import time

    from gptodo.watch_interval import ensure_positive_interval

    from gptodo.waiting import (
        WaitType,
        check_condition,
        clear_resolved_conditions,
        parse_waiting_for,
    )

    ensure_positive_interval(interval)

    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Track state across iterations for change detection
    previous_state: dict[str, dict] = {}  # task_id -> {condition_ref: resolved}
    running = True

    def signal_handler(sig, frame):
        nonlocal running
        console.print("\n[yellow]Received signal, stopping...[/]")
        running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    def run_check():
        """Run a single check iteration."""
        all_tasks = load_tasks(tasks_dir)
        if not all_tasks:
            return 0, 0, []

        resolved_count = 0
        pending_count = 0
        changes = []

        for task in all_tasks:
            if task.state in ["done", "cancelled"]:
                continue

            conditions = parse_waiting_for(task.metadata)
            checkable = [c for c in conditions if c.type != WaitType.TASK]
            if not checkable:
                continue

            # Check conditions
            all_resolved = True
            task_changes = []
            for cond in checkable:
                checked = check_condition(cond)
                key = f"{cond.type.value}:{cond.ref}"

                # Track state change
                prev = previous_state.get(task.id, {}).get(key, False)
                if checked.resolved and not prev:
                    task_changes.append(f"✓ {cond.type.value}")
                if not checked.resolved:
                    all_resolved = False

                # Update state tracking
                if task.id not in previous_state:
                    previous_state[task.id] = {}
                previous_state[task.id][key] = checked.resolved

            if all_resolved:
                if fix:
                    if not clear_resolved_conditions(task.path, task.metadata.get("waiting_for")):
                        pending_count += 1
                        continue
                    changes.append((task.id, task_changes))
                resolved_count += 1
            else:
                pending_count += 1

        return resolved_count, pending_count, changes

    console.print("[bold]gptodo watch[/] - monitoring waiting conditions")
    console.print(f"  Interval: {interval}s | Auto-fix: {fix} | Tasks: {tasks_dir}")
    console.print()

    iteration = 0
    while running:
        iteration += 1
        timestamp = time.strftime("%H:%M:%S")

        resolved, pending, changes = run_check()

        # Report changes
        if changes:
            console.print(f"[cyan][{timestamp}][/] Changes detected:")
            for task_id, task_changes in changes:
                console.print(f"  [green]✓ {task_id}[/] - {', '.join(task_changes)}")
        elif verbose:
            console.print(
                f"[dim][{timestamp}] Check #{iteration}: {resolved} resolved, {pending} pending[/]"
            )

        if once:
            console.print(f"\n[bold]Final:[/] {resolved} resolved, {pending} pending")
            break

        # Sleep in small increments to handle signals promptly
        for _ in range(interval):
            if not running:
                break
            time.sleep(1)

    console.print("[dim]Watch stopped[/]")


_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# Same bound ``sweep()`` validates, so a parsed option can never overflow
# ``now + interval``; "practically never" spellings like ``9999999d`` would.
_MAX_DURATION_SECONDS = MAX_INTERVAL.total_seconds()


def _parse_duration(value: str) -> float:
    """Parse ``90``, ``90s``, ``15m``, ``2h`` or ``1d`` into seconds."""
    text = value.strip().lower()
    unit = _DURATION_UNITS.get(text[-1:]) if text else None
    number = text[:-1] if unit else text
    try:
        seconds = float(number) * (unit or 1)
    except ValueError:
        raise click.BadParameter(f"invalid duration {value!r} (use e.g. 90, 15m, 2h)")
    # float() accepts "nan"/"inf", which slip past a ``<= 0`` check and turn the
    # wait into an infinite loop (inf) or a ValueError from time.sleep (nan).
    if not math.isfinite(seconds) or seconds <= 0:
        raise click.BadParameter(f"duration must be a positive finite number, got {value!r}")
    if seconds > _MAX_DURATION_SECONDS:
        raise click.BadParameter(f"duration too large (max 100 years), got {value!r}")
    return seconds


@cli.group("gate")
def gate_group():
    """Typed wait gates: in-session tools for a task's wait condition."""


@gate_group.command("watch")
@click.argument("task_id")
@click.option(
    "--follow",
    is_flag=True,
    help="Keep watching and print each state change until the timeout.",
)
@click.option(
    "--once",
    is_flag=True,
    hidden=True,
    help="Deprecated alias: exiting on the first resolution is the default.",
)
@click.option(
    "--timeout",
    "timeout_",
    default="2h",
    show_default=True,
    help="Give up after this long (exit 124).",
)
@click.option(
    "--interval",
    default="60",
    show_default=True,
    help="Seconds between probes (one probe per interval).",
)
def gate_watch(task_id: str, follow: bool, once: bool, timeout_: str, interval: str):
    """Block until TASK_ID's wait condition resolves.

    Uses the same probe as the gate checker: a derived probe for pr/issue/time
    gates, dependency state for task gates, the authored ``probe:`` for event
    gates, then structured ``waiting_for`` conditions. An unreachable API reads
    as still waiting. Exits 0 when resolved, 124 on timeout, 2 when the task
    has no checkable condition.

    Run it as a background task so the session is woken when it fires:

        gptodo gate watch my-task --timeout 2h
    """
    from gptodo.gate_watch import find_task_file, resolve_watch, watch_until

    # Validate the options before touching the task tree: a typo must be a
    # usage error even when the task itself would fail to resolve.
    timeout_s = _parse_duration(timeout_)
    interval_s = _parse_duration(interval)
    # ``--once`` is a deprecated alias: exiting on the first resolution is the
    # default now, so only ``--follow`` selects the streaming mode.
    del once

    tasks_dir = find_repo_root(Path.cwd()) / "tasks"
    task_path = find_task_file(tasks_dir, task_id)
    if task_path is None:
        click.echo(f"Error: task {task_id!r} not found under {tasks_dir}", err=True)
        sys.exit(2)
    watch_spec = resolve_watch(task_path, tasks_dir)
    if watch_spec is None:
        click.echo(
            f"Error: task {task_id!r} has no checkable wait condition "
            "(no pr/issue/time/task gate, probe:, or structured waiting_for)",
            err=True,
        )
        sys.exit(2)
    click.echo(f"watching {task_id} via {watch_spec.source}")
    rc = watch_until(
        watch_spec,
        timeout=timeout_s,
        interval=interval_s,
        follow=follow,
        emit=lambda line: click.echo(line, nl=True),
    )
    if rc == 124:
        click.echo(f"timeout: {task_id} still waiting after {timeout_}", err=True)
    sys.exit(rc)


@gate_group.command("sweep")
@click.option(
    "--apply",
    is_flag=True,
    help="Release resolved gates and execute on_timeout (default: report only).",
)
@click.option(
    "--event-interval",
    default="15m",
    show_default=True,
    help="Minimum interval for event, task-dependency and legacy checks.",
)
@click.option(
    "--ungated-interval",
    default=None,
    show_default="--event-interval",
    help="Minimum interval for the report-only probe of a waiting task with no "
    "gate (default: --event-interval).",
)
@click.option(
    "--force", is_flag=True, help="Ignore --event-interval and --ungated-interval for this run."
)
@click.option(
    "--timeout-action",
    "timeout_actions",
    multiple=True,
    type=click.Choice(["default", "escalate", "drop"]),
    help="Only plan these on_timeout actions (repeatable; default: all). "
    "Others are reported as held and left to the agent's own policy.",
)
@click.option("--json", "output_json", is_flag=True, help="Print the receipts as JSON.")
def gate_sweep_cmd(
    apply: bool,
    event_interval: str,
    ungated_interval: str | None,
    force: bool,
    timeout_actions: tuple[str, ...],
    output_json: bool,
) -> None:
    """Evaluate waiting gates once; --apply acts. Unknown checks never time out.
    pr/issue gates resolve through one batched GraphQL query, time gates at
    the deadline, task gates on their dependencies, event gates through the
    authored probe (rate-limited per task). A resolved gate releases the task
    to todo. A passed deadline runs on_timeout: ``default`` (reversible gates
    only) releases with the default as next_action, ``escalate`` reports once
    and stamps gate.escalated, ``drop`` cancels with a notice in the body.

    Receipts in state/gate-receipts.json appear in show/explain/check-waiting.
    """
    import dataclasses
    from datetime import timedelta

    from gptodo.gate_sweep import sweep

    interval = timedelta(seconds=_parse_duration(event_interval))
    ungated = (
        timedelta(seconds=_parse_duration(ungated_interval))
        if ungated_interval is not None
        else None
    )
    tasks_dir = find_repo_root(Path.cwd()) / "tasks"
    receipts = sweep(
        tasks_dir,
        apply=apply,
        event_interval=interval,
        ungated_interval=ungated,
        force=force,
        timeout_actions=frozenset(timeout_actions) if timeout_actions else None,
    )
    if output_json:
        click.echo(json.dumps([dataclasses.asdict(r) for r in receipts], indent=2))
        return
    if not receipts:
        click.echo("No waiting tasks.")
        return
    for r in receipts:
        action = ""
        if r.action:
            action = f" -> {r.action}" + (
                "" if r.applied else (" (failed)" if apply else " (dry run)")
            )
        click.echo(f"{r.result:<11} {r.task}{action}: {r.detail} [{r.source}]")
    acted = sum(1 for r in receipts if r.applied)
    pending = sum(1 for r in receipts if r.action and not r.applied)
    click.echo(f"{len(receipts)} waiting task(s); {acted} acted on; {pending} action(s) pending")


@cli.command("triage")
@click.option("--json", "output_json", is_flag=True, help="Print findings as JSON.")
def triage_cmd(output_json: bool) -> None:
    """Report-only audit using local dependencies and stored sweep receipts."""
    import dataclasses

    from gptodo.triage import triage

    findings = triage(find_repo_root(Path.cwd()) / "tasks")
    if output_json:
        click.echo(json.dumps([dataclasses.asdict(f) for f in findings], indent=2))
        return
    for finding in findings:
        click.echo(f"{finding.task}: {finding.reason} — {finding.detail}")
    click.echo(f"{len(findings)} finding(s); report only (no tasks changed)")


# Add priority ranking to the top of the file, after imports
@cli.command("edit")
@click.argument("task_ids", nargs=-1, required=True)
@click.option(
    "--set",
    "set_fields",
    type=(str, str),
    multiple=True,
    help="Set a field value (state, priority, created). Pass 'none' to clear an optional field (e.g. --set waiting_since none).",
)
@click.option(
    "--add",
    "add_fields",
    type=(str, str),
    multiple=True,
    help="Add value to a list field (depends, tags)",
)
@click.option(
    "--remove",
    "remove_fields",
    type=(str, str),
    multiple=True,
    help="Remove value from a list field (depends, tags)",
)
@click.option(
    "--set-subtask",
    "set_subtask",
    type=(str, str),
    multiple=True,
    help="Set subtask state (subtask_text, done|todo). Repeat for a batch; selectors must be unique and unambiguous in every target task.",
)
@click.option(
    "--allow-pending",
    is_flag=True,
    help="Allow a done transition with unresolved checkboxes. Does not bypass repository commit hooks.",
)
@click.option(
    "--allow-unverified",
    is_flag=True,
    help=(
        "Allow a done transition on a task whose success_criterion has no "
        "`verified` evidence. Prefer --set verified '<what was measured, where, "
        "value, date>'."
    ),
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Bypass state-transition legality check. Required for illegal transitions "
        "(e.g. draft → active). Use only when you know what you're doing — the "
        "transition table exists to catch loop drift like watch-* tasks stuck in "
        "'active' when they should be 'waiting'."
    ),
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help=(
        "Emit structured JSON to stdout instead of human-readable output. "
        "Schema: {tasks: [{id, changes: {field: {from, to}}}], exit}. "
        "Error shape: {id, error, exit}. "
        "Human-facing warnings and status lines still go to stderr."
    ),
)
def edit(
    task_ids,
    set_fields,
    add_fields,
    remove_fields,
    set_subtask,
    allow_unverified,
    force,
    allow_pending,
    output_json,
):
    """Edit task metadata.

    Recurring tasks:
        Set `recur` on any task to make it repeating. When you mark a recurring
        task as `done`, it auto-resets to `waiting` with the next `wait` date,
        and stays hidden from `ready`/`next` until that date.

        Nd and Nh count from the day you finish. weekly, monthly and yearly
        keep to the schedule that `wait` sets, however late you finish: a yearly
        task with `wait: 2026-12-27` closed in January returns on 2027-12-27.

        Supported recur values:
            Nd      N days (e.g. 7d, 14d, 1d)
            Nh      N hours (e.g. 24h, 6h)
            weekly  same weekday as `wait`
            monthly same day of the month as `wait` (use 1-28: later days slide down to 28)
            yearly  same date as `wait`
            cron    Any 5/6-field cron expression (parsed but not evaluated
                    by gptodo — accepted for compatibility with external tools)

        Examples:
            gptodo edit weekly-review --set recur 7d
            gptodo edit daily-standup --set recur 24h
            gptodo edit monthly-report --set recur monthly

    Examples:
        gptodo edit task-123 --set state active
        gptodo edit task-123 --set priority high
        gptodo edit task-123 --set created 2025-05-05T10:00:00+02:00
        gptodo edit task-123 --add requires other-task
        gptodo edit task-123 --add tag feature
        gptodo edit task-123 --remove tag wip
        gptodo edit task-123 --set state active --add tag feature --add requires other-task
        gptodo edit task-123 --set-subtask "Handle simple responses" done

    Clearing optional fields:
        Pass 'none' as the value to clear (unset) an optional field.
        Useful when transitioning a task to a terminal state (done/cancelled)
        and removing now-stale waiting metadata:

        gptodo edit task-123 --set waiting_for none --set waiting_since none
        gptodo edit task-123 --set priority none
        gptodo edit task-123 --set next_action none

    Date formats:
        The created field accepts ISO format dates:
        - Date only: 2025-05-05
        - Date and time: 2025-05-05T10:00:00
        - With timezone: 2025-05-05T10:00:00+02:00
    """
    task_ids = tuple(use_owning_store(list(task_ids)))
    console = Console(stderr=output_json)

    def refuse(message: str, *, task_id: str | None = None, click_error: bool = False) -> NoReturn:
        """Keep every edit-level refusal machine-readable in JSON mode."""
        if output_json:
            if task_id is None and len(task_ids) == 1:
                task_id = task_ids[0]
            print(
                json.dumps(
                    {"id": task_id and owning_store_id(task_id), "error": message, "exit": 1}
                )
            )
        elif click_error:
            raise click.ClickException(message)
        else:
            console.print(f"[red]{_plain(message)}[/]")
        raise SystemExit(1)

    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Load all tasks
    tasks = load_tasks(tasks_dir, include_subtasks=False)
    if not tasks:
        refuse("No tasks found", click_error=bool(set_subtask))

    # Find tasks to edit
    try:
        target_tasks = resolve_tasks(task_ids, tasks, tasks_dir)
    except ValueError as e:
        refuse(str(e), click_error=bool(set_subtask))

    # Validate all field operations before applying any changes
    changes: list[tuple[str, str, str | None]] = []

    # Define valid fields and their validation rules
    VALID_FIELDS: dict[str, dict[str, object]] = {
        # Required fields
        "state": {"type": "enum", "values": CONFIGS["tasks"].states},
        "created": {"type": "date"},
        # Optional fields with validation
        "priority": {"type": "enum", "values": ["high", "medium", "low", "none"]},
        "task_type": {"type": "enum", "values": ["project", "action", "none"]},
        # Real workspaces use named assignees (bob, erik, alice, etc.).
        # Keep "none" as the explicit clear value; otherwise accept any string.
        "assigned_to": {"type": "string"},
        "waiting_since": {"type": "date"},
        "completed": {"type": "date"},  # When the task was marked done/cancelled
        "wait": {"type": "date"},  # Hide from queue until this date
        # Structured blockers: why this task is waiting, and (for machine-class
        # blockers) the shell command that decides whether it has cleared.
        "wait_kind": {
            "type": "enum",
            "values": ["machine", "human", "external", "hypothesis"],
        },
        "probe": {"type": "string"},
        # Optional fields with arbitrary string values
        "next_action": {"type": "string"},
        "waiting_for": {"type": "string"},
        # Cumulative waiting history. Exposed so terminal tasks can be cleaned
        # by hand with `--set <field> none`; the terminal transition below also
        # strips them automatically (TASKS.md schema).
        "first_waiting_since": {"type": "date"},
        "waiting_spell_count": {"type": "string"},
        "recur": {"type": "string"},  # Recurrence (7d, 24h, weekly, monthly, yearly)
        "parent": {"type": "string"},  # Parent task ID (for subtasks)
        "success_criterion": {"type": "string"},  # Verifiable "done" gate
        "verified": {"type": "string"},  # Measured evidence for success_criterion
        "tracking_issue": {"type": "string"},  # Human URL of the live coordination issue/PR
        "upstream_coordination_id": {"type": "string"},  # Machine claim key (github:OWNER/REPO#NUM)
        # Auto-expire (Gordon 2026-07-01)
        "expired_from": {"type": "string"},  # State the task came from before auto-expire
        "expired_at": {"type": "date"},  # Date the task was auto-expired
        # Provenance / concurrency grouping for autonomous loops
        "follow_on_from": {"type": "string"},  # Task that spawned this one
        "coordination_family": {"type": "string"},  # Tasks that must not run concurrently
        # List fields handled separately via --add/--remove
        "tags": {"type": "list"},
        "depends": {"type": "list"},  # First-class dependency field; requires is an accepted alias
        "blocks": {"type": "list"},  # Deprecated, use requires instead (note: different semantics)
        "requires": {"type": "list"},  # Required dependencies (canonical)
        "related": {"type": "list"},  # Related items (informational)
        "discovered-from": {"type": "list"},  # Tasks this was discovered from
        "output_types": {"type": "list"},
        "tracking": {"type": "list"},  # External issue/PR tracking URLs
    }

    # Workspace-registered fields ([tool.gptodo] extra_frontmatter_fields /
    # GPTODO_EXTRA_FRONTMATTER_FIELDS) are settable as free-form strings.
    # Without this, a workspace could register a field so `lint` accepts it and
    # still be unable to write it with `gptodo edit` — the same two-schema split
    # one level down. Deliberately scoped to the *extras*: upstream-known fields
    # that are absent above (session_id, worktree_path, …) are machine-written
    # and stay unsettable by hand.
    # Deprecated fields are explicitly excluded — a workspace cannot opt back
    # into an anti-design-goal field by registering it as an extra. Registering
    # `modified` would otherwise make `gptodo edit --set modified ...` succeed
    # right before `gptodo lint` rejects it, recreating the two-schema split.
    _excluded = KNOWN_FRONTMATTER_FIELDS | set(DEPRECATED_FRONTMATTER_FIELDS)
    for _extra in resolve_known_frontmatter_fields(repo_root) - _excluded:
        VALID_FIELDS.setdefault(_extra, {"type": "extension"})

    # Validate set operations
    for field, value in set_fields:
        # Check if field is valid
        if field not in VALID_FIELDS:
            refuse(
                f"Unknown field: {field}. Valid fields: {', '.join(sorted(VALID_FIELDS.keys()))}"
            )

        field_spec = VALID_FIELDS[field]

        # Handle "none" special value to clear field
        if value == "none":
            changes.append(("set", field, None))
            continue

        # List fields should use --add/--remove instead
        if field_spec["type"] == "list":
            refuse(f"Field '{field}' is a list field. Use --add or --remove instead of --set.")

        # Validate based on field type
        if field_spec["type"] == "enum":
            # For state field, normalize deprecated values
            if field == "state":
                normalized = normalize_state(value, warn=True)
                if normalized != value:
                    console.print(
                        f"[yellow]Note: State '{value}' is deprecated, normalizing to '{normalized}'[/]"
                    )
                    value = normalized
            if value not in field_spec["values"]:  # type: ignore[operator]
                valid = ", ".join(field_spec["values"])  # type: ignore[arg-type]
                refuse(f"Invalid {field}: {value}. Valid values: {valid}")

            # State-transition legality check (Gordon 2026-07-01).
            #
            # For each target task, verify the current state can transition to
            # `value`. Three severity tiers:
            #
            #   1. Reopening a terminal state (done/cancelled → anything):
            #      BLOCK unless --force. Terminal states should be sticky.
            #   2. Any other illegal transition (per VALID_TRANSITIONS):
            #      WARN by default, but complete the edit. Set
            #      GPTODO_STRICT_TRANSITIONS=1 to promote these to BLOCK.
            #   3. Legal transition: silent (normal case).
            #
            # Leaving active for todo/backlog is legal, but warns below when a
            # blocker is still set (should be `waiting`). This does not break common
            # shortcuts like todo→done that appear in existing tests + real
            # workflows.
            if field == "state":
                terminal_reopens: list[tuple[str, str, str]] = []
                other_illegal: list[tuple[str, str, str]] = []
                strict = os.environ.get("GPTODO_STRICT_TRANSITIONS", "").lower() in (
                    "1",
                    "true",
                    "yes",
                )
                for task in target_tasks:
                    current_state = normalize_state(
                        task.metadata.get("state", "backlog") or "backlog", warn=False
                    )
                    if current_state == value:
                        continue  # no-op
                    allowed = VALID_TRANSITIONS.get(current_state, [])
                    if value in allowed:
                        continue  # legal
                    entry = (task.name, current_state, value)
                    # Terminal-state reopens are the strict subset:
                    # done/cancelled have no allowed transitions.
                    if not allowed:
                        terminal_reopens.append(entry)
                    else:
                        other_illegal.append(entry)

                if terminal_reopens and not force:
                    console.print("[red]Refusing to reopen terminal state(s) without --force:[/]")
                    for tname, cur, target in terminal_reopens:
                        console.print(
                            f"  {tname}: {_plain(cur)} → {target}. Terminal states are sticky "
                            "by design; use --force if you really mean it."
                        )
                    refuse(
                        "terminal state reopen requires --force",
                        task_id=terminal_reopens[0][0] if len(terminal_reopens) == 1 else None,
                    )

                if other_illegal and strict and not force:
                    console.print(
                        "[red]GPTODO_STRICT_TRANSITIONS=1 — refusing illegal "
                        "transition(s) without --force:[/]"
                    )
                    for tname, cur, target in other_illegal:
                        legal = VALID_TRANSITIONS.get(cur, [])
                        legal_str = ", ".join(legal) if legal else "(terminal state)"
                        console.print(
                            f"  {tname}: {cur} → {target}. Legal from '{cur}': {legal_str}"
                        )
                    console.print(
                        "[yellow]Hint: `gptodo transitions` shows the full table. "
                        "Common gotcha: watch-* tasks blocked on a gate/signal "
                        "belong in 'waiting' (with `wait:` / `waiting_for:`), "
                        "not 'active'.[/]"
                    )
                    refuse(
                        "illegal transition requires --force when GPTODO_STRICT_TRANSITIONS=1",
                        task_id=other_illegal[0][0] if len(other_illegal) == 1 else None,
                    )

                if other_illegal and not force:
                    # Non-strict: warn, don't block.
                    console.print(
                        "[yellow]Warning: illegal state transition(s) per "
                        "gptodo transitions table. Proceeding — pass --force "
                        "to silence this warning; set GPTODO_STRICT_TRANSITIONS=1 "
                        "to block it instead:[/]"
                    )
                    for tname, cur, target in other_illegal:
                        legal = VALID_TRANSITIONS.get(cur, [])
                        legal_str = ", ".join(legal) if legal else "(terminal state)"
                        console.print(
                            f"  {tname}: {cur} → {target}. Legal from '{cur}': {legal_str}"
                        )

                if (terminal_reopens or other_illegal) and force:
                    console.print("[yellow]--force: proceeding with illegal transition(s):[/]")
                    for tname, cur, target in terminal_reopens + other_illegal:
                        console.print(f"  {tname}: {_plain(cur)} → {target} (forced)")
        elif field_spec["type"] == "date":
            # wait: accepts YYYY-MM-DD or YYYY-MM-DDTHH:MM; other date fields store full ISO datetime
            if field == "wait":
                from gptodo.utils import parse_wait

                parsed = parse_wait(value)
                if parsed is None:
                    refuse(f"Invalid {field} format. Use YYYY-MM-DD or YYYY-MM-DDTHH:MM")
                if isinstance(parsed, datetime):
                    value = parsed.isoformat()
                else:
                    value = parsed.isoformat()
            elif field == "waiting_since":
                # Accepts YYYY-MM-DD or full ISO datetime (e.g. YYYY-MM-DDTHH:MM:SS+00:00).
                # A value that carries a time is stored in the same ISO form `completed`
                # writes, so `lint` never rejects a value this command just accepted.
                # A bare date keeps its short form.
                try:
                    parsed = datetime.fromisoformat(value)
                except ValueError:
                    refuse(
                        f"Invalid {field} format. Use YYYY-MM-DD or ISO datetime, "
                        "or 'none' to clear the field"
                    )
                else:
                    if ":" in value:
                        value = parsed.isoformat()
            else:
                try:
                    created_dt = datetime.fromisoformat(value)
                    value = created_dt.isoformat()
                except ValueError:
                    refuse(
                        f"Invalid {field} date format. Use ISO format "
                        "(YYYY-MM-DD[THH:MM:SS+HH:MM]), or 'none' to clear the field"
                    )
        elif field_spec["type"] == "string":
            if field == "recur":
                if not is_valid_recur_value(value):
                    refuse(
                        "Invalid recur format. Use 7d, 24h, weekly, monthly, yearly, "
                        "or a cron expression like '0 9 * * 1'"
                    )
            # Arbitrary string value - no validation needed
        elif field_spec["type"] == "extension":
            # Workspace-registered extension fields (e.g. premise_check) may hold
            # structured values. Auto-detect JSON objects/arrays so the caller can
            # write `--set premise_check '{"checked_at": "…", "verdict": "verified"}'`
            # and get a mapping, not a quoted string.
            stripped = value.strip()
            if stripped.startswith(("{", "[")):
                try:
                    value = json.loads(stripped)
                except json.JSONDecodeError as e:
                    refuse(f"Field '{field}': value looks like JSON but could not be parsed: {e}")
            # Plain scalar extension values pass through unchanged.

        changes.append(("set", field, value))

    # Validate subtask operation
    for subtask_text, state in set_subtask:
        if state not in ["done", "todo"]:
            refuse(f"Invalid subtask state: {state}. Valid values: done, todo", click_error=True)
        if not subtask_text.strip():
            refuse("Subtask selector must not be empty", click_error=True)
        changes.append(("set_subtask", subtask_text, state))

    # Canonical list fields in task metadata (no aliases)
    CANONICAL_LIST_FIELDS = {
        "tags",
        "depends",
        "requires",
        "blocks",
        "related",
        "discovered-from",
    }

    # Allowed fields for --add/--remove operations (includes aliases)
    ADDABLE_FIELDS = CANONICAL_LIST_FIELDS | {
        "deps",
        "tag",
        "dep",
        "require",
        "block",
    }

    # Normalize field names (tag -> tags, dep -> depends, deps -> depends, require -> requires, block -> requires, blocks -> requires)
    FIELD_ALIASES = {
        "tag": "tags",
        "dep": "depends",
        "deps": "depends",
        "require": "requires",
        "block": "requires",
        "blocks": "requires",
    }

    # Validate add/remove operations
    for op, fields in [("add", add_fields), ("remove", remove_fields)]:
        for field, value in fields:
            if field not in ADDABLE_FIELDS:
                refuse(
                    f"Cannot {op} to field: {field}. Use --{op} with deps/tags/requires/related/discovered-from."
                )

            # Warn about blocks → requires semantic change
            if field in ("block", "blocks"):
                console.print(
                    "[yellow]Warning: 'blocks' is deprecated. Use 'requires' instead. "
                    "Note: semantics have changed - 'requires' means dependencies this task needs, "
                    "not tasks that this task blocks.[/]"
                )

            field = FIELD_ALIASES.get(field, field)
            # `--remove tags ""` stays possible, to clean up an older empty item.
            if op == "add" and not value.strip():
                refuse(f"Cannot add an empty value to {field}")
            if field in ("depends", "requires"):
                # A task that is gone can still be removed, in any spelling.
                value = dependency_id(value, tasks_dir, must_exist=op == "add")
                if op == "remove":  # older versions stored other spellings of it
                    stored = {
                        str(dep)
                        for task in target_tasks
                        for dep in _as_list(task.metadata.get(field), dep_field=True)
                    }
                    changes += [
                        (op, field, d)
                        for d in sorted(stored - {value})
                        if dependency_id(d, tasks_dir, must_exist=False) == value
                    ]
            changes.append((op, field, value))

    if not changes:
        refuse("No changes specified. Use --set, --add, or --remove.")

    from gptodo.lifecycle import (
        TransitionError,
        done_gate_blockers,
        mutate_task,
        resolve_subtask_lines,
        set_subtask_line_state,
    )

    # Resolve the whole checklist batch against every target before writing any
    # of them; mutate_task re-resolves under its lock against the fresh body.
    subtask_edits = [(f, v) for op, f, v in changes if op == "set_subtask" and v is not None]
    for task in target_tasks:
        try:
            resolve_subtask_lines(frontmatter.load(task.path).content, subtask_edits)
        except TransitionError as exc:
            refuse(f"{task.name}: {exc}", task_id=task.name, click_error=True)

    # Reject incomplete done transitions before writing any target, so a
    # rejected candidate never half-writes the batch. Counts run on the
    # pre-edit body; set_subtask edits were validated above and mutate_task
    # re-resolves under the lock.
    def _projected_content(post) -> str:
        # Project same-command subtask edits onto the body with the exact
        # toggle mutate_task applies, so a task whose last pending (or skipped,
        # or blockquoted) checkbox is ticked by this edit counts as resolved,
        # and one unticked by this edit counts as pending.
        content = str(post.content)
        if not subtask_edits:
            return content
        try:
            selection = resolve_subtask_lines(content, subtask_edits)
        except TransitionError:
            return content
        lines = content.split("\n")
        for text, value in subtask_edits:
            if text in selection:
                lines[selection[text]] = set_subtask_line_state(lines[selection[text]], value)
        return "\n".join(lines)

    def _will_reset_to_waiting(meta: dict, changes: list) -> bool:
        """Whether marking done resets the task to waiting instead of closing it.

        Judged on the post-edit recur value, with the same parse that gates the
        reset in mutate_task: a cron or malformed recur, or one cleared in this
        edit, leaves the task in done, so the done gates apply to it.
        """
        recur = meta.get("recur")
        for op, field, value in changes:
            if op == "set" and field == "recur":
                recur = value
        return resets_on_done(recur)

    pending_done = []
    pending_ids = []
    for task in target_tasks:
        post = frontmatter.load(task.path)
        prior = normalize_state(str(post.metadata.get("state", "backlog") or "backlog"), warn=False)
        if prior == "done":
            continue
        if not any(
            op == "set" and field == "state" and value == "done" for op, field, value in changes
        ):
            continue
        problems, _ = done_gate_blockers(
            post.metadata,
            _projected_content(post),
            will_reset=_will_reset_to_waiting(post.metadata, changes),
        )
        if problems:
            pending_done.append(f"{task.name}: {', '.join(problems)}")
            pending_ids.append(task.name)

    # A task with a success_criterion is done only when the criterion was
    # measured: `verified` must already be set or be set in this command.
    # Recurring tasks reset to waiting instead of closing, so they are exempt.
    setting_done = any(
        op == "set" and field == "state" and value == "done" for op, field, value in changes
    )
    unverified: list[str] = []
    if setting_done:
        for task in target_tasks:
            meta = frontmatter.load(task.path).metadata
            prior = normalize_state(str(meta.get("state", "backlog") or "backlog"), warn=False)
            if prior == "done" or _will_reset_to_waiting(meta, changes):
                continue
            # Evidence as it will be on disk: apply this command's verified edits
            # in order, so `--set verified none` clears rather than supplies it.
            final_verified = meta.get("verified")
            for op, field, value in changes:
                if op == "set" and field == "verified":
                    final_verified = value
            _, is_unverified = done_gate_blockers(
                meta, "", final_verified=final_verified or "", will_reset=False
            )
            if is_unverified:
                unverified.append(task.name)
    if unverified:
        names = ", ".join(unverified)
        if not allow_unverified:
            refuse(
                f"Cannot mark done: {names} has a success_criterion but no `verified` "
                "evidence. Measure the criterion, then add --set verified "
                "'<what was measured, where, the value, the date>'; if it cannot be "
                "measured yet, set state waiting with the check date. "
                "Use --allow-unverified only for an intentional override.",
                task_id=unverified[0] if len(unverified) == 1 else None,
                click_error=True,
            )
        console.print(f"[yellow]--allow-unverified: {names}[/]")

    if pending_done:
        details = "; ".join(pending_done)
        if not allow_pending:
            refuse(
                f"Cannot mark done: {details}. Tick completed items; skip a dropped item "
                "with a link to the follow-up task or issue that owns it (tasks/<id>.md, "
                "owner/repo#N, URL, [[id]]) or with 'declined: <reason>'. "
                "Use --allow-pending only for an intentional override.",
                task_id=pending_ids[0] if len(pending_ids) == 1 else None,
                click_error=True,
            )
        console.print(f"[yellow]--allow-pending: {markup_escape(details)}[/]")

    # Skipped items are a legitimate way to close, but they should stay visible
    # at the moment of closing. Unaccounted ones were refused above unless
    # --allow-pending was given; flag those again next to their title.
    for task in target_tasks:
        post = frontmatter.load(task.path)
        prior = normalize_state(str(post.metadata.get("state", "backlog") or "backlog"), warn=False)
        if prior == "done" or not any(
            op == "set" and field == "state" and value == "done" for op, field, value in changes
        ):
            continue
        skipped_items = skipped_subtask_items(_projected_content(post))
        if not skipped_items:
            continue
        err_console = Console(stderr=True)
        err_console.print(
            f"[yellow]⚠ {markup_escape(task.name)}: marking done with "
            f"{len(skipped_items)} skipped item(s):[/]"
        )
        for title, accounted in skipped_items:
            err_console.print(f"[yellow]    - {markup_escape(title)}[/]")
            if not accounted:
                err_console.print(
                    "[yellow]      ↳ no follow-up link or 'declined:'; add the "
                    "tasks/<id>.md path or issue ref that owns it, or 'declined: <reason>'[/]"
                )

    from gptodo.lifecycle import requeue_blockers, run_completion_effects

    completion_paths: list[Path] = []
    task_results: list[dict] = []
    try:
        for task in target_tasks:
            try:
                # Batch edits commit every target before any cross-task completion
                # effect runs. Otherwise completing a child can mutate a parent that
                # is still waiting for its explicit edit later in this same command.
                result = mutate_task(task.path, changes, force=force, completion_effects=False)
            except TransitionError as exc:
                refuse(
                    f"{task.name}: {exc}" if subtask_edits else str(exc),
                    task_id=task.name,
                    click_error=bool(subtask_edits),
                )
            left = requeue_blockers(result.old_state, result.effective_state, result.post.metadata)
            if left:
                console.print(
                    f"[yellow]Warning: {_plain(task.name)} is back in "
                    f"'{result.effective_state}' but still has {' and '.join(left)}. "
                    "Clear it (--set waiting_for none; remove a gate from the file), "
                    "or use state 'waiting'.[/]"
                )
            # Same states as mutate_task: a cancelled task releases its dependents too.
            if result.requested_state in ("done", "cancelled") and result.effective_state in (
                "done",
                "cancelled",
            ):
                completion_paths.append(task.path)
            if output_json:
                task_result: dict = {
                    "id": owning_store_id(task.name),
                    "changes": {
                        field: {"from": current, "to": new_val}
                        for field, (current, new_val) in sorted(result.changed_fields.items())
                    },
                }
                if result.requested_state == "done" and result.effective_state == "waiting":
                    task_result["recurred"] = True
                    task_result["next_wait"] = str(result.post.metadata.get("wait", ""))
                task_results.append(task_result)
            else:
                console.print(f"\nChanges to apply:\n  {task.name}:")
                for field, (current, new) in sorted(result.changed_fields.items()):
                    console.print(f"    {field}: {_plain(current)} -> {_plain(new)}")
                if result.requested_state == "done" and result.effective_state == "waiting":
                    console.print(
                        f"[cyan]↩ {task.name} recurring — reset to waiting, next wait: {result.post.metadata['wait']}[/]"
                    )
                elif (
                    result.requested_state == "waiting"
                    and result.old_state != "waiting"
                    and result.written
                ):
                    _print_park_self_check(task.name)
    finally:
        # Earlier writes remain committed even if a later read/replace fails.
        for path in completion_paths:
            run_completion_effects(path)

    added = [v for op, f, v in changes if op == "add" and f in ("requires", "depends") and v]
    if added:
        universe = build_dependency_universe({t.name: t for t in load_tasks(tasks_dir)}, tasks_dir)
        for task in target_tasks:
            for warning in dependency_warnings(task.name, added, universe, tasks_dir):
                click.echo(f"Warning: {warning}", err=True)

    if output_json:

        def json_safe(value: Any) -> Any:
            # Keep every entry when distinct YAML keys stringify identically.
            if isinstance(value, dict):
                keys = [str(key) for key in value]
                if len(set(keys)) != len(keys):
                    return {
                        "$yaml_mapping": [
                            [json_safe(key), json_safe(item)] for key, item in value.items()
                        ]
                    }
                return {str(key): json_safe(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [json_safe(item) for item in value]
            if isinstance(value, float) and not math.isfinite(value):
                return str(value)
            return value

        print(
            json.dumps(json_safe({"tasks": task_results, "exit": 0}), default=str, allow_nan=False)
        )
    else:
        # Show success message
        count = len(target_tasks)
        console.print(f"[green]✓ Updated {count} task{'s' if count > 1 else ''}[/]")


# States that cannot be claimed (already terminal or deliberately deferred/blocked).
_CLAIM_REFUSED_STATES = {
    "waiting",
    "ready_for_review",
    "draft",
    "someday",
    "done",
    "cancelled",
    "expired",
}
# States that get auto-promoted to active on claim.
_CLAIM_PROMOTABLE_STATES = {"backlog", "todo"}


def _resolve_agent_name(repo_root: Path, override: str | None) -> str:
    """Resolve the agent name for a claim.

    Order:
        1. ``--agent NAME`` CLI override
        2. ``GPTODO_AGENT_NAME`` env var
        3. ``[agent].name`` from ``gptme.toml`` (lowercased)
        4. fallback ``"agent"``
    """
    if override is not None:
        stripped = override.strip()
        if stripped:
            return stripped

    env_name = os.environ.get("GPTODO_AGENT_NAME", "").strip()
    if env_name:
        return env_name

    gptme_toml = repo_root / "gptme.toml"
    if gptme_toml.exists():
        try:
            try:
                import tomllib  # type: ignore[import-not-found]
            except ModuleNotFoundError:
                try:
                    import tomli as tomllib  # type: ignore[import-not-found,no-redef]
                except ModuleNotFoundError:
                    Console(stderr=True).print(
                        "[yellow]Warning: tomli is required on Python <3.11 to read "
                        "gptme.toml; falling back to 'agent'[/]"
                    )
                    return "agent"

            data = tomllib.loads(gptme_toml.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            Console(stderr=True).print(
                f"[yellow]Warning: Failed to load {gptme_toml}: {exc}. Falling back to 'agent'.[/]"
            )
            return "agent"

        agent_section = data.get("agent")
        if isinstance(agent_section, dict):
            name = agent_section.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip().lower()

    return "agent"


@cli.command("claim")
@click.argument("task_id")
@click.option("--agent", "agent_override", default=None, help="Agent name to record as owner.")
@click.option(
    "--force",
    "-f",
    is_flag=True,
    help="Take over an active task that another agent owns.",
)
def claim(task_id: str, agent_override: str | None, force: bool):
    """Claim a task for the current agent.

    Sets ``state: active`` (for backlog/todo), records ``assigned_to`` and
    ``assigned_at``, and refuses to claim waiting / ready_for_review /
    draft / someday / terminal tasks. An active task owned by a different
    agent is refused unless ``--force`` is given.

    Agent name resolution: --agent flag, then GPTODO_AGENT_NAME env var,
    then [agent].name from gptme.toml (lowercased), else "agent".

    Examples:
        gptodo claim my-task
        gptodo claim my-task --agent bob
        gptodo claim my-task --agent bob --force  # take over from another owner
    """
    (task_id,) = use_owning_store([task_id])
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    tasks = load_tasks(tasks_dir, include_subtasks=False)
    if not tasks:
        console.print("[red]No tasks found[/]")
        sys.exit(1)

    try:
        target_tasks = resolve_tasks([task_id], tasks, tasks_dir)
    except ValueError as e:
        console.print(f"[red]{_plain(e)}[/]")
        sys.exit(1)

    if len(target_tasks) != 1:
        console.print(f"[red]claim requires exactly one task, got {len(target_tasks)}[/]")
        sys.exit(1)

    task = target_tasks[0]
    agent = _resolve_agent_name(caller_repo_root(repo_root), agent_override)

    from gptodo.lifecycle import mutate_task, TransitionError

    def prepare(post):
        current_state = normalize_state(post.metadata.get("state", "backlog"), warn=False)
        if current_state in _CLAIM_REFUSED_STATES:
            raise TransitionError(
                f"Refusing to claim {task.id}: state is '{current_state}'. "
                "Release from draft, resolve the blocker, or revive from someday/expired before claiming."
            )
        owner = post.metadata.get("assigned_to")
        same_owner = isinstance(owner, str) and owner.strip().lower() == agent.lower()
        if (
            current_state == "active"
            and same_owner
            and post.metadata.get("assigned_at") is not None
        ):
            return []
        if current_state == "active" and owner and not same_owner and not force:
            raise TransitionError(
                f"Refusing to claim {task.id}: it is active and owned by '{owner}'. "
                "Use --force to take it over."
            )
        return [
            ("set", "state", "active"),
            ("set", "assigned_to", agent),
            ("set", "assigned_at", datetime.now(timezone.utc).replace(microsecond=0).isoformat()),
        ]

    try:
        result = mutate_task(task.path, prepare=prepare, expected_state=task.state)
    except TransitionError as exc:
        console.print(f"[red]{exc}[/]")
        sys.exit(1)
    if not result.written:
        console.print(f"[yellow]Already claimed:[/] {task.id} (owner={agent})")
    else:
        console.print(
            f"[green]✓ Claimed[/] {task.id} (state: {result.old_state} → active, owner: {agent})"
        )


@cli.command("tags")
@click.option("--state", help="Filter by task state")
@click.option("--list", "show_tasks", is_flag=True, help="List tasks for each tag")
@click.argument("filter_tags", nargs=-1)
def tags(state: str | None, show_tasks: bool, filter_tags: tuple[str, ...]):
    """List all tags and their task counts.

    Examples:
        tasks tags                    # Show all tags and counts
        tasks tags --list            # Show tags with task lists
        tasks tags --state active    # Only count active tasks
        tasks tags automation ai     # Show specific tags
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Load all tasks
    tasks = load_tasks(tasks_dir)
    if not tasks:
        console.print("[yellow]No tasks found![/]")
        return

    # Filter by state if specified
    if state:
        if state not in CONFIGS["tasks"].states:
            console.print(f"[red]Invalid state: {state}[/]")
            return
        tasks = [t for t in tasks if t.state == state]
        if not tasks:
            console.print(f"[yellow]No tasks with state '{state}'[/]")
            return
        console.print(f"[blue]Showing tags for {state} tasks[/]\n")

    # Collect tags and count tasks
    tag_tasks: Dict[str, List[TaskInfo]] = {}
    for task in tasks:
        for tag in task.tags:
            if tag not in tag_tasks:
                tag_tasks[tag] = []
            tag_tasks[tag].append(task)

    if not tag_tasks:
        console.print("[yellow]No tags found![/]")
        return

    # Filter tags if specified
    if filter_tags:
        filtered_tags = {}
        for tag in filter_tags:
            if tag in tag_tasks:
                filtered_tags[tag] = tag_tasks[tag]
            else:
                console.print(f"[yellow]Warning: Tag '{tag}' not found[/]")
        tag_tasks = filtered_tags
        if not tag_tasks:
            console.print("[yellow]No matching tags found![/]")
            return

    # Sort tags by frequency (most used first)
    sorted_tags = sorted(tag_tasks.items(), key=lambda x: (-len(x[1]), x[0]))

    # Print header
    console.print("\n🏷️  Task Tags")

    # Create rows for tabulate
    rows = []
    for tag, tag_task_list in sorted_tags:
        count = len(tag_task_list)
        # Always show tasks if specific tags were requested
        if show_tasks or filter_tags:
            # Sort tasks by state and name
            tag_task_list.sort(key=lambda t: (t.state or "", t.name))
            # Format task list with state emojis
            task_list = []
            for task in tag_task_list:
                emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
                task_list.append(f"{emoji} {task.name}")
            tasks_str = "\n".join(task_list)
            rows.append([tag, str(count), tasks_str])
        else:
            rows.append([tag, str(count)])

    # Print table using tabulate with simple format
    headers = ["Tag", "Count", "Tasks"] if (show_tasks or filter_tags) else ["Tag", "Count"]
    console.print(markup_escape(tabulate(rows, headers=headers, tablefmt="plain")))

    # Print summary
    total_tags = len(sorted_tags)
    total_tasks = len(tasks)
    tagged_tasks = len(set(task.name for tasks in tag_tasks.values() for task in tasks))
    console.print(
        f"\nFound {total_tags} tags across {tagged_tasks} tasks "
        f"({total_tasks - tagged_tasks} untagged)"
    )


def _overdue_gate(task):
    """Return ``(instant, field, gate_kind, gate_deadline)`` for the earliest passed gate."""
    candidates: list[tuple[float, str, str | None, datetime | None]] = []
    if task_wait_gate_passed(task):
        wait = task.wait
        if not isinstance(wait, datetime):
            wait = datetime.combine(wait, datetime.min.time())
        # Naive waits and date-only midnight use local time, matching the gate predicate.
        candidates.append((wait.timestamp(), "wait", None, None))
    if task_gate_deadline_passed(task):
        gate = parse_gate(task.metadata)
        assert gate is not None and gate.deadline is not None  # Checked by the predicate.
        candidates.append(
            (gate.deadline.timestamp(), "gate.deadline", gate.kind.value, gate.deadline)
        )
    return min(candidates, key=lambda c: c[0]) if candidates else None


def _print_overdue_waiting(
    all_tasks, output_json, output_jsonl, pool_filter, exclude_pool, json_extra
):
    """Print blocked tasks whose wait: date or typed gate.deadline has passed."""
    gates = {}
    for task in all_tasks:
        if not task_matches_pool_filter(task, pool=pool_filter, exclude_pool=exclude_pool):
            continue
        if (overdue := _overdue_gate(task)) is not None:
            gates[task.name] = overdue
    overdue_tasks = [task for task in all_tasks if task.name in gates]

    # Oldest gate first: the longest-overdue re-check is the most likely to have rotted.
    overdue_tasks.sort(key=lambda t: (gates[t.name][0], -t.priority_rank, t.created))

    def _row(task):
        _, gated_by, gate_kind, gate_deadline = gates[task.name]
        data = task_to_dict(task)
        data["wait"] = str(task.wait) if task.wait is not None else None
        data["waiting_for"] = str(task.metadata.get("waiting_for") or "")
        data["gated_by"] = gated_by
        data["gate_kind"] = gate_kind
        data["gate_deadline"] = gate_deadline.isoformat() if gate_deadline else None
        return data

    def _gate_cell(task):
        _, gated_by, gate_kind, gate_deadline = gates[task.name]
        if gated_by == "wait":
            return str(task.wait)
        return f"{gate_deadline.isoformat()} (gate:{gate_kind})"

    if output_jsonl:
        for task in overdue_tasks:
            print(json.dumps(_row(task)))
        return
    if output_json:
        print(
            json.dumps(
                {
                    "overdue_tasks": [_row(t) for t in overdue_tasks],
                    "count": len(overdue_tasks),
                    **json_extra,
                },
                indent=2,
            )
        )
        return

    console = Console()
    if not overdue_tasks:
        console.print("[green]No blocked tasks past their wait: date or gate deadline.[/]")
        return
    table = Table(
        title=f"[bold yellow]Re-check: wait/gate deadline passed[/] ({len(overdue_tasks)} still blocked)"
    )
    table.add_column("Task", style="cyan")
    table.add_column("State", style="blue")
    table.add_column("Wait", style="yellow", no_wrap=True)
    table.add_column("Waiting for", style="white")
    for task in overdue_tasks:
        table.add_row(
            task.name,
            _plain(task.state or ""),
            _gate_cell(task),
            markup_escape(str(task.metadata.get("waiting_for") or ("state: waiting"))),
        )
    console.print(table)
    console.print(
        "[dim]Resolve, set a new wait: date, or clear waiting_for to make these ready.[/]"
    )


@cli.command("ready")
@click.option(
    "--state",
    type=click.Choice(
        [
            "backlog",
            "todo",
            "active",
            "ready_for_review",
            "someday",
            "draft",
            "both",
            "actionable",
        ]
    ),
    default="both",
    help=(
        "Filter by task state. 'both' = backlog+todo+active (default). "
        "'actionable' = backlog+todo+active+ready_for_review (everything locally workable). "
        "'ready_for_review' = only tasks awaiting local review/verification. "
        "'someday' = explicitly query deferred tasks. "
        "'draft' = explicitly query in-progress plans (not released)."
    ),
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.option(
    "--jsonl",
    "output_jsonl",
    is_flag=True,
    help="Output as JSONL (one task per line) - compact for LLM consumption",
)
@click.option(
    "--use-cache",
    "use_cache",
    is_flag=True,
    help="Check URL-based requires against cached states (run 'fetch' first)",
)
@click.option(
    "--pool",
    "pool_filter",
    default="general",
    help="Only show tasks in this pool. Use 'all' to see every pool, 'frontier' for frontier only. Default: 'general' (non-default pools hidden).",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
@click.option(
    "--skip-claimed",
    "skip_claimed",
    is_flag=True,
    help=(
        "Skip tasks already claimed by another coordination session. "
        "Reads state/coordination/coord.db. No DB means no claims; an unreadable "
        "DB gives a warning and '\"claims_unknown\": true' in --json."
    ),
)
@click.option(
    "--overdue",
    is_flag=True,
    help=(
        "List blocked tasks (waiting_for / state: waiting) whose wait: date or "
        "typed gate.deadline has passed, for re-checking. Does not release them; "
        "ignores --state."
    ),
)
def ready(
    state,
    output_json,
    output_jsonl,
    use_cache,
    pool_filter,
    exclude_pool,
    skip_claimed,
    overdue=False,
):
    """List all ready (unblocked) tasks.

    Shows tasks that have no dependencies or whose dependencies are all completed.
    Inspired by beads' `bd ready` command for finding work to do.

    Use --json for machine-readable output in autonomous workflows.
    Use --jsonl for compact one-task-per-line output (better with head -n).
    Use --use-cache to also check URL-based 'requires' against cached issue states.
    Use --pool to filter by work pool; default hides non-default pools (e.g. frontier).
    Use --pool all to see every pool; --pool frontier for frontier only.
    Use --skip-claimed to hide tasks claimed by a concurrent coordination session.
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    stores = get_task_stores_or_usage_error()
    if stores:
        # GPTODO_TASKS_PATH: one queue over every store, as in ``next``.
        all_tasks, dep_dict = load_store_keyed_tasks(stores)
    else:
        # Checkboxes are counted below, for the ready tasks only.
        all_tasks = load_tasks(tasks_dir, include_subtasks=overdue)
    claimed = get_claimed_task_ids(repo_root) if skip_claimed else set()
    claims_unknown = claimed is None
    unknown = {"claims_unknown": True} if claims_unknown else {}
    if overdue:
        all_tasks = [task for task in all_tasks if not is_claimed(task, claimed or set())]
        _print_overdue_waiting(
            all_tasks, output_json, output_jsonl, pool_filter, exclude_pool, unknown
        )
        return

    if not all_tasks:
        if output_json:
            print("No tasks found", file=sys.stderr)
            print(json.dumps({"ready_tasks": [], "count": 0, **unknown}, indent=2))
            return
        if output_jsonl:
            print("No tasks found", file=sys.stderr)
            return  # Empty output for JSONL
        print_no_tasks(console, *([d for _, d in stores] if stores else [tasks_dir]))
        return

    # Create task lookup dictionary
    tasks_dict = {task.name: task for task in all_tasks}

    # Build a dependency-resolution dict that also includes archived tasks so that
    # tasks whose prerequisites were moved to tasks/archive/ are not falsely blocked.
    # Archived tasks are added first and live tasks overlaid on top: a live task with
    # the same name must win, matching `gptodo check`'s dependency_universe (which
    # lists live tasks first). Otherwise a stale archived copy would shadow the live
    # task's state and falsely unblock anything depending on that name.
    # Archived tasks are resolved on demand: parsing the whole archive eagerly
    # costs ~0.8s on a large task tree, while only a few names are referenced.
    if not stores:
        dep_dict = build_dependency_universe(tasks_dict, tasks_dir)

    # Load cache if requested
    issue_cache: Dict[str, Any] | None = None
    if use_cache:
        cache_path = get_cache_path(repo_root)
        issue_cache = load_cache(cache_path)
        if not issue_cache:
            console.print("[yellow]Warning: Cache empty. Run 'gptodo fetch' first.[/]")

    # Filter by state first
    if state == "backlog":
        filtered_tasks = [task for task in all_tasks if task.state == "backlog"]
    elif state == "todo":
        filtered_tasks = [task for task in all_tasks if task.state == "todo"]
    elif state == "active":
        filtered_tasks = [task for task in all_tasks if task.state == "active"]
    elif state == "ready_for_review":
        filtered_tasks = [task for task in all_tasks if task.state == "ready_for_review"]
    elif state == "someday":
        filtered_tasks = [task for task in all_tasks if task.state == "someday"]
    elif state == "draft":
        filtered_tasks = [task for task in all_tasks if task.state == "draft"]
    elif state == "actionable":
        filtered_tasks = [
            task
            for task in all_tasks
            if task.state in ["backlog", "todo", "active", "ready_for_review"]
        ]
    else:  # both
        filtered_tasks = [task for task in all_tasks if is_selectable(task)]

    # Apply pool filter (default: general only; --pool all to see every pool)
    filtered_tasks = [
        task
        for task in filtered_tasks
        if task_matches_pool_filter(task, pool=pool_filter, exclude_pool=exclude_pool)
    ]

    # Filter for ready (unblocked) tasks.
    # ready_for_review tasks: work is done; skip dependency checks, only check waiting_for.
    if state == "ready_for_review":
        ready_tasks = [task for task in filtered_tasks if not task_has_waiting_blocker(task)]
    elif state == "actionable":
        # backlog/todo/active go through full is_task_ready;
        # ready_for_review only needs waiting check
        ready_tasks = [
            task
            for task in filtered_tasks
            if (task.state == "ready_for_review" and not task_has_waiting_blocker(task))
            or (task.state in SELECTABLE_STATES and is_task_ready(task, dep_dict, issue_cache))
        ]
    else:
        ready_tasks = [
            task for task in filtered_tasks if is_task_ready(task, dep_dict, issue_cache)
        ]

    if not ready_tasks:
        if output_json:
            print("No ready tasks found", file=sys.stderr)
            print(json.dumps({"ready_tasks": [], "count": 0, **unknown}, indent=2))
            return
        if output_jsonl:
            print("No ready tasks found", file=sys.stderr)
            return  # Empty output for JSONL
        console.print("[yellow]No ready tasks found![/]")
        print_nothing_ready(console, filtered_tasks, dep_dict, issue_cache)
        return

    # Sort by priority (high to low) and then by creation date (oldest first)
    ready_tasks.sort(
        key=lambda t: (
            -t.priority_rank,
            t.created,
        )
    )

    # Filter out tasks claimed by another coordination session
    if skip_claimed:
        if claimed:
            ready_tasks = [t for t in ready_tasks if not is_claimed(t, claimed)]
        if not ready_tasks:
            if output_json:
                print("No ready tasks found", file=sys.stderr)
                print(json.dumps({"ready_tasks": [], "count": 0}, indent=2))
                return
            if output_jsonl:
                print("No ready tasks found", file=sys.stderr)
                return
            console.print("[yellow]No ready tasks found (all claimed by concurrent sessions)![/]")
            return

    if not stores:
        fill_subtask_counts(ready_tasks)

    # JSONL output - one task per line (compact for LLM consumption)
    if output_jsonl:
        for task in ready_tasks:
            print(json.dumps(task_to_dict(task)))
        return

    # JSON output for machine consumption
    if output_json:
        result = {
            "ready_tasks": [task_to_dict(t) for t in ready_tasks],
            "count": len(ready_tasks),
        }
        if claims_unknown:
            result["claims_unknown"] = True
        print(json.dumps(result, indent=2))
        return

    # Create table
    table = Table(title=f"[bold green]Ready Tasks[/] ({len(ready_tasks)} unblocked)")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("State", style="blue")
    table.add_column("Priority", style="yellow")
    table.add_column("Task", style="white")
    table.add_column("Subtasks", style="magenta")
    table.add_column("Activity", style="green")  # New activity indicator

    # Create stable enumerated ID mapping
    tasks_by_date = sorted(all_tasks, key=lambda t: t.created)
    name_to_enum_id = {task.name: i for i, task in enumerate(tasks_by_date, 1)}

    for task in ready_tasks:
        enum_id = name_to_enum_id[task.name]
        state_emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
        priority_emoji = STATE_EMOJIS.get(task.priority or "", "")

        if task.subtasks.total > 0:
            subtasks_str = f"{task.subtasks.completed}/{task.subtasks.total}"
        else:
            subtasks_str = "-"

        # Check for new activity on tracked URLs (Issue #241)
        activity_str = "-"
        if use_cache and issue_cache:
            tracking = task.metadata.get("tracking")
            waiting_since = task.metadata.get("waiting_since")
            if tracking and waiting_since:
                # Handle tracking as list or string
                tracking_urls = tracking if isinstance(tracking, list) else [tracking]
                for url in tracking_urls:
                    cached = issue_cache.get(url)
                    if cached and has_new_activity(cached.get("updatedAt"), waiting_since):
                        activity_str = "[bold green]🔔 NEW[/]"
                        break

        table.add_row(
            str(enum_id),
            state_emoji,
            priority_emoji or _plain(task.priority or ""),
            task.name,
            subtasks_str,
            activity_str,
        )

    console.print(table)
    console.print("\n[dim]Run [bold]gptodo next[/] to pick the top priority ready task[/]")


@cli.command("next")
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.option(
    "--use-cache",
    "use_cache",
    is_flag=True,
    help="Check URL-based requires against cached states (run 'fetch' first)",
)
@click.option(
    "--pool",
    "pool_filter",
    default="general",
    help="Only consider tasks in this pool. Use 'all' to see every pool, 'frontier' for frontier only. Default: 'general' (non-default pools hidden).",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
@click.option(
    "--limit",
    "-n",
    default=1,
    type=click.IntRange(min=1),
    help=(
        "Show the next N tasks as a simulated sequence, not just the top one. "
        "Each pick is 'completed' in memory, so tasks that only become "
        "unblocked partway down the list still appear. Default: 1."
    ),
)
@click.option(
    "--order",
    type=click.Choice(["priority", "unblock"]),
    default="priority",
    help=(
        "priority (default): greedy by the normal next-task ordering — "
        "literally 'what's next, then next'. "
        "unblock: at each step take the task that unblocks the most downstream "
        "work — surfaces the critical path rather than the priority path."
    ),
)
@click.option(
    "--skip-claimed",
    "skip_claimed",
    is_flag=True,
    help=(
        "Skip tasks already claimed by another coordination session. "
        "Reads state/coordination/coord.db. No DB means no claims; an unreadable "
        "DB gives a warning and '\"claims_unknown\": true' in --json."
    ),
)
def next_(output_json, use_cache, pool_filter, exclude_pool, limit, order, skip_claimed=False):
    """Show the highest priority ready (unblocked) task.

    Picks from new or active tasks that have no dependencies
    or whose dependencies are all completed.

    With --limit N, simulates working the queue sequentially: after each pick
    the task is treated as done (in memory only — task files are never
    written), the ready set is recomputed, and newly unblocked tasks become
    eligible. This surfaces work that `gptodo ready` cannot show, because
    `ready` only ever lists what is unblocked *right now*.

    Use --json for machine-readable output in autonomous workflows.
    Use --use-cache to also check URL-based 'requires' against cached issue states.
    Use --pool to filter by work pool; default hides non-default pools (e.g. frontier).
    Use --pool all to see every pool; --pool frontier for frontier sessions only.
    Use --skip-claimed to pass over tasks claimed by a concurrent coordination session.

    Examples:

    \b
        gptodo next                       # top ready task (unchanged)
        gptodo next --limit 5             # next 5, in unblocking order
        gptodo next -n 5 --order unblock  # critical path first
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    stores = get_task_stores_or_usage_error()
    if stores:
        # GPTODO_TASKS_PATH: one queue over every store, named store:id, so
        # equal ids in two stores neither collide nor satisfy each other's deps.
        all_tasks, dep_dict = load_store_keyed_tasks(stores)
    else:
        all_tasks = load_tasks(tasks_dir)
    claimed = get_claimed_task_ids(repo_root) if skip_claimed else set()
    claims_unknown = claimed is None
    unknown = {"claims_unknown": True} if claims_unknown else {}
    if not all_tasks:
        if output_json:
            print("No tasks found", file=sys.stderr)
            print(
                json.dumps(
                    {"next_task": None, "alternatives": [], "error": "No tasks found", **unknown},
                    indent=2,
                )
            )
            return
        print_no_tasks(console, *([d for _, d in stores] if stores else [tasks_dir]))
        return

    # Create task lookup dictionary
    tasks_dict = {task.name: task for task in all_tasks}

    # Build a dependency-resolution dict that also includes archived tasks so that
    # tasks whose prerequisites were moved to tasks/archive/ are not falsely blocked.
    # Archived tasks are added first and live tasks overlaid on top: a live task with
    # the same name must win, matching `gptodo check`'s dependency_universe (which
    # lists live tasks first). Otherwise a stale archived copy would shadow the live
    # task's state and falsely unblock anything depending on that name.
    # Archived tasks are resolved on demand: parsing the whole archive eagerly
    # costs ~0.8s on a large task tree, while only a few names are referenced.
    if not stores:
        dep_dict = build_dependency_universe(tasks_dict, tasks_dir)

    # Load cache if requested
    issue_cache: Dict[str, Any] | None = None
    if use_cache:
        cache_path = get_cache_path(repo_root)
        issue_cache = load_cache(cache_path)

    # Filter for new or active tasks; include waiting tasks whose machine time-gate has expired
    workable_tasks = [task for task in all_tasks if is_selectable(task)]

    # Apply pool filter (default: general only; --pool all to see every pool)
    workable_tasks = [
        task
        for task in workable_tasks
        if task_matches_pool_filter(task, pool=pool_filter, exclude_pool=exclude_pool)
    ]

    if not workable_tasks:
        if output_json:
            print("No new or active tasks found", file=sys.stderr)
            print(
                json.dumps(
                    {
                        "next_task": None,
                        "alternatives": [],
                        "error": "No new or active tasks found",
                        **unknown,
                    },
                    indent=2,
                )
            )
            return
        console.print("[yellow]No new or active tasks found![/]")
        return

    if skip_claimed:
        if claimed:
            workable_tasks = [t for t in workable_tasks if not is_claimed(t, claimed)]
        if not workable_tasks:
            error = "No ready tasks found (all claimed by concurrent sessions)"
            if output_json:
                print(error, file=sys.stderr)
                print(json.dumps({"next_task": None, "alternatives": [], "error": error}, indent=2))
                return
            console.print(f"[yellow]{error}![/]")
            return

    # Filter for ready (unblocked) tasks
    ready_tasks = [task for task in workable_tasks if is_task_ready(task, dep_dict, issue_cache)]

    if not ready_tasks:
        if output_json:
            print("No ready tasks found", file=sys.stderr)
            print(
                json.dumps(
                    {
                        "next_task": None,
                        "alternatives": [],
                        "error": "No ready tasks found",
                        **({"claims_unknown": True} if claims_unknown else {}),
                    },
                    indent=2,
                )
            )
            return
        console.print("[yellow]No ready tasks found![/]")
        print_nothing_ready(console, workable_tasks, dep_dict, issue_cache)
        return

    # Compute unblocking power to use as a secondary sort key
    # Tasks that unblock more downstream work are preferred over equal-priority tasks
    nodes = build_dependency_graph(all_tasks)
    power = compute_unblocking_power(nodes)

    # Sort tasks. Default ("priority"): priority (high first), then unblocking
    # power (high first), then age (oldest first). "unblock" leads with power.
    # Gate: --order is ignored when limit == 1, preserving the byte-identical
    # contract for `next --json` and `next --json --limit 1` callers.
    if order == "unblock" and limit > 1:
        ready_tasks.sort(key=lambda t: (-power.get(t.name, 0), -t.priority_rank, t.created))
    else:
        ready_tasks.sort(key=lambda t: (-t.priority_rank, -power.get(t.name, 0), t.created))

    # Get the highest priority ready task
    next_task = ready_tasks[0]

    # Multi-task mode: simulate working the queue sequentially so tasks that are
    # only unblocked partway down the list still show up. In-memory only.
    steps: list[SequenceStep] = []
    note: str | None = None
    if limit > 1:
        steps = simulate_sequence(
            candidates=workable_tasks,
            tasks_dict=dep_dict,
            all_tasks=all_tasks,
            limit=limit,
            order=order,
            issue_cache=issue_cache,
        )
        note = shortfall_note(len(steps), limit)

    # JSON output for machine consumption
    if output_json:
        result: Dict[str, Any] = {
            "next_task": task_to_dict(next_task),
            "alternatives": [task_to_dict(t) for t in ready_tasks[1:4]],  # Top 3 alternatives
        }
        if limit > 1:
            # Extra keys only in multi-task mode, so `next --json` and
            # `next --json --limit 1` stay byte-identical for existing callers.
            result["order"] = order
            result["requested"] = limit
            result["reachable"] = len(steps)
            result["complete"] = note is None
            result["note"] = note
            result["sequence"] = [step.to_dict() for step in steps]
        if claims_unknown:
            result["claims_unknown"] = True
        print(json.dumps(result, indent=2))
        return

    if limit > 1:
        _render_next_sequence(console, steps, all_tasks, order, note)
        return

    # Show task using same format as show command
    console.print(
        f"\n[bold blue]🏃 Next Task:[/] (Priority: {_plain(next_task.priority or 'none')})"
    )
    # Call show command directly instead of using callback. In multi-store mode
    # the name is the synthetic ``store:id``, so read the task's own store
    # directory and pass the bare file name.
    if stores:
        show(next_task.path.stem, tasks_dir=next_task.path.parent)
    else:
        show(next_task.name)


def _render_next_sequence(
    console: Console,
    steps: list[SequenceStep],
    all_tasks: list[TaskInfo],
    order: str,
    note: str | None,
) -> None:
    """Render the simulated sequence, stating why each task is in it."""
    tasks_by_date = sorted(all_tasks, key=lambda t: t.created)
    name_to_enum_id = {task.name: i for i, task in enumerate(tasks_by_date, 1)}

    order_label = (
        "priority — what's next, then next"
        if order == "priority"
        else "unblock — critical path first"
    )
    plural = "task" if len(steps) == 1 else "tasks"
    console.print(
        f"\n[bold blue]🏃 Next {len(steps)} {plural}[/] [dim](order: {order_label})[/]",
        highlight=False,
    )

    table = Table()
    table.add_column("#", style="bold", justify="right", no_wrap=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Priority", style="yellow")
    # overflow="fold": task names must stay copy-pasteable into `gptodo show`,
    # so wrap them rather than truncating with an ellipsis.
    table.add_column("Task", style="white", overflow="fold")
    table.add_column("Why", style="green", overflow="fold")

    for step in steps:
        task = step.task
        # Escape task names: they come from filenames, which may legally contain
        # square brackets that rich would otherwise parse as markup.
        if step.unblocked_by is None:
            why = "[dim](already ready)[/]"
        else:
            blocker = markup_escape(step.unblocked_by)
            why = f"unblocked by #{step.unblocked_by_position} {blocker}"
        table.add_row(
            f"#{step.position}",
            str(name_to_enum_id.get(task.name, "?")),
            _plain(task.priority or "none"),
            markup_escape(task.name),
            why,
        )

    console.print(table)

    if note:
        # highlight=False: rich's number highlighter would otherwise splice ANSI
        # codes into "1 of 5", making the message hard to read and to grep.
        console.print(f"\n[yellow]⚠ {note}.[/]", highlight=False)

    console.print(
        "\n[dim]Simulated: each task is treated as done to reveal the next one. "
        "No task files were modified.[/]"
    )


# States ``gptodo stale --state open`` reports: everything that is not finished.
STALE_OPEN_STATES = (
    "draft",
    "backlog",
    "todo",
    "active",
    "waiting",
    "ready_for_review",
    "someday",
)


@cli.command("stale")
@click.option(
    "--days",
    default=30,
    type=int,
    help="Number of days without modification to consider stale (default: 30)",
)
@click.option(
    "--state",
    type=click.Choice([*STALE_OPEN_STATES, "open", "all"]),
    default="active",
    help=(
        "Filter by task state (default: active). 'open' = every state that is not "
        "finished; 'all' also includes done, cancelled and expired."
    ),
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.option(
    "--jsonl",
    "output_jsonl",
    is_flag=True,
    help="Output as JSONL (one task per line) - compact for LLM consumption",
)
@click.option(
    "--pool",
    "pool_filter",
    default=None,
    help="Only show tasks in this pool (e.g. 'frontier', 'general')",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
def stale(
    days: int,
    state: str,
    output_json: bool,
    output_jsonl: bool,
    pool_filter: str | None,
    exclude_pool: str | None,
):
    """List stale tasks that haven't been modified recently.

    Identifies tasks that may need review for completion, archival, or reassessment.
    By default shows active tasks not modified in 30+ days. A task's last change is
    the latest of its last git commit and ``modified`` field, and of the file mtime
    if the file has uncommitted edits, is untracked or is outside git.
    Only reports; never changes a task.

    Examples:
        gptodo stale                              # Active tasks unchanged for 30+ days
        gptodo stale --days 60                    # Active tasks unchanged for 60+ days
        gptodo stale --state open                 # Every task that is not finished
        gptodo stale --state all                  # All tasks regardless of state
        gptodo stale --state waiting              # Only waiting stale tasks
        gptodo stale --json                       # Machine-readable output
        gptodo stale --jsonl                      # One task per line (LLM-friendly)
        gptodo stale --exclude-pool frontier      # Skip frontier-pool tasks
    """
    console = Console()

    # Validate days parameter
    if days <= 0:
        if output_json:
            print(json.dumps({"error": "--days must be a positive integer"}, indent=2))
            raise SystemExit(1)
        console.print("[red]Error: --days must be a positive integer[/]")
        raise SystemExit(1)

    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Load all tasks
    all_tasks = load_tasks(tasks_dir)
    if not all_tasks:
        if output_json:
            print("No tasks found", file=sys.stderr)
            print(json.dumps({"stale_tasks": [], "count": 0}, indent=2))
            return
        if output_jsonl:
            print("No tasks found", file=sys.stderr)
            return  # Empty output for JSONL
        console.print("[yellow]No tasks found![/]")
        return

    from gptodo.archive import last_changes

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)

    # Filter by state
    if state == "all":
        state_filtered = all_tasks
    elif state == "open":
        state_filtered = [task for task in all_tasks if task.state in STALE_OPEN_STATES]
    else:
        state_filtered = [task for task in all_tasks if task.state == state]

    # Filter for stale tasks (no change of any kind since cutoff)
    changed = last_changes(state_filtered, tasks_dir, cutoff)
    stale_tasks = [task for task in state_filtered if task.name in changed]

    # Apply pool filter
    if pool_filter is not None or exclude_pool is not None:
        stale_tasks = [
            task
            for task in stale_tasks
            if task_matches_pool_filter(task, pool=pool_filter, exclude_pool=exclude_pool)
        ]

    if not stale_tasks:
        if output_json:
            print(
                f"No stale tasks found (threshold: {days} days, state: {state})",
                file=sys.stderr,
            )
            print(json.dumps({"stale_tasks": [], "count": 0, "days_threshold": days}, indent=2))
            return
        if output_jsonl:
            print(
                f"No stale tasks found (threshold: {days} days, state: {state})",
                file=sys.stderr,
            )
            return  # Empty output for JSONL when no tasks
        console.print(f"[green]No stale tasks found![/] (threshold: {days} days, state: {state})")
        return

    # Sort by modification date (oldest first)
    stale_tasks.sort(key=lambda t: changed[t.name])

    # JSONL output - one task per line (compact for LLM consumption)
    if output_jsonl:
        for task in stale_tasks:
            task_dict = task_to_dict(task)
            task_dict["days_since_modified"] = (now - changed[task.name]).days
            print(json.dumps(task_dict))
        return

    # JSON output for machine consumption
    if output_json:
        result = {
            "stale_tasks": [
                {
                    **task_to_dict(t),
                    "days_since_modified": (now - changed[t.name]).days,
                }
                for t in stale_tasks
            ],
            "count": len(stale_tasks),
            "days_threshold": days,
            "state_filter": state,
        }
        print(json.dumps(result, indent=2))
        return

    # Create table
    table = Table(
        title=f"[bold yellow]Stale Tasks[/] ({len(stale_tasks)} unchanged for {days}+ days)"
    )
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("State", style="blue")
    table.add_column("Days Stale", style="red", justify="right")
    table.add_column("Task", style="white")
    table.add_column("Progress", style="magenta")
    table.add_column("Priority", style="yellow")

    # Create stable enumerated ID mapping
    tasks_by_date = sorted(all_tasks, key=lambda t: t.created)
    name_to_enum_id = {task.name: i for i, task in enumerate(tasks_by_date, 1)}

    for task in stale_tasks:
        enum_id = name_to_enum_id[task.name]
        state_emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
        priority_emoji = STATE_EMOJIS.get(task.priority or "", "")
        days_stale = (now - changed[task.name]).days

        # Progress display
        if task.subtasks.total > 0:
            pct = int(task.subtasks.completed / task.subtasks.total * 100)
            progress_str = f"{pct}% ({task.subtasks.completed}/{task.subtasks.total})"
        else:
            progress_str = "-"

        table.add_row(
            str(enum_id),
            state_emoji,
            str(days_stale),
            task.name,
            progress_str,
            priority_emoji or _plain(task.priority or "-"),
        )

    console.print(table)
    console.print("\n[dim]Review these tasks for: completion, archival, or reassessment[/]")
    console.print("[dim]Run [bold]gptodo show <id>[/] to inspect a task's details[/]")


# =============================================================================
# Auto-expire (Gordon 2026-07-01)
#
# Reaps tasks that sat untouched in the queue for the whole window. The rules
# (which states, what counts as quiet, what is kept) live in `gptodo.expiry`.
#
# `expired` is a *soft-terminal* state: it can be revived via
# `gptodo edit --set state <backlog|todo>` without --force. `expired_from` and
# `expired_at` are receipts of the reaping, never read as a clock for the next one.
# =============================================================================


@cli.command("expire")
@click.option(
    "--days",
    default=EXPIRE_DEFAULT_DAYS,
    type=int,
    envvar="GPTODO_EXPIRE_DAYS",
    show_default=True,
    help=(
        "Auto-expire tasks that were not touched for this many days. "
        "Can also be set via GPTODO_EXPIRE_DAYS env var."
    ),
)
@click.option(
    "--state",
    "states",
    multiple=True,
    type=click.Choice(EXPIRE_ELIGIBLE_STATES),
    help=(
        "Restrict auto-expire to specific state(s). Repeatable. "
        f"Default: {', '.join(EXPIRE_DEFAULT_STATES)}."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show which tasks would expire without modifying files.",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Emit machine-readable JSON (stable contract for scripts).",
)
def expire(days: int, states: tuple[str, ...], dry_run: bool, output_json: bool):
    """Auto-expire long-quiet tasks to unclutter the queue.

    Finds tasks in backlog/todo that nobody touched for `--days` days and
    transitions them to `expired`. The clock is the latest of `created`, the
    last change (`modified` field, file mtime, last git commit) and a passed
    `wait:` date, in UTC. `expired_from` and `expired_at` are stamped in
    frontmatter, and revival is a one-liner:

        gptodo edit <task> --set state backlog

    Skipped by design:
      - Tasks in active/waiting/ready_for_review (live work).
      - Tasks in someday, unless you pass `--state someday`.
      - Tasks with `recur:` set (legitimately dormant between fires).
      - Tasks with a future `wait:` date (intentionally hidden).
      - Tasks with `priority: high` or `urgent`, or a `value:` other than internal.
      - Tasks that an unfinished task depends on, unless only in a circle.

    Examples:
        gptodo expire                       # 90d default, backlog and todo
        gptodo expire --days 60             # tighter window
        gptodo expire --state backlog       # only reap backlog
        gptodo expire --dry-run             # preview, don't modify
        gptodo expire --json                # machine-readable output
    """
    if days <= 0:
        msg = "--days must be a positive integer"
        if output_json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            console.print(f"[red]Error: {msg}[/]")
        raise SystemExit(1)

    eligible = list(states) if states else list(EXPIRE_DEFAULT_STATES)

    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    all_tasks = load_tasks(tasks_dir)
    if not all_tasks:
        if output_json:
            print(
                json.dumps(
                    {
                        "expired": [],
                        "count": 0,
                        "days_threshold": days,
                        "eligible_states": eligible,
                        "dry_run": dry_run,
                    },
                    indent=2,
                )
            )
        else:
            console.print("[yellow]No tasks found![/]")
        return

    now = expiry.utc_now()
    policy = expiry.ExpiryPolicy(tasks_dir, all_tasks, now - timedelta(days=days), eligible)
    quiet = {task.path: policy.quiet_since(task) for task in policy.candidates}
    candidates = sorted(policy.candidates, key=lambda t: quiet[t.path])

    expired_at_str = now.strftime("%Y-%m-%d")

    expired_records: List[Dict[str, Any]] = []
    written: List[TaskInfo] = []
    for task in candidates:
        # Fall back to the parsed value when `created` is missing or malformed.
        created = _to_utc(task.metadata.get("created") or "") or task.created.astimezone(
            timezone.utc
        )
        record = {
            "id": task.id,
            "path": str(task.path.relative_to(repo_root)),
            "from_state": task.state,
            "created": created.strftime("%Y-%m-%d"),
            "age_days": (now - created).days,
            "quiet_since": quiet[task.path].strftime("%Y-%m-%d"),
            "quiet_days": (now - quiet[task.path]).days,
        }
        if not dry_run:
            # Stamp frontmatter and rewrite the file. We intentionally do this
            # per-task rather than batching so a mid-run failure leaves the
            # already-updated files consistent.
            from gptodo.lifecycle import mutate_task, TransitionError
            from yaml import YAMLError

            def prepare(post):
                fresh_tasks = load_tasks(tasks_dir, single_file=task.path)
                if not fresh_tasks:
                    raise TransitionError("Task is no longer readable")
                fresh = fresh_tasks[0]
                if not policy.allows(fresh):
                    raise TransitionError("Task is no longer expirable")
                return [
                    ("set", "expired_from", fresh.state),
                    ("set", "expired_at", expired_at_str),
                    ("set", "state", "expired"),
                ]

            try:
                mutate_task(task.path, prepare=prepare, expected_state=task.state)
            except (TransitionError, FileNotFoundError, YAMLError):
                continue
            written.append(task)
        expired_records.append(record)

    if restored := expiry.restore_needed(tasks_dir, written):
        expired_records = [r for r in expired_records if r["id"] not in restored]

    if output_json:
        print(
            json.dumps(
                {
                    "expired": expired_records,
                    "count": len(expired_records),
                    "days_threshold": days,
                    "eligible_states": eligible,
                    "dry_run": dry_run,
                },
                indent=2,
            )
        )
        return

    if not expired_records:
        console.print(
            f"[green]No expirable tasks found[/] "
            f"(threshold: {days} days, states: {', '.join(eligible)})."
        )
        return

    verb = "Would expire" if dry_run else "Expired"
    console.print(
        f"\n[bold yellow]{verb} {len(expired_records)} task(s)[/] "
        f"(threshold: {days} days, states: {', '.join(eligible)}):\n"
    )

    table = Table(show_header=True, header_style="bold")
    table.add_column("Task", style="cyan")
    table.add_column("From", style="yellow")
    table.add_column("Quiet (days)", justify="right", style="red")
    table.add_column("Quiet since", style="dim")
    for rec in expired_records:
        table.add_row(
            rec["id"],
            rec["from_state"],
            str(rec["quiet_days"]),
            rec["quiet_since"],
        )
    console.print(table)

    if dry_run:
        console.print("\n[dim]Dry-run: no files modified. Re-run without --dry-run to apply.[/]")
    else:
        console.print(
            "\n[dim]Revive with: [bold]gptodo edit <task> --set state <backlog|todo>[/].[/]"
        )


@cli.command("archive")
@click.option(
    "--older-than",
    "--min-age-days",
    "older_than",
    default=None,
    type=int,
    envvar="GPTODO_ARCHIVE_DAYS",
    help=(
        "Archive tasks that became terminal at least this many days ago "
        "(UTC; default 7, or GPTODO_ARCHIVE_DAYS)."
    ),
)
@click.option(
    "--state",
    "states",
    multiple=True,
    type=click.Choice(["done", "cancelled", "expired"]),
    help="Restrict to these terminal state(s). Repeatable. Default: done, cancelled, expired.",
)
@click.option(
    "--limit",
    default=0,
    type=int,
    help="Move at most N tasks, oldest first (0 = no limit).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show which tasks would be archived without moving files.",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Emit machine-readable JSON (stable contract for scripts).",
)
@click.option(
    "--store",
    "store_name",
    default=None,
    help="With GPTODO_TASKS_PATH listing several stores: the store to archive in (required).",
)
def archive_cmd(
    older_than: int | None,
    states: tuple[str, ...],
    limit: int,
    dry_run: bool,
    output_json: bool,
    store_name: str | None,
):
    """Move old terminal tasks from tasks/ to tasks/archive/.

    Picks tasks in done/cancelled/expired whose terminal timestamp is older
    than --older-than days: `completed` (or `expired_at` for expired tasks),
    compared in UTC. Tasks without it use their last change (latest of the
    `modified` field, file mtime and last git commit), never `created`.

    Archived tasks still resolve as dependencies for check/ready/next/explain,
    and drop out of status/list. Uses `git mv` for tracked files; nothing is
    committed.

    Never moved:
      - non-terminal tasks, and tasks with `recur:`
      - a task listed in a non-terminal task's `spawned_tasks`, or named as
        its `parent`/`spawned_from`
      - a task that a task staying in tasks/ links to (it would be a broken link)
      - a task whose name already exists under tasks/archive/ (never overwritten)

    Relative links inside a moved file are rebased so they still resolve, and
    links in already-archived files that point at a moved task are repointed.

    Examples:
        gptodo archive --dry-run              # preview
        gptodo archive                        # move everything eligible
        gptodo archive --older-than 30 --state done --limit 100
        gptodo archive --json
    """
    from gptodo.archive import ARCHIVE_DEFAULT_DAYS, ARCHIVE_STATES, apply_archive, plan_archive

    # Archive moves files within one store. With several stores, name it rather
    # than silently sweeping only the first.
    stores = get_task_stores_or_usage_error()
    if store_name is None and stores and len(stores) > 1:
        raise click.UsageError("archive acts on one store; pass --store NAME")
    use_named_store(store_name)

    days = ARCHIVE_DEFAULT_DAYS if older_than is None else older_than
    error = None
    if days < 0:
        error = "--older-than must be zero or a positive integer"
    elif limit < 0:
        error = "--limit must be zero or a positive integer"
    if error:
        if output_json:
            print(json.dumps({"error": error}, indent=2))
        else:
            console.print(f"[red]Error: {error}[/]")
        raise SystemExit(1)

    selected_states = list(states) if states else list(ARCHIVE_STATES)
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    plan = plan_archive(
        tasks_dir, repo_root, older_than_days=days, states=selected_states, limit=limit
    )
    if not dry_run:
        apply_archive(plan, tasks_dir, repo_root=repo_root)

    records: List[Dict[str, Any]]
    if dry_run:
        records = [
            {
                "id": c.task.id,
                "state": c.task.state,
                "from": c.task.path.name,
                "to": f"archive/{c.task.path.name}",
                "age_days": round(c.age_days, 1),
                "age_source": c.age_source,
            }
            for c in plan.selected
        ]
    else:
        records = plan.moved

    if output_json:
        print(
            json.dumps(
                {
                    "archived": records,
                    "count": len(records),
                    "eligible": plan.total_eligible,
                    "skipped": plan.skipped,
                    "errors": plan.errors,
                    "relinked": plan.relinked,
                    "older_than_days": days,
                    "states": selected_states,
                    "limit": limit,
                    "dry_run": dry_run,
                },
                indent=2,
            )
        )
        if plan.errors:
            raise SystemExit(1)
        return

    scope = f"older than {days} days, states: {', '.join(selected_states)}"
    if records:
        verb = "Would archive" if dry_run else "Archived"
        console.print(f"\n[bold]{verb} {len(records)} task(s)[/] ({scope}):\n")
        table = Table(show_header=True, header_style="bold")
        table.add_column("Task", style="cyan")
        table.add_column("State", style="yellow")
        table.add_column("Age (days)", justify="right")
        table.add_column("Age from", style="dim")
        for rec in records:
            table.add_row(rec["id"], rec["state"], f"{rec['age_days']:.1f}", rec["age_source"])
        console.print(table)
    else:
        console.print(f"[green]Nothing to archive[/] ({scope}).")

    if limit and plan.total_eligible > len(records):
        console.print(f"[dim]{plan.total_eligible} eligible; --limit {limit} applied.[/]")
    if plan.skipped:
        console.print(f"\n[yellow]Kept in place ({len(plan.skipped)}):[/]")
        for item in plan.skipped:
            console.print(f"  • {markup_escape(item['id'])}: {markup_escape(item['reason'])}")
    if plan.relinked:
        console.print(
            f"\n[dim]Repointed links to moved tasks in {len(plan.relinked)} archived file(s).[/]"
        )
    if plan.errors:
        console.print(f"\n[red]Errors ({len(plan.errors)}):[/]")
        for item in plan.errors:
            console.print(f"  • {markup_escape(item['id'])}: {markup_escape(item['error'])}")
    if dry_run:
        console.print("\n[dim]Dry-run: no files moved. Re-run without --dry-run to apply.[/]")
    elif records:
        console.print(
            "\n[dim]Moves are staged where git tracked the file; nothing was committed.[/]"
        )
    if plan.errors:
        raise SystemExit(1)


def _tracked_issue_state(
    issue_info: Dict[str, str], use_cache: bool, cache: Dict[str, Any]
) -> str | None:
    """Return the state of one tracked issue or PR, or None when it is unknown."""
    # Fetch issue state (from cache or live API)
    issue_state = None
    source = issue_info.get("source", "github")

    if source == "github":
        if use_cache:
            # Try to find state in cache using URL format
            # Construct URL from parsed info
            issue_type = "issues"  # Default to issues
            cache_url = (
                f"https://github.com/{issue_info['repo']}/{issue_type}/{issue_info['number']}"
            )
            cached = cache.get(cache_url)

            # Also try pull request URL
            if not cached:
                cache_url = f"https://github.com/{issue_info['repo']}/pull/{issue_info['number']}"
                cached = cache.get(cache_url)

            if cached:
                issue_state = cached.get("state")

        if issue_state is None and not use_cache:
            # Fetch from GitHub API
            issue_state = fetch_github_issue_state(issue_info["repo"], issue_info["number"])

    elif source == "linear":
        identifier = issue_info.get("identifier", "")
        team = issue_info.get("team", "")

        if use_cache:
            # Try to find state in cache using Linear URL format
            cache_url = f"https://linear.app/{team}/issue/{identifier}"
            cached = cache.get(cache_url)
            if cached:
                # Linear states need normalization to OPEN/CLOSED
                raw_state = cached.get("state")
                if raw_state in ("CLOSED", "completed", "canceled", "done"):
                    issue_state = "CLOSED"
                elif raw_state:
                    issue_state = "OPEN"

        if issue_state is None and not use_cache:
            # Fetch from Linear API
            raw_state = fetch_linear_issue_state(identifier)
            if raw_state:
                # Normalize Linear states to OPEN/CLOSED
                if raw_state.lower() in ("completed", "canceled", "done"):
                    issue_state = "CLOSED"
                else:
                    issue_state = "OPEN"

    issue_state = issue_state.upper() if isinstance(issue_state, str) else None
    return issue_state if issue_state in ("OPEN", "CLOSED", "MERGED") else None


@cli.command("sync")
@click.option(
    "--update",
    is_flag=True,
    help="Update task states to match GitHub issue states",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.option(
    "--use-cache",
    "use_cache",
    is_flag=True,
    help="Use cached issue states instead of live API calls (run 'fetch' first)",
)
@click.option(
    "--light",
    is_flag=True,
    help="Light sync: poll notifications to invalidate stale cache, then sync",
)
@click.option(
    "--full",
    is_flag=True,
    help="Full sync: refresh all cached URLs regardless of age, then sync",
)
@click.option(
    "--changes-only",
    is_flag=True,
    help="Only show items where state changed from cached (detect stale queue entries)",
)
def sync(update, output_json, use_cache, light, full, changes_only):
    """Sync task states with linked GitHub issues.

    Finds tasks with tracking field in frontmatter and compares
    their state with the linked GitHub issue state.

    Sync modes (Phase 4 - bob#240):
    --light: Poll GitHub notifications, invalidate relevant caches, refresh
             affected URLs. Fast check for recent changes.
    --full:  Refresh ALL external URLs regardless of cache age. Slower but
             ensures complete cache freshness.

    Use --update to automatically update task states to match issue states.
    Use --json for machine-readable output.
    Use --use-cache to check cached states (faster, run 'fetch' first).

    GitHub state mapping:
    - An OPEN issue -> the task is not done
    - Every tracked issue closed, every tracked PR merged or closed -> the task is done
    """
    from .lib import extract_urls_from_notification, poll_github_notifications

    # Progress goes to stderr with --json, so stdout stays parseable.
    console = Console(stderr=output_json)
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"
    cache_path = get_cache_path(repo_root)

    # Handle light/full sync modes (Phase 4 - bob#240)
    if light and full:
        if output_json:
            print(json.dumps({"error": "Cannot use --light and --full together"}, indent=2))
        else:
            console.print("[red]Error: Cannot use --light and --full together[/]")
        sys.exit(1)

    if light:
        # Light sync: Poll notifications to invalidate stale cache entries
        console.print("[cyan]Light sync: Polling GitHub notifications...[/]")
        cache = load_cache(cache_path)

        notifications = poll_github_notifications()
        if notifications:
            urls_to_refresh: set[str] = set()
            for notif in notifications:
                urls = extract_urls_from_notification(notif)
                urls_to_refresh.update(urls)

            # Invalidate cache entries for URLs with notifications
            invalidated = 0
            for url in urls_to_refresh:
                if url in cache:
                    del cache[url]
                    invalidated += 1

            if invalidated > 0:
                console.print(f"[yellow]Invalidated {invalidated} cache entries[/]")
                cache = update_cache(cache_path, remove=urls_to_refresh)

            # Fetch fresh states for invalidated URLs
            if urls_to_refresh:
                console.print(f"[cyan]Refreshing {len(urls_to_refresh)} URLs...[/]")
                updates: dict[str, Any] = {}
                for url in urls_to_refresh:
                    state_info = fetch_url_state(url)
                    if state_info:
                        updates[url] = {
                            "state": state_info["state"],
                            "source": state_info.get("source", "unknown"),
                            "last_fetched": datetime.now(timezone.utc).isoformat(),
                            "updatedAt": state_info.get("updatedAt"),
                        }
                cache = update_cache(cache_path, updates)
        else:
            console.print("[dim]No new notifications found[/]")

        # Continue with sync using updated cache
        use_cache = True

    if full:
        # Full sync: Refresh ALL external URLs
        console.print("[cyan]Full sync: Refreshing all external URLs...[/]")
        all_tasks_for_scan = load_tasks(tasks_dir)

        all_urls: set[str] = set()
        for task in all_tasks_for_scan:
            task_urls = extract_external_urls(task)
            all_urls.update(task_urls)

        if all_urls:
            console.print(f"[cyan]Fetching {len(all_urls)} URLs...[/]")
            cache = load_cache(cache_path)

            fetched = 0
            updates = {}
            for url in sorted(all_urls):
                state_info = fetch_url_state(url)
                if state_info:
                    updates[url] = {
                        "state": state_info["state"],
                        "source": state_info.get("source", "unknown"),
                        "last_fetched": datetime.now(timezone.utc).isoformat(),
                        "updatedAt": state_info.get("updatedAt"),
                    }
                    fetched += 1

            cache = update_cache(cache_path, updates)
            console.print(f"[green]Refreshed {fetched} URLs[/]")

        # Continue with sync using refreshed cache
        use_cache = True

    # Load cache if requested (or if light/full already set it)
    cache_loaded = "cache" in dir() and cache  # Check if cache was already loaded
    if use_cache and not cache_loaded:
        cache = load_cache(cache_path)
        if not cache:
            console.print("[yellow]Warning: Cache is empty. Run 'gptodo fetch' first.[/]")
    elif not use_cache:
        cache = {}

    # Load all tasks
    all_tasks = load_tasks(tasks_dir)
    if not all_tasks:
        if output_json:
            print(
                json.dumps(
                    {"synced_tasks": [], "count": 0, "message": "No tasks found"},
                    indent=2,
                )
            )
            return
        console.print("[yellow]No tasks found![/]")
        return

    # Find tasks with tracking field
    tasks_with_tracking: list[tuple[TaskInfo, Any]] = []
    for task in all_tasks:
        tracking = task.metadata.get("tracking")
        if tracking:
            # Handle tracking as either list or string for compatibility
            tracking_urls = tracking if isinstance(tracking, list) else [tracking]
            for tracking_url in tracking_urls:
                tasks_with_tracking.append((task, tracking_url))

    if not tasks_with_tracking:
        if output_json:
            print(
                json.dumps(
                    {
                        "synced_tasks": [],
                        "count": 0,
                        "message": "No tasks with tracking field found",
                    },
                    indent=2,
                )
            )
            return
        console.print("[yellow]No tasks with tracking field found![/]")
        console.print(
            "\n[dim]Add tracking to frontmatter: tracking: 'https://github.com/owner/repo/issues/123'[/]"
        )
        return

    # Read every state first: a task follows all of its tracked issues together,
    # so none of them may be judged alone.
    states: Dict[str, str | None] = {}
    for _, tracking_ref in tasks_with_tracking:
        ref = str(tracking_ref)
        if ref not in states:
            info = parse_tracking_ref(ref)
            states[ref] = _tracked_issue_state(info, use_cache, cache) if info else None
    task_states: Dict[str, List[str | None]] = {}
    for task, tracking_ref in tasks_with_tracking:
        task_states.setdefault(task.name, []).append(states[str(tracking_ref)])

    # Check each task against GitHub
    results: List[Dict[str, Any]] = []
    updates_made: Dict[str, Dict[str, Any]] = {}  # one write per task, shown on each of its rows
    for task, tracking_ref in tasks_with_tracking:
        # Parse tracking reference (supports owner/repo#123 or full URL)
        issue_info = parse_tracking_ref(str(tracking_ref))
        if not issue_info:
            results.append(
                {
                    "task": task.name,
                    "tracking": tracking_ref,
                    "error": "Could not parse tracking reference",
                    "task_state": task.state,
                    "issue_state": None,
                    "in_sync": False,
                }
            )
            continue

        source = issue_info.get("source", "github")
        issue_state = states[str(tracking_ref)]

        if None in task_states[task.name]:
            source_name = "Linear" if source == "linear" else "GitHub"
            error_msg = (
                "Issue not in cache (run 'gptodo fetch' first)"
                if use_cache
                else f"Could not fetch issue state from {source_name}"
            )
            if issue_state is not None:
                error_msg = "Could not read every tracked issue state; task unchanged"
            results.append(
                {
                    "task": task.name,
                    "tracking": tracking_ref,
                    "error": error_msg,
                    "task_state": task.state,
                    "issue_state": issue_state,
                    "in_sync": False,
                }
            )
            continue

        # Finished when every tracked issue is closed; an unknown state is not closed.
        all_closed = all(state in ("CLOSED", "MERGED") for state in task_states[task.name])
        any_open = "OPEN" in task_states[task.name]

        # Determine expected task state based on the issue states
        expected_state = "done" if all_closed else (task.state or "active")
        if any_open and task.state == "done":
            expected_state = "todo"  # Reopened issue: work again, but nobody is on it yet
        if task.state == "cancelled":
            expected_state = "cancelled"  # External sync never revives cancellation.

        recurring_closed_issue = (
            all_closed
            and task.state == "waiting"
            and bool(task.metadata.get("recur"))
            and task.wait is not None
            and not task.metadata.get("waiting_for")
        )
        in_sync = recurring_closed_issue or task.state == expected_state

        # Check for new activity since waiting_since (Issue #241 feature)
        updated_at = None
        new_activity = False
        waiting_since = task.metadata.get("waiting_since")

        if source == "github":
            if use_cache:
                # Try to find updatedAt in cache using URL format
                # Construct URL from parsed info
                issue_type = "issues"  # Default to issues
                cache_url = (
                    f"https://github.com/{issue_info['repo']}/{issue_type}/{issue_info['number']}"
                )
                cached = cache.get(cache_url)  # Cache keyed by full URL
                if cached:
                    updated_at = cached.get("updatedAt")
            else:
                # Fetch details including updatedAt
                details = fetch_github_issue_details(issue_info["repo"], issue_info["number"])
                if details:
                    updated_at = details.get("updatedAt")

        # Check if there's new activity since waiting_since
        if waiting_since and updated_at:
            new_activity = has_new_activity(updated_at, waiting_since)

        result = {
            "task": task.name,
            "tracking": tracking_ref,
            "task_state": task.state,
            "issue_state": issue_state,
            "expected_state": expected_state,
            "in_sync": in_sync,
            "updated_at": updated_at,
            "waiting_since": str(waiting_since) if waiting_since else None,
            "new_activity": new_activity,
        }

        # Update task if requested and out of sync
        if update and not in_sync and task.name in updates_made:
            result.update(updates_made[task.name])
        elif update and not in_sync:
            from gptodo.lifecycle import mutate_task, TransitionError

            def prepare(post, all_closed=all_closed, any_open=any_open):
                fresh_state = normalize_state(post.metadata.get("state", "backlog"), warn=False)
                if fresh_state == "cancelled":
                    return []
                target = (
                    "done"
                    if all_closed
                    else ("todo" if any_open and fresh_state == "done" else fresh_state)
                )
                return [("set", "state", target)]

            try:
                mutation = mutate_task(task.path, prepare=prepare, intent="sync_reopen")
                outcome: Dict[str, Any] = {
                    "updated": mutation.written,
                    "new_state": mutation.effective_state,
                }
            except (TransitionError, OSError) as exc:
                outcome = {"error": f"Failed to update task file: {exc}"}
            updates_made[task.name] = outcome
            result.update(outcome)

        results.append(result)

    # Filter to changes only if requested
    if changes_only:
        results = [
            r for r in results if not r.get("in_sync", False) or r.get("new_activity", False)
        ]
        if not results:
            if output_json:
                print(
                    json.dumps(
                        {"synced_tasks": [], "count": 0, "message": "No state changes detected"},
                        indent=2,
                    )
                )
            else:
                console.print("[green]✓ No state changes detected - all tracked items in sync[/]")
            return

    # Output results
    if output_json:
        output = {
            "synced_tasks": results,
            "count": len(results),
            "in_sync": sum(1 for r in results if r.get("in_sync", False)),
            "out_of_sync": sum(1 for r in results if not r.get("in_sync", False)),
            "with_new_activity": sum(1 for r in results if r.get("new_activity", False)),
        }
        if update:
            output["updated"] = len({r["task"] for r in results if r.get("updated", False)})
        print(json.dumps(output, indent=2))
        return

    # Rich table output
    table = Table(
        title=f"[bold]Task-Issue Sync Status[/] ({len(results)} {'changed' if changes_only else 'tracked'})"
    )
    table.add_column("Task", style="cyan")
    table.add_column("Issue", style="blue")
    table.add_column("Task State", style="yellow")
    table.add_column("Issue State", style="green")
    table.add_column("Activity", style="magenta")
    table.add_column("Status", style="white")

    for result in results:
        if result.get("error"):
            status = f"[red]Error: {_plain(result['error'])}[/]"
        elif result.get("in_sync"):
            status = "[green]✓ In sync[/]"
        elif result.get("updated"):
            status = f"[blue]→ Updated to {result['new_state']}[/]"
        else:
            expected = _plain(result.get("expected_state", "unknown"))
            status = f"[yellow]⚠ Out of sync (expected: {expected})[/]"

        # Activity indicator - shows if there's new activity since waiting_since
        if result.get("new_activity"):
            activity = "[bold green]🔔 NEW[/]"
        elif result.get("waiting_since"):
            activity = f"[dim]since {_plain(result['waiting_since'])}[/]"
        else:
            activity = "[dim]—[/]"

        table.add_row(
            result["task"][:30],
            _plain(result.get("tracking", "")[:25]),
            _plain(result.get("task_state") or ""),
            result.get("issue_state", "N/A"),
            activity,
            status,
        )

    console.print(table)

    out_of_sync = sum(1 for r in results if not r.get("in_sync", False) and not r.get("error"))
    if out_of_sync > 0 and not update:
        console.print(f"\n[dim]Run with --update to sync {out_of_sync} out-of-sync tasks[/]")


#: How much finishing a task helps an open task that depends on it, by that task's
#: state: work under way first, then scheduled work, then the backlog. The states with 0
#: don't start just because a dependency is finished, so they are not counted as
#: unblocked or scored. Tasks whose work is done, also those in review, are not counted:
#: nothing is waiting for the dependency any more.
PLAN_STATE_WEIGHTS = {
    "active": 2.0,
    "todo": 1.5,
    "backlog": 1.0,
    "waiting": 0.0,
    "draft": 0.0,
    "someday": 0.0,
}


@cli.command()
@click.argument("task_id")
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
def plan(task_id: str, output_json: bool):
    """Show the impact of completing a task.

    Analyzes what tasks would be unblocked if the specified task is completed.
    Useful for prioritizing work based on impact.

    The TASK_ID can be the numeric ID or task name.

    Examples:
        gptodo plan 5                   # Impact analysis for task #5
        gptodo plan my-task-name        # By task name
        gptodo plan 5 --json            # Machine-readable output
    """
    console = Console()

    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Load all tasks
    all_tasks = load_tasks(tasks_dir)
    if not all_tasks:
        if output_json:
            print(json.dumps({"error": "No tasks found"}, indent=2))
            raise SystemExit(1)
        console.print("[red]No tasks found![/]")
        raise SystemExit(1)

    # Create stable enumerated ID mapping
    tasks_by_date = sorted(all_tasks, key=lambda t: t.created)
    name_to_enum_id = {task.name: i for i, task in enumerate(tasks_by_date, 1)}
    enum_id_to_task = {i: task for i, task in enumerate(tasks_by_date, 1)}

    # Resolve task_id to actual task
    task = None

    # Try as numeric ID first
    try:
        numeric_id = int(task_id)
        if numeric_id in enum_id_to_task:
            task = enum_id_to_task[numeric_id]
    except ValueError:
        pass

    # Try as task name
    if task is None:
        for t in all_tasks:
            if t.name == task_id or t.name == task_id.replace("-", "_"):
                task = t
                break

    if task is None:
        if output_json:
            print(json.dumps({"error": f"Task '{task_id}' not found"}, indent=2))
            raise SystemExit(1)
        console.print(f"[red]Task '{task_id}' not found![/]")
        raise SystemExit(1)

    # Find all tasks that depend on this task (reverse dependency lookup)
    dependent_tasks = []
    for t in all_tasks:
        if (
            task.name in t.requires
            and t.state
            not in (
                "ready_for_review",
                "done",
                "cancelled",
                "expired",
            )
            and PLAN_STATE_WEIGHTS.get(normalize_state(t.state or "", warn=False), 0) > 0
        ):
            dependent_tasks.append(t)

    # Calculate impact score
    # Scoring:
    # - Base: 1 point per dependent task
    # - Priority bonus: high=3, medium=2, low=1
    # - State bonus: PLAN_STATE_WEIGHTS
    impact_score = 0.0
    priority_weights = {"high": 3, "medium": 2, "low": 1}

    impact_details = []
    for dep_task in dependent_tasks:
        task_impact = 1.0  # Base score
        task_impact += priority_weights.get(dep_task.priority or "", 0)
        task_impact += PLAN_STATE_WEIGHTS.get(normalize_state(dep_task.state or "", warn=False), 0)
        impact_score += task_impact
        impact_details.append(
            {
                "task": dep_task.name,
                "state": dep_task.state or "unknown",
                "priority": dep_task.priority or "none",
                "impact_contribution": task_impact,
            }
        )

    # Check if this task has unmet dependencies itself
    unmet_dependencies = []
    for dep_name in task.requires:
        for t in all_tasks:
            if t.name == dep_name and t.state not in ["done", "cancelled"]:
                unmet_dependencies.append({"task": t.name, "state": t.state or "unknown"})
                break

    # JSON output
    if output_json:
        result = {
            "task": task.name,
            "task_id": name_to_enum_id[task.name],
            "state": task.state or "unknown",
            "priority": task.priority or "none",
            "impact_analysis": {
                "score": round(impact_score, 1),
                "would_unblock": len(dependent_tasks),
                "dependent_tasks": impact_details,
            },
            "blockers": {
                "has_unmet_dependencies": len(unmet_dependencies) > 0,
                "unmet_dependencies": unmet_dependencies,
            },
        }
        print(json.dumps(result, indent=2))
        return

    # Rich console output
    target_id = name_to_enum_id[task.name]
    state_emoji = STATE_EMOJIS.get(task.state or "untracked", "•")

    console.print(f"\n[bold cyan]Impact Analysis: {task.name}[/] (#{target_id})")
    console.print(f"State: {state_emoji} {_plain(task.state or 'unknown')}")
    console.print(f"Priority: {_plain(task.priority or 'none')}")

    # Show unmet dependencies (blockers for this task)
    if unmet_dependencies:
        console.print(f"\n[bold red]⚠ Blocked by {len(unmet_dependencies)} unmet dependencies:[/]")
        for dep in unmet_dependencies:
            dep_emoji = STATE_EMOJIS.get(dep["state"], "•")
            console.print(f"  - {dep_emoji} {_plain(dep['task'])} ({_plain(dep['state'])})")

    # Show what would be unblocked
    console.print(f"\n[bold green]Impact Score: {impact_score:.1f}[/]")

    if dependent_tasks:
        console.print(
            f"\n[bold]Completing this task would unblock {len(dependent_tasks)} task(s):[/]"
        )

        table = Table()
        table.add_column("Task", style="white")
        table.add_column("State", style="blue")
        table.add_column("Priority", style="yellow")
        table.add_column("Impact", style="green", justify="right")

        for detail in impact_details:
            task_emoji = STATE_EMOJIS.get(str(detail["state"]), "•")
            table.add_row(
                _plain(detail["task"]),
                f"{task_emoji} {_plain(detail['state'])}",
                _plain(detail["priority"]),
                f"+{detail['impact_contribution']:.1f}",
            )

        console.print(table)
    else:
        console.print("\n[dim]No active, todo or backlog task depends on this task.[/]")

    # Summary recommendation
    console.print()
    if impact_score >= 5:
        console.print(
            "[bold green]High impact![/] Completing this task will significantly unblock progress."
        )
    elif impact_score >= 2:
        console.print(
            "[yellow]Moderate impact.[/] Consider prioritizing if other high-impact tasks are blocked."
        )
    else:
        console.print("[dim]Low impact.[/] Few or no active, todo or backlog dependents.")


# ============================================================================
# Fetch Command - Cache external issue states
# ============================================================================


@cli.command("fetch")
@click.option(
    "--all",
    "fetch_all",
    is_flag=True,
    help="Refresh all URLs ignoring cache age",
)
@click.option(
    "--max-age",
    type=click.IntRange(min=0),
    default=3600,
    help="Max cache age in seconds before refetch (default: 3600, must be >= 0)",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.argument("urls", nargs=-1)
def fetch(fetch_all: bool, max_age: int, output_json: bool, urls: tuple[str, ...]):
    """Fetch and cache external issue/PR states.

    Retrieves state (open/closed) from GitHub URLs and caches locally.
    This enables fast state checks in sync/ready commands without API calls.

    By default, scans all tasks for external URLs in tracking, requires,
    and related fields. Pass explicit URLs to fetch specific items.

    Cache is stored in state/issue-cache.json.

    Examples:
        gptodo fetch                              # Fetch all external URLs from tasks
        gptodo fetch --all                        # Refresh all (ignore cache age)
        gptodo fetch https://github.com/o/r/issues/1  # Fetch specific URL
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    cache_path = get_cache_path(repo_root)
    cache = load_cache(cache_path)
    now = datetime.now(timezone.utc)

    # Collect URLs to fetch
    urls_to_fetch: Set[str] = set()

    if urls:
        # Explicit URLs provided
        urls_to_fetch.update(urls)
    else:
        # Scan tasks for external URLs
        tasks_dir = repo_root / "tasks"
        all_tasks = load_tasks(tasks_dir)

        for task in all_tasks:
            task_urls = extract_external_urls(task)
            urls_to_fetch.update(task_urls)

    if not urls_to_fetch:
        if output_json:
            print(json.dumps({"fetched": 0, "cached": 0, "results": []}, indent=2))
            return
        console.print("[yellow]No external URLs found in tasks.[/]")
        console.print("\n[dim]Add tracking, requires, or related URLs to task frontmatter.[/]")
        return

    # Filter by cache age if not --all
    if not fetch_all:
        fresh_urls = set()
        for url in urls_to_fetch:
            cached = cache.get(url)
            if cached:
                try:
                    cached_time = datetime.fromisoformat(
                        cached.get("last_fetched", "1970-01-01T00:00:00")
                    )
                    # Handle timezone-naive cached times by assuming UTC
                    if cached_time.tzinfo is None:
                        cached_time = cached_time.replace(tzinfo=timezone.utc)
                    age_seconds = (now - cached_time).total_seconds()
                    if age_seconds < max_age:
                        fresh_urls.add(url)
                except (ValueError, TypeError):
                    # Malformed cache entry - treat as stale
                    pass

        stale_urls = urls_to_fetch - fresh_urls
    else:
        stale_urls = urls_to_fetch
        fresh_urls = set()

    # Fetch stale URLs
    results = []
    fetched_count = 0
    error_count = 0
    updates: dict[str, Any] = {}

    for url in sorted(stale_urls):
        result = {"url": url}
        state_info = fetch_url_state(url)

        if state_info:
            updates[url] = {
                "state": state_info["state"],
                "source": state_info.get("source", "unknown"),
                "last_fetched": now.isoformat(),
                # Store updatedAt for activity tracking (Issue #241)
                "updatedAt": state_info.get("updatedAt"),
            }
            result["state"] = state_info["state"]
            result["source"] = state_info.get("source", "unknown")
            result["updatedAt"] = state_info.get("updatedAt") or ""
            result["status"] = "fetched"
            fetched_count += 1
        else:
            result["status"] = "error"
            result["error"] = "Could not fetch state"
            error_count += 1

        results.append(result)

    # Add cached results
    for url in sorted(fresh_urls):
        cached = cache.get(url, {})
        results.append(
            {
                "url": url,
                "state": cached.get("state"),
                "source": cached.get("source"),
                "status": "cached",
                "cached_at": cached.get("last_fetched"),
            }
        )

    if updates:
        cache = update_cache(cache_path, updates)

    # Output
    if output_json:
        output = {
            "fetched": fetched_count,
            "cached": len(fresh_urls),
            "errors": error_count,
            "total": len(urls_to_fetch),
            "cache_path": str(cache_path),
            "results": results,
        }
        print(json.dumps(output, indent=2))
        return

    # Rich table output
    table = Table(title=f"[bold]Issue State Cache[/] ({len(urls_to_fetch)} URLs)")
    table.add_column("URL", style="cyan", max_width=50)
    table.add_column("State", style="green")
    table.add_column("Source", style="blue")
    table.add_column("Status", style="yellow")

    for r in results:
        url_display = r["url"]
        if len(url_display) > 50:
            url_display = "..." + url_display[-47:]

        state = r.get("state", "N/A")
        state_style = "green" if state == "OPEN" else "dim" if state == "CLOSED" else ""
        source = r.get("source", "")

        if r["status"] == "fetched":
            status = "[green]✓ Fetched[/]"
        elif r["status"] == "cached":
            status = "[dim]⏸ Cached[/]"
        else:
            status = f"[red]✗ {r.get('error', 'Error')}[/]"

        table.add_row(
            url_display,
            f"[{state_style}]{state}[/]" if state_style else state,
            source,
            status,
        )

    console.print(table)

    # Summary
    console.print(
        f"\n[bold]Summary:[/] {fetched_count} fetched, {len(fresh_urls)} cached, {error_count} errors"
    )
    if fetched_count > 0:
        console.print(f"[dim]Cache saved to: {cache_path}[/]")


# =============================================================================
# Import Command - Import tasks from GitHub/Linear
# =============================================================================


@cli.command("import")
@click.option(
    "--source",
    type=click.Choice(["github", "linear"]),
    required=True,
    help="Source to import from (github or linear)",
)
@click.option(
    "--repo",
    help="GitHub repository in owner/repo format (required for github source)",
)
@click.option(
    "--team",
    help="Linear team key (required for linear source)",
)
@click.option(
    "--state",
    type=click.Choice(["open", "closed", "all"]),
    default="open",
    help="Filter by issue state",
)
@click.option(
    "--label",
    multiple=True,
    help="Filter by label (GitHub only, can be used multiple times)",
)
@click.option(
    "--assignee",
    help="Filter by assignee (GitHub only, username or 'me')",
)
@click.option(
    "--limit",
    default=20,
    type=click.IntRange(min=1, max=100),
    help="Maximum number of issues to import (1-100)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be imported without creating files",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Output as JSON for machine consumption",
)
@click.option(
    "--store",
    "store_name",
    default=None,
    help="With GPTODO_TASKS_PATH: the store to import into (default: the first).",
)
def import_issues(
    source: str,
    repo: str | None,
    team: str | None,
    state: str,
    label: tuple,
    assignee: str | None,
    limit: int,
    dry_run: bool,
    output_json: bool,
    store_name: str | None,
):
    """Import issues from GitHub or Linear as placeholder tasks.

    Creates minimal task files with tracking frontmatter linking back
    to the source. Existing tasks with matching tracking URLs are skipped
    to avoid duplicates.

    \b
    Examples:
        # Import open issues from a GitHub repo
        gptodo import --source github --repo gptme/gptme --state open

    \b
        # Import issues with specific labels
        gptodo import --source github --repo gptme/gptme --label bug

    \b
        # Import from Linear (requires LINEAR_API_KEY)
        gptodo import --source linear --team ENG
    """
    # Capture the read overlay before routing writes to one store.
    stores = get_task_stores_or_usage_error()
    use_named_store(store_name)
    console = Console(stderr=output_json)
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Validate source-specific options
    missing = {"github": not repo and "--repo", "linear": not team and "--team"}[source]
    if missing:
        message = f"{missing} is required for {source} source"
        if output_json:
            print(json.dumps({"imported": [], "count": 0, "error": message}))
        else:
            console.print(f"[red]Error: {message}[/]")
        sys.exit(1)

    # Warn about ignored options
    if source == "linear" and (label or assignee):
        console.print("[yellow]Warning: --label and --assignee are not supported for Linear[/]")

    # Ensure tasks directory exists
    tasks_dir.mkdir(parents=True, exist_ok=True)

    # Check every configured store for duplicates, matching status --github.
    existing_tracking = tracked_issue_keys(
        [directory for _, directory in stores] if stores is not None else [tasks_dir]
    )

    # Fetch issues based on source
    fetch_errors: list[str] = []
    if source == "github":
        assert repo is not None  # Validated above
        issues = fetch_github_issues(
            repo, state, list(label), assignee, limit, errors_out=fetch_errors
        )
    else:  # linear
        assert team is not None  # Validated above
        issues = fetch_linear_issues(team, state, limit, errors_out=fetch_errors)

    if fetch_errors:
        message = "; ".join(fetch_errors)
        if output_json:
            print(json.dumps({"imported": [], "count": 0, "error": message}))
            sys.exit(1)
        raise click.ClickException(message)
    if not issues:
        if output_json:
            print(json.dumps({"imported": [], "count": 0, "message": "No issues found"}))
            return
        console.print("[yellow]No issues found matching criteria[/]")
        return

    # Process issues
    imported = []
    skipped = []
    for issue in issues:
        tracking_ref = issue["tracking_ref"]

        # Check for duplicates
        if tracking_key(tracking_ref) in existing_tracking:
            skipped.append(
                {
                    "title": issue["title"],
                    "tracking_ref": tracking_ref,
                    "reason": "Already exists in tasks",
                }
            )
            continue

        # Generate task filename
        task_filename = generate_task_filename(issue["title"], issue["number"], source)
        task_path = tasks_dir / task_filename

        # Skip if file already exists
        if task_path.exists():
            skipped.append(
                {
                    "title": issue["title"],
                    "tracking_ref": tracking_ref,
                    "reason": f"File {task_filename} already exists",
                }
            )
            continue

        # Map priority from labels
        priority = map_priority_from_labels(issue.get("labels", []))

        # Generate task content
        task_content = generate_task_content(issue, source, priority)

        if dry_run:
            imported.append(
                {
                    "title": issue["title"],
                    "tracking_ref": tracking_ref,
                    "filename": task_filename,
                    "dry_run": True,
                }
            )
        else:
            # Create the task file
            try:
                task_path.write_text(task_content, encoding="utf-8")
                imported.append(
                    {
                        "title": issue["title"],
                        "tracking_ref": tracking_ref,
                        "filename": task_filename,
                        "created": True,
                    }
                )
            except Exception as e:
                skipped.append(
                    {
                        "title": issue["title"],
                        "tracking_ref": tracking_ref,
                        "reason": f"Failed to create file: {e}",
                    }
                )

    # Output results
    if output_json:
        result = {
            "imported": imported,
            "skipped": skipped,
            "count": len(imported),
            "skipped_count": len(skipped),
        }
        if dry_run:
            result["dry_run"] = True
        print(json.dumps(result, indent=2))
        return

    # Rich output
    if dry_run:
        console.print("[bold yellow]DRY RUN[/] - No files created\n")

    if imported:
        table = Table(
            title=f"[bold]{'Would Import' if dry_run else 'Imported'} ({len(imported)} issues)[/]"
        )
        table.add_column("Title", style="cyan", max_width=50)
        table.add_column("Tracking", style="blue")
        table.add_column("Filename", style="green")

        for item in imported:
            table.add_row(
                item["title"][:50],
                item["tracking_ref"],
                item["filename"],
            )
        console.print(table)

    if skipped:
        console.print(f"\n[yellow]Skipped {len(skipped)} issues:[/]")
        for item in skipped:
            console.print(f"  - {item['title'][:40]}: {item['reason']}")

    if not dry_run and imported:
        console.print(f"\n[green]✓ Created {len(imported)} task files in {tasks_dir}[/]")
        console.print("[dim]Run 'gptodo sync' to keep states synchronized[/]")


# =============================================================================
# Add Command
# =============================================================================


@cli.command("add")
@click.argument("title")
@click.option(
    "--priority",
    type=click.Choice(["low", "medium", "high"]),
    default="medium",
    help="Task priority",
)
@click.option(
    "--tags",
    help="Comma-separated tags",
)
@click.option(
    "--assigned-to",
    default=None,
    help="Who the task is assigned to (default: GPTODO_AGENT_NAME, then [agent].name from gptme.toml, else 'agent')",
)
@click.option(
    "--state",
    type=click.Choice(
        [
            "backlog",
            "todo",
            "active",
            "ready_for_review",
            "waiting",
            "draft",
            "someday",
            "done",
            "cancelled",
            # Deprecated aliases (backward compatibility)
            "new",
            "paused",
        ]
    ),
    default="backlog",
    help="Initial task state",
)
@click.option(
    "--type",
    "task_type",
    type=click.Choice(["action", "project"]),
    default="action",
    help="Task type (action=single-step, project=multi-step)",
)
@click.option(
    "--next-action",
    default=None,
    help="The concrete next step (not for done or cancelled tasks)",
)
@click.option(
    "--waiting-for",
    default=None,
    help="What/who blocks the task (required with --state waiting)",
)
@click.option(
    "--wait",
    "wait_value",
    default=None,
    help="Hide the task from the queue until this date (YYYY-MM-DD or YYYY-MM-DDTHH:MM).",
)
@click.option(
    "--probe",
    default=None,
    help="Shell command that succeeds once the wait is over (only with --state waiting)",
)
@click.option(
    "--body-stdin",
    is_flag=True,
    help="Read the complete body from stdin until EOF (including slow producers).",
)
@click.option(
    "--allow-frontmatter-body",
    is_flag=True,
    help="Store a body that opens with a '---' block of task metadata keys as plain text "
    "instead of refusing it.",
)
@click.option(
    "--store",
    "store_name",
    default=None,
    help="With GPTODO_TASKS_PATH: the store to create the task in (default: the first). "
    "The printed id is then store:id.",
)
def add(
    title: str,
    priority: str,
    tags: str | None,
    assigned_to: str | None,
    state: str,
    task_type: str,
    next_action: str | None,
    waiting_for: str | None,
    wait_value: str | None,
    probe: str | None,
    body_stdin: bool,
    allow_frontmatter_body: bool,
    store_name: str | None,
):
    """Create a new task from title and optional stdin body.

    The task filename is generated from the title by converting to lowercase
    and replacing non-alphanumeric characters with hyphens.

    Piped stdin is detected with a short deadline. An idle, empty pipe is
    treated as no body; an incomplete body fails without creating a task.
    Use --body-stdin to wait until EOF for delayed or slow producers.

    Prints the task ID to stdout and the creation confirmation to stderr,
    so stdout can be captured directly for a subsequent edit or claim.

    Examples:
        # Simple task
        gptodo add "Fix the login bug"

        # With options
        gptodo add --priority high --tags infra,context "Improve context loading"

        # Ready to pick up, with its first step
        gptodo add --state todo --next-action "Reproduce it on v2" "Fix the crash"

        # Hidden from the queue until a date
        gptodo add --wait 2026-12-01 "Re-check after earnings"

        # Waiting on an event a command can check
        gptodo add --state waiting --waiting-for "live_event: v2 is out" \
            --probe "gh release view v2" "Test on v2"

        # With body from stdin
        echo "Detailed description here" | gptodo add "Task with body"

        # Multi-line body
        gptodo add "Complex task" << 'EOF'
        ## Subtasks
        - [ ] First step
        - [ ] Second step
        EOF
    """
    import re

    from gptodo.lifecycle import probe_releases_wait

    title = title.strip()
    if not title:
        raise click.UsageError("TITLE must not be empty (is a variable unset?)")

    store = use_named_store(store_name)

    # Initial-state contract: write the canonical state (aliases normalized),
    # and give a task born waiting or terminal the same metadata an edit into
    # that state would record. Creation is a newly observed event, so a
    # terminal task is stamped `completed` now; imported history uses `import`.
    state = normalize_state(state, warn=False)
    if state == "waiting" and not (waiting_for and waiting_for.strip()):
        raise click.UsageError("--state waiting requires --waiting-for")
    if waiting_for is not None and state != "waiting":
        raise click.UsageError("--waiting-for is only valid with --state waiting")
    probe = probe.strip() if probe else None
    if probe and state != "waiting":
        raise click.UsageError("--probe is only valid with --state waiting")
    if next_action is not None:
        next_action = next_action.strip()
        if not next_action:
            raise click.UsageError("--next-action must not be empty")
        if state in ("done", "cancelled"):
            raise click.UsageError(f"--next-action is not valid with --state {state}")

    wait_iso: str | None = None
    if wait_value is not None:
        if state == "ready_for_review":
            raise click.UsageError(
                "--wait cannot be used with --state ready_for_review: "
                "review tasks bypass wait gates. Use --state todo to defer the task."
            )
        from gptodo.utils import parse_wait

        raw_wait = wait_value.strip()
        # The legacy metadata reader truncates date-only strings to ten
        # characters. CLI input must not silently lose a suffix or time.
        parsed_wait = (
            parse_wait(raw_wait)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ].+)?", raw_wait)
            else None
        )
        if parsed_wait is None:
            raise click.UsageError("Invalid --wait format. Use YYYY-MM-DD or YYYY-MM-DDTHH:MM")
        wait_iso = parsed_wait.isoformat()

    console = Console(stderr=True)
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"
    assigned_to = _resolve_agent_name(caller_repo_root(repo_root), assigned_to)

    # Ensure tasks directory exists
    tasks_dir.mkdir(parents=True, exist_ok=True)

    # Generate slug from title. A title with no ASCII alphanumerics would give
    # an empty slug (hidden ".md" file, or an id starting with "-" that the CLI
    # parses as an option), so fall back to a stable base.
    slug = title_slug(title) or "task"

    # Build frontmatter
    now = datetime.now(timezone.utc)
    frontmatter_data: dict[str, str | list[str]] = {
        "state": state,
        "created": now.isoformat(),
        "priority": priority,
        "task_type": task_type,
        "assigned_to": assigned_to,
    }

    if tags:
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        if tag_list:
            frontmatter_data["tags"] = tag_list

    body = sys.stdin.read().strip() if body_stdin else _read_piped_body(sys.stdin)
    # The body goes below gptodo's own frontmatter, so keys in a leading `---`
    # block are inert text, not metadata (e.g. a piped `wait:` is silently
    # ignored and the task shows as ready immediately). Refuse when the block
    # carries keys gptodo acts on, before any file is written.
    inert_keys = sorted(set(_frontmatter_block_keys(body) or ()) & KNOWN_FRONTMATTER_FIELDS)
    if inert_keys and not allow_frontmatter_body:
        raise click.UsageError(
            "body starts with a '---' block holding task metadata "
            f"({', '.join(inert_keys)}); it would be stored as inert body text. "
            "Pass these as flags (--state, --wait, --priority, --tags, "
            "--next-action, --waiting-for, --assigned-to), set them afterwards with "
            "`gptodo edit --set`, or pass --allow-frontmatter-body to keep the "
            "block as text."
        )
    if _body_looks_like_frontmatter(body):
        click.echo(
            "Warning: body starts with a '---' key block; it is stored as body text, "
            "not frontmatter. Use flags (e.g. --wait, --state) or `gptodo edit --set`.",
            err=True,
        )

    # Build file content
    lines = ["---"]
    lines.append(f"state: {frontmatter_data['state']}")
    lines.append(f"created: {frontmatter_data['created']}")
    lines.append(f"priority: {frontmatter_data['priority']}")
    lines.append(f"task_type: {frontmatter_data['task_type']}")
    assigned_yaml = frontmatter_data["assigned_to"]
    # Quote only when the plain scalar would not load back as the same string
    # ("x: y", "#ops", "yes", "[team]"); plain ids stay unquoted.
    try:
        plain_ok = yaml.safe_load(f"v: {assigned_yaml}") == {"v": assigned_yaml}
    except yaml.YAMLError:
        plain_ok = False
    if not plain_ok:
        # Not json.dumps: it writes non-BMP characters as surrogate pairs,
        # which YAML loads back as two lone surrogates.
        assigned_yaml = yaml.safe_dump(
            assigned_yaml, default_style='"', allow_unicode=True, width=sys.maxsize
        ).rstrip("\n")
    lines.append(f"assigned_to: {assigned_yaml}")
    if "tags" in frontmatter_data:
        lines.append(f"tags: {yaml_inline(frontmatter_data['tags'])}")
    if next_action:
        lines.append(f"next_action: {yaml_inline(next_action)}")
    stamp = now.isoformat()
    if state == "waiting":
        lines.append(f"waiting_for: {yaml_inline(waiting_for.strip() if waiting_for else '')}")
        lines.append(f"waiting_since: {stamp}")
        lines.append(f"first_waiting_since: {stamp}")
        lines.append("waiting_spell_count: 1")
        if probe:
            lines.append(f"probe: {yaml_inline(probe)}")
            if probe_releases_wait({"waiting_for": waiting_for, "probe": probe}):
                lines.append("wait_kind: machine")
    elif state in ("done", "cancelled"):
        lines.append(f"completed: {stamp}")
    if wait_iso is not None:
        lines.append(f"wait: {wait_iso}")
    lines.append("---")
    lines.append("")
    lines.append(f"# {title}")
    lines.append("")

    if body:
        lines.append(body)
        lines.append("")

    content = "\n".join(lines)

    # Write file without ever overwriting an existing task. Repeated adds of
    # one title within a second share the timestamp suffix, so count past it
    # and claim each candidate name atomically with exclusive-create.
    timestamp = datetime.now().strftime("%H%M%S")
    attempt = 0
    while True:
        if attempt == 0:
            stem = slug
        elif attempt == 1:
            stem = f"{slug}-{timestamp}"
        else:
            stem = f"{slug}-{timestamp}-{attempt}"
        filepath = tasks_dir / f"{stem}.md"
        try:
            with filepath.open("x", encoding="utf-8") as f:
                f.write(content)
            break
        except FileExistsError:
            attempt += 1

    console.print(f"[green]✓ Created task:[/] {filepath}")
    print(f"{store}:{filepath.stem}" if store else filepath.stem)
    if state == "waiting":
        _print_park_self_check(filepath.stem)


def _frontmatter_block_keys(body: str) -> list[str] | None:
    """Top-level keys in a leading ``---`` block, or None if no closed block."""
    import yaml

    lines = body.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    keys: list[str] = []
    for index, line in enumerate(lines[1:], start=1):
        # Indented markers can be content inside YAML block scalars.
        if line.rstrip() == "---":
            try:
                metadata = yaml.safe_load("\n".join(lines[1:index]))
            except (yaml.YAMLError, ValueError):
                # Malformed YAML (including invalid dates) must not hide an
                # otherwise recognizable inert metadata key.
                return keys
            if isinstance(metadata, dict):
                return [key for key in metadata if isinstance(key, str)]
            return keys
        # Keep the heuristic as a fallback for malformed blocks.
        m = re.match(r"^([A-Za-z_][\w-]*):", line)
        if m:
            keys.append(m.group(1))
    return None


def _body_looks_like_frontmatter(body: str) -> bool:
    """True when a body opens with a delimited block containing a ``key:`` line."""
    return bool(_frontmatter_block_keys(body))


def _read_piped_body(stream: Any, timeout: float = 0.5) -> str:
    """Return a piped stdin body, or "" when nothing is waiting to be read.

    A non-tty stdin is not proof that a body was piped: harness tool pipes
    and systemd units hand every child a pipe that never reaches EOF, and a
    bare ``sys.stdin.read()`` then blocks forever. Check fd readiness before
    starting a daemon reader: no data within ``timeout`` means "no body".
    Once ready, the reader requires EOF before the idle/cap deadline or raises
    instead of returning a partial body. If readiness checks are unsupported,
    an unfinished read also raises rather than guessing that stdin is empty. Streams
    without a file descriptor (test runners) fall back to a plain read, which
    is finite there.
    """
    if stream is None or stream.isatty():
        return ""
    try:
        fd = stream.fileno()
    except (OSError, ValueError, AttributeError):
        data = stream.read()
        if isinstance(data, bytes):
            data = data.decode(errors="replace")
        return str(data).strip()
    return _read_fd_bounded(fd, timeout)


def _read_fd_bounded(fd: int, timeout: float, idle: float = 0.2, cap: float = 5.0) -> str:
    """Read ``fd`` until EOF, an idle gap, or ``cap`` seconds.

    Reads the raw fd rather than the stream so a reader still blocked at a
    deadline cannot hold the stream's buffer lock (``close()`` would then wait
    on it forever). Returns "" when nothing arrives within ``timeout``.
    """
    import select
    import threading
    import time

    # Check readiness BEFORE starting the reader: after os.read consumes a
    # byte, select cannot see it while the thread waits to publish it.
    try:
        readable, _, _ = select.select([fd], [], [], timeout)
    except (OSError, ValueError):
        # Windows select accepts sockets only. Keep the bounded reader for
        # finite input, but never infer an empty body from unpublished state.
        pass
    else:
        if not readable:
            return ""

    chunks: list[bytes] = []
    done = threading.Event()
    last = time.monotonic()
    errors: list[OSError] = []
    lock = threading.Lock()

    def _read() -> None:
        nonlocal last
        try:
            while chunk := os.read(fd, 65536):
                with lock:
                    chunks.append(chunk)
                    last = time.monotonic()
        except OSError as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    start = time.monotonic()
    while True:
        thread.join(0.02)
        with lock:
            if done.is_set():
                break
            idle_for = time.monotonic() - last
        elapsed = time.monotonic() - start
        if elapsed >= cap:
            break
        if elapsed >= timeout and idle_for >= idle:
            break
    with lock:
        if errors:
            raise click.ClickException(f"Could not read stdin: {errors[0]}")
        if not done.is_set():
            raise click.ClickException(
                "Stdin body did not reach EOF; no task was created. "
                "Use --body-stdin to wait for the complete body, or "
                "redirect stdin from an empty file if no body is intended."
            )
        return b"".join(chunks).decode(errors="replace").strip()


# =============================================================================
# Sub-Agent Commands (Issue #255: Multi-Agent Collaboration)
#


def _execute_task_agent(
    task_id: str,
    prompt: str | None,
    agent_type: str,
    backend: str,
    background: bool,
    model: str | None,
    timeout: int,
    max_concurrent: int = 4,
    system_prompt_file: str | None = None,
    coordination: bool = False,
    coordination_db: str | None = None,
    resolve_stores: bool = False,
) -> bool:
    """Shared logic for run and spawn commands.

    Returns True when the agent spawned/completed successfully, False when
    the spawn was refused or the session ended in failed/auth_failed.
    The sequential ``gptodo loop`` uses this to count failures instead of
    treating a normal return as success.
    """
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"
    # Resolve the task without repointing the caller's workspace or session registry.
    store = None
    # run/spawn opt in; loop has already selected a repository-local task.
    if resolve_stores and (stores := get_task_stores_or_usage_error()):
        try:
            (store, tasks_dir), (task_id,) = route_task_ids([task_id], stores)
        except ValueError as e:
            raise click.UsageError(str(e)) from e
        # The routed id is a task name; bare digits below would be read as a row.
        if task_id.isdigit():
            task_id += ".md"

    # Check concurrency limit for background spawns
    if background and max_concurrent > 0:
        from .subagent import check_session, list_sessions

        running = list_sessions(repo_root, status="running")
        # Reconcile with actual tmux state
        actually_running = []
        for s in running:
            checked = check_session(s.session_id, repo_root)
            if checked and checked.status == "running":
                actually_running.append(checked)

        if len(actually_running) >= max_concurrent:
            console.print(f"[yellow]⚠ Max concurrent agents ({max_concurrent}) reached[/]")
            for s in actually_running:
                console.print(f"  • {s.session_id[:8]} — {s.task_id}")
            console.print(
                "\nWait for agents to finish, or kill one with: [cyan]gptodo kill <session-id>[/]"
            )
            return False

    # Find the task
    tasks = load_tasks(tasks_dir)
    task = None

    if task_id.isdigit():
        tasks.sort(key=lambda t: t.created)
        idx = int(task_id) - 1
        if 0 <= idx < len(tasks):
            task = tasks[idx]
    else:
        task_name = task_id[:-3] if task_id.endswith(".md") else task_id
        matching = [t for t in tasks if t.name == task_name]
        if matching:
            task = matching[0]

    if not task:
        console.print(f"[red]Error: Task '{task_id}' not found[/]")
        return False

    # Build prompt from task if not provided
    if not prompt:
        post = frontmatter.load(task.path)
        prompt = f"""Work on this task:

# {task.name}

{post.content}

Focus on making progress on this task. When done, summarize what you accomplished."""

    action = "Spawning" if background else "Running"
    console.print(f"[cyan]{action} {agent_type} agent for task:[/] {task.name}")
    console.print(f"  Backend: {backend}")
    if model:
        console.print(f"  Model: {model}")
    if timeout > 0:
        console.print(f"  Timeout: {timeout}s ({timeout // 60}min)")
    if system_prompt_file:
        console.print(f"  System prompt: {system_prompt_file}")
    if coordination or coordination_db:
        console.print("  Coordination: enabled")
        if coordination_db:
            console.print(f"  Coordination DB: {coordination_db}")
    if background:
        console.print(f"  Background: {background}")

    from typing import Literal, cast

    try:
        session = spawn_agent(
            task_id=f"{store}:{task.name}" if store else task.name,
            prompt=prompt,
            agent_type=cast(Literal["general", "explore", "plan", "execute"], agent_type),
            backend=cast(Literal["gptme", "claude"], backend),
            background=background,
            workspace=repo_root,
            timeout=timeout,
            model=model,
            system_prompt_file=system_prompt_file,
            coordination=coordination or bool(coordination_db),
            coordination_db=coordination_db,
        )
    except CoordinationUnavailable as e:
        console.print(f"[red]✗[/] {markup_escape(str(e))}", soft_wrap=True)
        return False

    if session.status in ("failed", "auth_failed"):
        console.print(f"[red]✗ Failed to {action.lower()} agent:[/] {session.error}")
        return False

    console.print(
        f"[green]✓ Agent {'spawned' if background else 'completed'}:[/] {session.session_id}"
    )

    if background:
        console.print(f"  tmux session: {session.tmux_session}")
        console.print(f"Monitor with: [cyan]gptodo output {session.session_id}[/]")
        console.print(f"Kill with: [cyan]gptodo kill {session.session_id}[/]")
    else:
        console.print(f"  Status: {session.status}")
        if session.error:
            console.print(f"  Error: {session.error}")
    return True


@cli.command("run")
@click.argument("task_id")
@click.option(
    "--prompt",
    "-p",
    type=str,
    help="Custom prompt for the agent (default: derived from task)",
)
@click.option(
    "--type",
    "agent_type",
    type=click.Choice(["general", "explore", "plan", "execute"]),
    default="general",
    help="Type of agent behavior. plan/explore are read-only: enforced with "
    "Claude plan mode on --backend claude, instruction-only on gptme.",
)
@click.option(
    "--backend",
    type=click.Choice(["gptme", "claude"]),
    default="gptme",
    help="Which backend to use",
)
@click.option(
    "--model",
    "-m",
    type=str,
    default=None,
    help="Model to use (e.g. openrouter/moonshotai/kimi-k2.5)",
)
@click.option(
    "--timeout",
    type=int,
    default=600,
    help="Timeout in seconds",
)
@click.option(
    "--system-prompt-file",
    type=click.Path(exists=True),
    default=None,
    help="Path to file with additional system prompt (claude backend only)",
)
@click.option(
    "--coordination",
    is_flag=True,
    help="Enable inter-agent coordination (auto-generates agent ID, announces presence)",
)
@click.option(
    "--coordination-db",
    type=str,
    default=None,
    help="Path to coordination DB (implies --coordination)",
)
def run_cmd(
    task_id: str,
    prompt: str | None,
    agent_type: str,
    backend: str,
    model: str | None,
    timeout: int,
    system_prompt_file: str | None,
    coordination: bool,
    coordination_db: str | None,
):
    """Run a task synchronously (foreground).

    Executes the task and waits for completion. Use this when you want to:
    - Work on a task and wait for results
    - Run tasks that don't need background execution
    - Get immediate feedback on task progress

    For background/parallel execution, use 'gptodo spawn' instead.

    Examples:
        gptodo run my-task
        gptodo run my-task --model openrouter/moonshotai/kimi-k2.5
        gptodo run my-task --backend claude --type explore
        gptodo run my-task --backend claude --coordination
    """
    ok = _execute_task_agent(
        task_id=task_id,
        prompt=prompt,
        agent_type=agent_type,
        backend=backend,
        background=False,
        resolve_stores=True,
        model=model,
        timeout=timeout,
        system_prompt_file=system_prompt_file,
        coordination=coordination,
        coordination_db=coordination_db,
    )
    if not ok:
        sys.exit(1)


@cli.command("spawn")
@click.argument("task_id")
@click.option(
    "--prompt",
    "-p",
    type=str,
    help="Custom prompt for the agent (default: derived from task)",
)
@click.option(
    "--type",
    "agent_type",
    type=click.Choice(["general", "explore", "plan", "execute"]),
    default="general",
    help="Type of agent to spawn. plan/explore are read-only: enforced with "
    "Claude plan mode on --backend claude, instruction-only on gptme.",
)
@click.option(
    "--backend",
    type=click.Choice(["gptme", "claude"]),
    default="gptme",
    help="Which backend to use",
)
@click.option(
    "--foreground",
    "-f",
    is_flag=True,
    help="Run in foreground instead of background (consider using 'run' command)",
)
@click.option(
    "--model",
    "-m",
    type=str,
    default=None,
    help="Model to use (e.g. openrouter/moonshotai/kimi-k2.5)",
)
@click.option(
    "--timeout",
    type=int,
    default=3000,
    help="Timeout in seconds (default: 3000, ~50min; 0 to disable)",
)
@click.option(
    "--system-prompt-file",
    type=click.Path(exists=True),
    default=None,
    help="Path to file with additional system prompt (claude backend only)",
)
@click.option(
    "--max-concurrent",
    type=int,
    default=4,
    help="Max concurrent background agents (0 = unlimited)",
)
@click.option(
    "--coordination",
    is_flag=True,
    help="Enable inter-agent coordination (auto-generates agent ID, announces presence)",
)
@click.option(
    "--coordination-db",
    type=str,
    default=None,
    help="Path to coordination DB (implies --coordination)",
)
def spawn_cmd(
    task_id: str,
    prompt: str | None,
    agent_type: str,
    backend: str,
    foreground: bool,
    model: str | None,
    timeout: int,
    max_concurrent: int,
    system_prompt_file: str | None,
    coordination: bool,
    coordination_db: str | None,
):
    """Spawn a sub-agent in background (tmux).

    Launches a gptme or claude subprocess and returns immediately.
    Use this when you want to:
    - Delegate work to a sub-agent while continuing other work
    - Run multiple tasks in parallel
    - Execute long-running tasks asynchronously

    For synchronous execution, use 'gptodo run' instead.

    Examples:
        gptodo spawn my-task
        gptodo spawn my-task --timeout 1800  # 30min timeout
        gptodo spawn my-task --backend claude --system-prompt-file sysprompt.md
        gptodo spawn my-task --backend claude --type explore
        gptodo spawn my-task --backend claude --coordination
        gptodo spawn my-task -f  # Foreground mode (prefer 'run' command)
    """
    ok = _execute_task_agent(
        task_id=task_id,
        prompt=prompt,
        agent_type=agent_type,
        backend=backend,
        background=not foreground,
        resolve_stores=True,
        model=model,
        timeout=timeout,
        max_concurrent=max_concurrent,
        system_prompt_file=system_prompt_file,
        coordination=coordination,
        coordination_db=coordination_db,
    )
    if not ok:
        sys.exit(1)


@cli.command("loop")
@click.option(
    "--max-tasks",
    "-n",
    type=int,
    default=5,
    help="Maximum number of tasks to process (default: 5)",
)
@click.option(
    "--type",
    "agent_type",
    type=click.Choice(["general", "explore", "plan", "execute"]),
    default="execute",
    help="Type of agent to spawn for each task. plan/explore are read-only: "
    "enforced with Claude plan mode on --backend claude, instruction-only on gptme.",
)
@click.option(
    "--backend",
    type=click.Choice(["gptme", "claude"]),
    default="gptme",
    help="Which backend to use",
)
@click.option(
    "--model",
    "-m",
    type=str,
    default=None,
    help="Model to use (e.g. openrouter/moonshotai/kimi-k2.5)",
)
@click.option(
    "--timeout",
    type=int,
    default=600,
    help="Timeout per task in seconds",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be executed without running",
)
@click.option(
    "--parallel",
    "-p",
    type=int,
    default=1,
    help="Number of parallel agents (1 = sequential)",
)
@click.option(
    "--pool",
    "pool_filter",
    default="general",
    help="Only process tasks in this pool. Use 'all' to see every pool, 'frontier' for frontier only. Default: 'general' (non-default pools hidden).",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
def loop_cmd(
    max_tasks: int,
    agent_type: str,
    backend: str,
    model: str | None,
    timeout: int,
    dry_run: bool,
    parallel: int,
    pool_filter: str | None,
    exclude_pool: str | None,
):
    """Process ready tasks in a loop.

    Finds the tasks that 'gptodo ready' offers in this repository (including
    recurring tasks that are due) and executes them one by one until max-tasks
    is reached or no ready tasks remain. Other stores in GPTODO_TASKS_PATH are
    not read: the agents work in this repository.

    This command is designed to be called by autonomous runs to churn
    through ready work without manual intervention.

    Examples:
        gptodo loop                              # Process up to 5 ready tasks
        gptodo loop -n 10                        # Process up to 10 tasks
        gptodo loop --dry-run                    # Show what would run
        gptodo loop -p 3                         # Run 3 tasks in parallel
        gptodo loop --backend claude             # Use Claude backend
        gptodo loop --pool frontier              # Only frontier-pool tasks
        gptodo loop --exclude-pool frontier      # Skip frontier-pool tasks
    """
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Find ready tasks
    all_tasks_list = load_tasks(tasks_dir)
    # Archived tasks still resolve as dependencies, as in ready/next
    dep_universe = build_dependency_universe({t.name: t for t in all_tasks_list}, tasks_dir)
    # is_task_ready ignores the task's own state, so filter on that first
    ready_tasks = [t for t in all_tasks_list if is_selectable(t) and is_task_ready(t, dep_universe)]

    # Apply pool filter (default: general only; --pool all to see every pool)
    ready_tasks = [
        t
        for t in ready_tasks
        if task_matches_pool_filter(t, pool=pool_filter, exclude_pool=exclude_pool)
    ]

    if not ready_tasks:
        console.print("[yellow]No ready tasks found[/]")
        return

    # Sort by priority (high first)
    priority_order = {"high": 0, "medium": 1, "low": 2}
    ready_tasks.sort(key=lambda t: priority_order.get(t.priority or "medium", 1))

    # Limit to max_tasks
    tasks_to_run = ready_tasks[:max_tasks]

    console.print(
        f"[cyan]Found {len(ready_tasks)} ready tasks, will process {len(tasks_to_run)}[/]"
    )

    if dry_run:
        console.print("\n[yellow]DRY RUN - would execute:[/]")
        for i, task in enumerate(tasks_to_run, 1):
            console.print(f"  {i}. {task.name} (priority: {_plain(task.priority)})")
        return

    # Execute tasks
    if parallel > 1:
        # Parallel execution using spawn (background)
        # All tasks run as background agents - use --max-tasks to limit total
        console.print(f"\n[cyan]Spawning {len(tasks_to_run)} parallel agents...[/]")
        spawned = 0
        for task in tasks_to_run:
            console.print(f"\n[bold]Spawning: {task.name}[/]")
            spawned += _execute_task_agent(
                task_id=task.name,
                prompt=None,
                agent_type=agent_type,
                backend=backend,
                background=True,
                model=model,
                timeout=timeout,
            )
        console.print(f"\nSpawned {spawned} of {len(tasks_to_run)} agents")
        console.print("Monitor with: [cyan]gptodo sessions[/]")
    else:
        # Sequential execution
        completed = 0
        failed = 0
        for i, task in enumerate(tasks_to_run, 1):
            console.print(f"\n[bold]Task {i}/{len(tasks_to_run)}: {task.name}[/]")
            try:
                ok = _execute_task_agent(
                    task_id=task.name,
                    prompt=None,
                    agent_type=agent_type,
                    backend=backend,
                    background=False,
                    model=model,
                    timeout=timeout,
                )
                if ok:
                    completed += 1
                else:
                    failed += 1
            except Exception as e:
                console.print(f"[red]Error: {e}[/]")
                failed += 1

        console.print(f"\n[green]✓ Loop complete: {completed} succeeded, {failed} failed[/]")


@cli.command("sessions")
@click.option(
    "--status",
    "-s",
    type=click.Choice(list(SESSION_STATUSES)),
    help="Filter by status",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON",
)
def sessions_cmd(status: str | None, as_json: bool):
    """List all sub-agent sessions.

    Shows active and recent sub-agent sessions spawned via 'gptodo spawn'.
    """
    repo_root = find_repo_root(Path.cwd())
    # The stored status stays "running" until somebody looks whether the agent ended.
    sessions = [
        (check_session(s.session_id, repo_root) or s) if s.status == "running" else s
        for s in list_sessions(repo_root)
    ]
    if status:
        sessions = [s for s in sessions if s.status == status]

    if as_json:
        data = [
            {
                "session_id": s.session_id,
                "task_id": s.task_id,
                "agent_type": s.agent_type,
                "backend": s.backend,
                "status": s.status,
                "started": s.started,
            }
            for s in sessions
        ]
        # Not Rich: it wraps long lines, which breaks a JSON string.
        print(json.dumps(data, indent=2))
        return

    if not sessions:
        console.print("[dim]No sessions found[/]")
        return

    table = Table(title="Sub-Agent Sessions")
    table.add_column("ID", style="cyan")
    table.add_column("Task")
    table.add_column("Type")
    table.add_column("Backend")
    table.add_column("Status")
    table.add_column("Started")

    status_colors = {
        "running": "yellow",
        "completed": "green",
        "failed": "red",
        "auth_failed": "red",
        "killed": "dim",
    }

    for s in sessions:
        color = status_colors.get(s.status, "white")
        # Parse and format started time
        started = datetime.fromisoformat(s.started.replace("Z", "+00:00"))
        ago = datetime.now(timezone.utc) - started
        if ago.days > 0:
            ago_str = f"{ago.days}d ago"
        elif ago.seconds >= 3600:
            ago_str = f"{ago.seconds // 3600}h ago"
        elif ago.seconds >= 60:
            ago_str = f"{ago.seconds // 60}m ago"
        else:
            ago_str = "just now"

        table.add_row(
            s.session_id,
            s.task_id,
            s.agent_type,
            s.backend,
            f"[{color}]{s.status}[/]",
            ago_str,
        )

    console.print(table)


@cli.command("output")
@click.argument("session_id")
def output_cmd(session_id: str):
    """Get output from a sub-agent session.

    Shows the output from a running or completed session.
    """
    repo_root = find_repo_root(Path.cwd())

    # First update session status
    session = check_session(session_id, repo_root)
    if session is None:
        console.print(f"[red]Session '{session_id}' not found[/]")
        sys.exit(1)

    console.print(f"[cyan]Session:[/] {session.session_id}")
    console.print(f"[cyan]Task:[/] {session.task_id}")
    console.print(f"[cyan]Status:[/] {session.status}")
    console.print()

    # Not Rich: it would read brackets in the agent's text as markup.
    click.echo(get_session_output(session_id, repo_root))


@cli.command("kill")
@click.argument("session_id")
def kill_cmd(session_id: str):
    """Kill a running sub-agent session.

    Terminates the tmux session for a background agent.
    """
    repo_root = find_repo_root(Path.cwd())

    # check_session first: an agent that ended by itself keeps its own result.
    session = check_session(session_id, repo_root)
    if session is None:
        console.print(f"[red]✗ Session not found:[/] {session_id}")
        sys.exit(1)
    if session.status == "running":
        if kill_session(session_id, repo_root):
            console.print(f"[green]✓ Killed session:[/] {session_id}")
            return
        # It may have ended by itself just now.
        session = check_session(session_id, repo_root) or session
    if session.status == "running":
        console.print(f"[red]✗ Could not kill session:[/] {session_id}")
        sys.exit(1)
    console.print(f"[dim]Session already ended:[/] {session_id} ({session.status})")


@cli.command("cleanup-sessions")
@click.option(
    "--older-than",
    type=int,
    default=24,
    help="Remove sessions older than N hours",
)
def cleanup_sessions_cmd(older_than: int):
    """Clean up old session files.

    Removes completed/failed/auth_failed/killed session files older than the
    specified time.
    """
    repo_root = find_repo_root(Path.cwd())
    count = cleanup_sessions(repo_root, older_than)
    console.print(f"[green]✓ Cleaned up {count} session(s)[/]")


@cli.command("agents")
@click.option("--cleanup", is_flag=True, help="Remove stale agent registrations")
@click.option("--all", "show_all", is_flag=True, help="Include stale agents")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.option(
    "--timeout",
    type=int,
    default=DEFAULT_HEARTBEAT_TIMEOUT_MINUTES,
    help=f"Heartbeat timeout in minutes (default: {DEFAULT_HEARTBEAT_TIMEOUT_MINUTES})",
)
def list_all_agents(cleanup: bool, show_all: bool, output_json: bool, timeout: int):
    """List all registered agents.

    Shows which agents are active and their current status.
    Use --cleanup to remove stale agent registrations.

    Examples:
        gptodo agents
        gptodo agents --cleanup
        gptodo agents --all
        gptodo agents --json
    """
    repo_root = Path(os.environ.get("TASKS_REPO_ROOT", "."))

    if cleanup:
        removed = cleanup_stale_agents(repo_root, timeout)
        if output_json:
            print(
                json.dumps(
                    {
                        "removed": removed,
                        "count": len(removed),
                    },
                    indent=2,
                )
            )
        else:
            console = Console()
            if removed:
                console.print(f"[green]✓ Removed {len(removed)} stale agent(s)[/]")
                for agent_id in removed:
                    console.print(f"[dim]  - {agent_id}[/]")
            else:
                console.print("[dim]No stale agents to remove[/]")
        return

    agents = list_agents(repo_root, include_stale=show_all, timeout_minutes=timeout)

    if output_json:
        print(
            json.dumps(
                {
                    "agents": [
                        {
                            "agent_id": agent.agent_id,
                            "instance_type": agent.instance_type,
                            "status": agent.status,
                            "current_task": agent.current_task,
                            "tasks_completed": agent.tasks_completed,
                            "started": agent.started,
                            "last_heartbeat": agent.last_heartbeat,
                            "stale": agent.is_stale(timeout),
                            "workspace": agent.workspace,
                        }
                        for agent in agents
                    ],
                    "count": len(agents),
                },
                indent=2,
            )
        )
    else:
        console = Console()
        if not agents:
            console.print("[dim]No registered agents[/]")
            return

        table = Table(title="[bold]Registered Agents[/]")
        table.add_column("Agent ID", style="cyan")
        table.add_column("Status", style="green")
        table.add_column("Current Task", style="yellow")
        table.add_column("Completed", style="blue")
        table.add_column("Uptime", style="magenta")
        table.add_column("Health", style="white")

        for agent in agents:
            # Calculate uptime
            try:
                started = datetime.fromisoformat(agent.started.replace("Z", "+00:00"))
                uptime = datetime.now(timezone.utc) - started
                hours = int(uptime.total_seconds() // 3600)
                minutes = int((uptime.total_seconds() % 3600) // 60)
                uptime_str = f"{hours}h {minutes}m"
            except (ValueError, TypeError):
                uptime_str = "?"

            # Health status
            if agent.is_stale(timeout):
                health = "[red]STALE[/]"
            else:
                health = "[green]HEALTHY[/]"

            # Status with color
            status_colors = {
                "starting": "yellow",
                "idle": "blue",
                "working": "green",
                "waiting": "yellow",
                "stopping": "red",
            }
            status_color = status_colors.get(agent.status, "white")
            status_str = f"[{status_color}]{agent.status}[/]"

            table.add_row(
                agent.agent_id,
                status_str,
                agent.current_task or "-",
                str(agent.tasks_completed),
                uptime_str,
                health,
            )

        console.print(table)


@cli.command("subtask")
@click.argument("parent_id")
@click.option(
    "--name",
    "-n",
    "subtask_names",
    multiple=True,
    required=True,
    help="Subtask name (can specify multiple times)",
)
@click.option(
    "--mode",
    type=click.Choice(["sequential", "parallel", "fan-out-fan-in"]),
    default="parallel",
    help="Coordination mode for subtasks",
)
@click.option(
    "--isolation",
    type=click.Choice(["none", "worktree", "container"]),
    default="none",
    help="Isolation mode for subtasks",
)
@click.option(
    "--priority",
    type=click.Choice(["high", "medium", "low"]),
    default=None,
    help="Priority for all subtasks",
)
def subtask_cmd(
    parent_id: str, subtask_names: tuple[str, ...], mode: str, isolation: str, priority: str | None
):
    """Create subtasks from a parent task.

    Creates new task files with spawned_from set to the parent task,
    and updates the parent task's spawned_tasks and coordination_mode.

    This is for task decomposition, NOT for spawning agents.
    For agent spawning, use 'gptodo spawn' or 'gptodo run'.

    Examples:
        gptodo subtask big-task -n subtask-1 -n subtask-2
        gptodo subtask implement-api -n auth-endpoint -n users-endpoint
        gptodo subtask feature-x -n part-a -n part-b --mode fan-out-fan-in
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Load all tasks
    tasks = load_tasks(tasks_dir)
    if not tasks:
        console.print("[red]No tasks found[/]")
        return

    # Find parent task
    parent_task = None
    for task in tasks:
        if task.name == parent_id or task.id == parent_id:
            parent_task = task
            break

    if not parent_task:
        console.print(f"[red]Parent task not found: {parent_id}[/]")
        return

    # A run that died before the parent update left children the parent does not list.
    listed = parent_task.metadata.get("spawned_tasks") or []
    listed = [str(t) for t in listed] if isinstance(listed, list) else [str(listed)]
    unlisted_children = {
        task.path.name
        for task in tasks
        if str(task.spawned_from) == parent_task.id and task.id not in listed
    }

    # Check every name before writing any file, so a bad one leaves nothing behind.
    filenames = [_subtask_filename(name) for name in subtask_names]

    # Create subtask files
    created_tasks = []
    relinked_tasks = []
    for subtask_name, filename in zip(subtask_names, filenames):
        subtask_path = tasks_dir / filename

        if subtask_path.exists():
            console.print(f"[yellow]Subtask already exists: {filename}[/]")
            if filename in unlisted_children:
                relinked_tasks.append(filename.removesuffix(".md"))
            continue

        # Create frontmatter for new subtask
        now = datetime.now(timezone.utc)
        fm = {
            "state": "todo",
            "created": now.isoformat(),
            # Quoted: an id like 2026-12-24 or "a: b" must load back as this string.
            "spawned_from": yaml_inline(parent_task.id),
            "parallelizable": mode == "parallel",
        }

        if isolation != "none":
            fm["isolation"] = isolation

        if priority:
            fm["priority"] = priority

        # Write subtask file
        content = "---\n"
        for key, value in fm.items():
            if isinstance(value, bool):
                content += f"{key}: {str(value).lower()}\n"
            else:
                content += f"{key}: {value}\n"
        content += "---\n\n"
        content += f"# {subtask_name.replace('-', ' ').title()}\n\n"
        content += f"Spawned from [{parent_task.id}](./{parent_task.path.name})\n\n"
        content += "## Description\n\n[TODO]\n\n"
        content += "## Acceptance Criteria\n\n- [ ] [TODO]\n"

        subtask_path.write_text(content, encoding="utf-8")
        created_tasks.append(filename.removesuffix(".md"))
        console.print(f"[green]Created subtask: {filename}[/]")

    if not created_tasks and not relinked_tasks:
        console.print("[yellow]No subtasks created[/]")
        return

    # Update parent task's spawned_tasks and coordination_mode
    from gptodo.lifecycle import TransitionError
    from yaml import YAMLError

    try:
        _update_parent_task(parent_task.path, [*relinked_tasks, *created_tasks], mode)
    except (TransitionError, OSError, YAMLError) as exc:
        raise click.ClickException(
            f"Could not update parent {parent_task.id}: {exc}. "
            f"Child files retained: {', '.join([*relinked_tasks, *created_tasks])}. "
            "Repair the parent, then rerun with the same names and "
            f"--mode {mode} to add them to spawned_tasks."
        ) from exc

    if relinked_tasks:
        console.print(
            f"[green]Added existing subtasks to {parent_task.id}: {', '.join(relinked_tasks)}[/]"
        )
    if created_tasks:
        console.print(
            f"\n[bold green]Created {len(created_tasks)} subtasks from {parent_task.id}[/]"
        )
    console.print(f"  Coordination mode: {mode}")
    console.print(f"  Isolation: {isolation}")


def _subtask_filename(name: str) -> str:
    """Return the task file name for a ``subtask -n`` name, or raise a usage error.

    The name must be a single path component. The id must not start with ``-`` (the
    CLI would read it as an option) or ``.`` (a hidden file), and must not be all
    digits (``show 2`` means the second task, not the task named ``2``).
    """
    filename = name.lower().replace(" ", "-").replace("_", "-")
    if not filename.endswith(".md"):
        filename = f"{filename}.md"
    if (
        filename.startswith(("-", "."))
        or filename.removesuffix(".md").isdigit()
        or any(char in filename for char in "/\\\0")
    ):
        raise click.UsageError(
            f"Invalid subtask name {name!r}: it must not contain a slash, be a "
            "number, or start with '-', '_', '.' or a space. No subtasks were created."
        )
    return filename


def _update_parent_task(parent_path: Path, new_subtasks: list[str], coordination_mode: str):
    """Update parent task with spawned_tasks and coordination_mode.

    Goes through the locked lifecycle writer instead of line regexes, so a
    block-style ``spawned_tasks`` list (what yaml.dump writes) and names with
    commas round-trip, and no other key changes (gptme-contrib#3067).
    """
    from gptodo.lifecycle import TransitionError, mutate_task

    def prepare(post):
        existing = post.metadata.get("spawned_tasks") or []
        if isinstance(existing, str):
            existing = [existing]
        elif not isinstance(existing, list):
            raise TransitionError("spawned_tasks must be a list or a task ID string")
        merged = list(dict.fromkeys([*(str(t) for t in existing), *new_subtasks]))
        return [
            ("set", "spawned_tasks", merged),
            ("set", "coordination_mode", coordination_mode),
        ]

    mutate_task(parent_path, prepare=prepare, completion_effects=False)


# ============================================================================
# Dependency Tree Commands (Issue #255: Claude Code-inspired improvements)
# ============================================================================


@cli.group("dep")
def dep_group():
    """Dependency management and visualization commands.

    These commands help analyze task dependencies, detect cycles,
    and visualize the dependency graph.
    """
    pass


@dep_group.command("tree")
@click.argument("task_id")
@click.option(
    "--format",
    "-f",
    type=click.Choice(["ascii", "mermaid"]),
    default="ascii",
    help="Output format (ascii or mermaid for diagrams)",
)
@click.option(
    "--direction",
    "-d",
    type=click.Choice(["up", "down", "both"]),
    default="both",
    help="Direction: up (requires), down (required_by), both",
)
@click.option(
    "--depth",
    type=int,
    default=5,
    help="Maximum tree depth to display (default: 5)",
)
def dep_tree(task_id: str, format: str, direction: str, depth: int):
    """Show dependency tree for a task.

    Visualizes what a task requires (upstream) and what depends
    on it (downstream) in ASCII or Mermaid format.

    Examples:

    \b
        gptodo dep tree my-task
        gptodo dep tree my-task --format mermaid
        gptodo dep tree my-task --direction up --depth 3
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    tree = get_dependency_tree(
        task_id=task_id,
        repo_root=repo_root,
        format=format,
        direction=direction,
        max_depth=depth,
    )

    if format == "mermaid":
        console.print("[bold]Mermaid Graph:[/]")
        click.echo(f"```mermaid\n{tree}\n```")
    else:
        console.print(f"[bold]Dependency Tree: {task_id}[/]\n")
        console.print(tree)


@dep_group.command("check")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
def dep_check(output_json: bool):
    """Check for circular dependencies across all tasks.

    Scans all tasks and reports any circular dependency chains found.
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    from .utils import load_tasks

    tasks = load_tasks(tasks_dir)
    nodes = build_dependency_graph(tasks)
    cycles = detect_circular_dependencies(nodes)

    if output_json:
        print(
            json.dumps(
                {
                    "cycles": [[n for n in cycle] for cycle in cycles],
                    "count": len(cycles),
                    "status": "warning" if cycles else "ok",
                },
                indent=2,
            )
        )
    else:
        if cycles:
            console.print(f"[red]⚠️  Found {len(cycles)} circular dependency chain(s):[/]")
            for cycle in cycles:
                console.print(f"  • {' → '.join(cycle)}")
        else:
            console.print("[green]✓ No circular dependencies found[/]")


@dep_group.command("dag")
@click.option(
    "--state",
    "-s",
    multiple=True,
    help="Filter by state (can repeat: --state active --state backlog). Default: all non-terminal.",
)
@click.option(
    "--power",
    "show_power",
    is_flag=True,
    default=True,
    help="Show unblocking power scores [N↑] (default: on)",
)
@click.option(
    "--no-power",
    "show_power",
    flag_value=False,
    help="Hide unblocking power scores",
)
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["ascii", "mermaid"]),
    default="ascii",
    help="Output format: ascii (default) or mermaid (for webui / Markdown embedding)",
)
def dep_dag(state: tuple[str, ...], show_power: bool, fmt: str):
    """Show the full workspace dependency graph.

    Renders all tasks with their dependency relationships, with optional
    unblocking power scores showing which tasks unlock the most downstream work.

    Examples:

    \b
        gptodo dep dag                        # Full ASCII graph, non-terminal tasks
        gptodo dep dag --state active         # Active tasks only
        gptodo dep dag --no-power             # Hide unblocking power scores
        gptodo dep dag --format mermaid       # Mermaid output (webui / Markdown)
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    from .utils import load_tasks

    tasks = load_tasks(tasks_dir)
    nodes = build_dependency_graph(tasks)

    # Default: exclude terminal states
    filter_states: set[str] | None = None
    if state:
        filter_states = set(state)
    else:
        terminal = {"done", "cancelled"}
        filter_states = {
            node.state
            for node in nodes.values()
            if not node.is_external and node.state not in terminal
        }

    power = compute_unblocking_power(nodes) if show_power else None

    if fmt == "mermaid":
        dag = render_dag_mermaid(nodes, unblocking_power=power, filter_states=filter_states)
        if not dag.strip():
            console.print("[yellow]No tasks with dependencies found.[/]")
            return
        title = "Workspace Dependency DAG"
        if filter_states:
            title += f" ({', '.join(sorted(filter_states))})"
        console.print(f"[bold]{title}[/]\n")
        click.echo(f"```mermaid\n{dag}\n```")
        return

    dag = render_full_dag_ascii(nodes, unblocking_power=power, filter_states=filter_states)

    if not dag.strip():
        console.print("[yellow]No tasks with dependencies found.[/]")
        return

    title = "Workspace Dependency DAG"
    if filter_states:
        title += f" ({', '.join(sorted(filter_states))})"
    console.print(f"[bold]{title}[/]\n")
    console.print(dag)

    if show_power:
        console.print("\n[dim][N↑] = unblocking power (# tasks transitively unblocked)[/]")


# ============================================================================
# Checker Pattern Commands (Issue #255: Claude Code-inspired task verification)
# ============================================================================


@cli.command("checker")
@click.argument("task_id")
@click.option("--poll", is_flag=True, help="Poll until task completes or times out")
@click.option(
    "--interval",
    type=int,
    default=30,
    help="Polling interval in seconds (default: 30)",
)
@click.option(
    "--max-polls",
    type=int,
    default=100,
    help="Maximum number of polls before timeout (default: 100)",
)
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.option(
    "--skip-subtasks",
    is_flag=True,
    help="Skip subtask completion verification",
)
@click.option(
    "--skip-deps",
    is_flag=True,
    help="Skip dependency resolution verification",
)
def checker_cmd(
    task_id: str,
    poll: bool,
    interval: int,
    max_polls: int,
    output_json: bool,
    skip_subtasks: bool,
    skip_deps: bool,
):
    """Run verification checks on a task.

    The checker pattern verifies task state:
    - Subtask completion (all done before marking done)
    - Dependency resolution (deps resolved before active)
    - State validity (valid state transitions)

    Use --poll to continuously check until completion or timeout.

    Examples:

    \b
        gptodo checker my-task
        gptodo checker my-task --poll --interval 60
        gptodo checker my-task --json
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    config = CheckerConfig(
        poll_interval_seconds=interval,
        max_polls=max_polls,
        verify_subtasks=not skip_subtasks,
        verify_dependencies=not skip_deps,
    )

    def on_poll(poll_num: int, result) -> bool:
        """Callback for polling progress."""
        if not output_json:
            console.print(f"[dim]Poll {poll_num + 1}: {result.status} - {result.message}[/]")
        return True  # Continue polling

    if poll:
        result = poll_task_completion(
            task_id=task_id,
            repo_root=repo_root,
            config=config,
            on_poll=on_poll,
        )
    else:
        result = run_checker(task_id=task_id, repo_root=repo_root, config=config)

    if output_json:
        print(
            json.dumps(
                {
                    "task_id": result.task_id,
                    "timestamp": result.timestamp,
                    "status": result.status,
                    "message": result.message,
                    "checks": result.checks,
                    "fixes_created": result.fixes_created,
                },
                indent=2,
            )
        )
    else:
        # Status indicator
        status_styles = {
            "passed": "[green]✅ PASSED[/]",
            "failed": "[red]❌ FAILED[/]",
            "needs_attention": "[yellow]👀 NEEDS ATTENTION[/]",
            "in_progress": "[blue]🏃 IN PROGRESS[/]",
        }
        console.print(f"\n{status_styles.get(result.status, result.status)}")
        console.print(f"[bold]{result.message}[/]\n")

        # Show check details
        for check in result.checks:
            icon = "✅" if check["passed"] else "❌"
            console.print(f"  {icon} {check['check']}: {check['message']}")
            if check.get("details"):
                for key, value in check["details"].items():
                    console.print(f"      {key}: {value}")


@cli.command("transitions")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
def transitions_cmd(output_json: bool):
    """Show valid state transitions for tasks.

    Displays which state transitions are allowed in the task workflow.
    """
    console = Console()

    if output_json:
        print(json.dumps(VALID_TRANSITIONS, indent=2))
    else:
        console.print("[bold]Valid State Transitions:[/]\n")
        for state, next_states in VALID_TRANSITIONS.items():
            if next_states:
                console.print(f"  {state} → {', '.join(next_states)}")
            else:
                console.print(f"  {state} [dim](terminal state)[/]")
        console.print("\n[dim]State flow: backlog → todo → active → ready_for_review → done[/]")
        console.print("[dim]Alternate: active → waiting → active → done[/]")
        console.print("[dim]Requeue:   active → todo/backlog (unfinished work)[/]")
        console.print("[dim]Deferred:  any → someday → backlog/todo (revive when ready)[/]")
        console.print("[dim]Draft:     backlog/todo/active → draft → backlog/todo (release)[/]")


@cli.command("lint")
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="Emit findings as JSON",
)
@click.option(
    "--strict",
    is_flag=True,
    help="Exit non-zero if any warnings are found (for CI use)",
)
@click.argument("task_files", nargs=-1, type=click.Path())
def lint_cmd(output_json: bool, strict: bool, task_files: tuple[str, ...]) -> None:
    """Lint task frontmatter for schema errors and unknown/deprecated fields.

    Runs two classes of checks:

    **Schema errors** (always exit 1): structural violations that make a task
    file ambiguous or unsafe to parse — duplicate keys, space-separated
    timestamps, leading-``#`` null values, missing required fields, invalid
    enum values, bad ``assigned_to`` format.

    **Warnings** (exit 1 only with ``--strict``): fields not in the known
    schema (KNOWN_FRONTMATTER_FIELDS), deprecated field names, and inline
    ``#`` in scalar values that may silently truncate the value.

    Examples:
        gptodo lint                          # lint all tasks
        gptodo lint tasks/foo.md tasks/bar.md # lint specific files
        gptodo lint --json                   # machine-readable
        gptodo lint --strict                 # exit 1 on warnings too (CI)
    """
    from gptodo.validate_frontmatter import validate_schema  # noqa: PLC0415

    console = Console()
    repo_root = find_repo_root(Path.cwd())
    tasks_dir = repo_root / "tasks"

    # Validate paths directly: load_tasks drops unparseable files, which would
    # silently turn a malformed staged task into a successful pre-commit check.
    resolver = LintPathResolver(repo_root, tasks_dir, explicit=bool(task_files))
    # README.md is not a task wherever it lives, swept or passed by pre-commit
    # as a staged path, in this repo or another one: load_tasks(single_file=)
    # skips it by name too, so the hook and the loader agree.
    paths = [
        p
        for p in (
            resolver.resolve_all(task_files) if task_files else sorted(tasks_dir.glob("*.md"))
        )
        if not CONFIGS["tasks"].is_special(p)
    ]

    if not paths:
        if output_json:
            print(json.dumps({"findings": [], "count": 0}))
        else:
            print_no_tasks(console, *([] if task_files else [tasks_dir]))
        return

    # Explicit paths are reported the way the user named them (relative to
    # cwd), which also keeps same-stem files from two repos distinguishable.
    # A no-argument sweep still reports paths relative to the workspace root.
    display_base = resolver.display_base

    # Collect findings across all tasks
    all_findings: list[dict] = []
    for path in paths:
        known_fields, task_exists = resolver.repo_context(path)
        # Schema errors — always fatal.
        schema_warnings: list[str] = []
        for error_msg in validate_schema(path, collect_warnings=schema_warnings):
            all_findings.append(
                {
                    "task": path.stem,
                    "path": os.path.relpath(path, display_base),
                    "severity": "error",
                    "field": "-",
                    "message": error_msg,
                }
            )
        # Ambiguous inline-'#' warnings from schema checks (non-fatal).
        for warning_msg in schema_warnings:
            all_findings.append(
                {
                    "task": path.stem,
                    "path": os.path.relpath(path, display_base),
                    "severity": "warning",
                    "field": "-",
                    "message": warning_msg,
                }
            )
        # Field-level warnings need parsed metadata; schema validation already
        # reports parse/read failures, so don't discard or double-report them.
        try:
            metadata = frontmatter.load(path).metadata
        except Exception:
            continue
        for severity, field, message in lint_frontmatter_fields(
            metadata, known_fields=known_fields, task_exists=task_exists
        ):
            all_findings.append(
                {
                    "task": path.stem,
                    "path": os.path.relpath(path, display_base),
                    "severity": severity,
                    "field": field,
                    "message": message,
                }
            )

    has_errors = any(f["severity"] == "error" for f in all_findings)
    has_warnings = any(f["severity"] != "error" for f in all_findings)

    if output_json:
        print(json.dumps({"findings": all_findings, "count": len(all_findings)}, indent=2))
        if has_errors or (strict and has_warnings):
            sys.exit(1)
        return

    # Human output — group by task, errors first
    if not all_findings:
        console.print(f"[green]✓ No frontmatter schema violations across {len(paths)} task(s).[/]")
        return

    error_count = sum(1 for f in all_findings if f["severity"] == "error")
    warning_count = sum(1 for f in all_findings if f["severity"] == "warning")
    deprecated_count = sum(1 for f in all_findings if f["severity"] == "warn-deprecated")
    unknown_count = sum(1 for f in all_findings if f["severity"] == "warn-unknown")
    waiting_count = sum(1 for f in all_findings if f["severity"] in ("warn-waiting", "warn-unread"))

    console.print(
        f"\n[bold]Frontmatter lint — {len(all_findings)} finding(s) across "
        f"{len({f['path'] for f in all_findings})} task(s):[/]"
    )
    if error_count:
        console.print(f"  [bold red]{error_count}[/] schema error(s)")
    if warning_count:
        console.print(f"  [yellow]{warning_count}[/] schema warning(s)")
    if deprecated_count:
        console.print(f"  [red]{deprecated_count}[/] anti-design-goal / deprecated field(s)")
    if unknown_count:
        console.print(f"  [yellow]{unknown_count}[/] unknown field(s)")
    if waiting_count:
        console.print(f"  [yellow]{waiting_count}[/] warning(s) about waiting tasks")

    # Group by path, not stem: one run may cover two repos holding same-named
    # files, and grouping by stem would merge their findings under one heading.
    by_path: Dict[str, list] = {}
    for f in all_findings:
        by_path.setdefault(f["path"], []).append(f)

    for finding_path in sorted(by_path.keys()):
        console.print(f"\n[bold]{by_path[finding_path][0]['task']}[/] ({finding_path}):")
        for f in by_path[finding_path]:
            message = _plain(f["message"])
            field = _plain(f["field"])
            if f["severity"] == "error":
                console.print(f"  [bold red]ERROR[/] {message}")
            elif f["severity"] == "warning":
                console.print(f"  [yellow]WARN[/] schema warning: {message}")
            elif f["severity"] in ("warn-waiting", "warn-unread"):
                console.print(f"  [yellow]WARN[/] [bold]{field}[/]: {message}")
            elif f["severity"] == "warn-deprecated":
                console.print(f"  [red]WARN[/] deprecated field [bold]{field}[/]: {message}")
            else:
                console.print(f"  [yellow]WARN[/] unknown field [bold]{field}[/]: {message}")

    if has_errors or (strict and has_warnings):
        sys.exit(1)


# =============================================================================
# Worktree Commands (Issue #246)
# =============================================================================


@cli.group("worktree")
def worktree_group():
    """Git worktree management for isolated agent execution.

    Worktrees enable multiple agents to work on different features
    simultaneously without conflicts. Each worktree gets its own
    directory and branch.

    Workflow:
    1. Create worktree for task: gptodo worktree create <task-id>
    2. Agent works in worktree, commits freely
    3. On completion: create PR or merge locally
    4. Cleanup: remove worktree after merge
    """
    pass


@worktree_group.command("create")
@click.argument("task_id")
@click.option(
    "--branch",
    "-b",
    help="Branch name (default: task-<task_id>)",
)
@click.option(
    "--base",
    default="origin/master",
    help="Base branch to branch from (default: origin/master)",
)
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
def worktree_create_cmd(task_id: str, branch: str | None, base: str, output_json: bool):
    """Create a worktree for isolated agent execution.

    Creates a new git worktree with a fresh branch for the agent to
    work in. The agent can commit freely without affecting the main branch.

    Examples:

    \b
        gptodo worktree create my-task
        gptodo worktree create my-task --branch feature/custom-name
        gptodo worktree create my-task --base origin/develop
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    try:
        info = create_worktree(
            task_id=task_id,
            branch_name=branch,
            base_branch=base,
            workspace=repo_root,
        )

        if output_json:
            print(
                json.dumps(
                    {
                        "path": str(info.path),
                        "branch": info.branch,
                        "task_id": info.task_id,
                        "base_branch": info.base_branch,
                        "status": info.status,
                    },
                    indent=2,
                )
            )
        else:
            console.print("[green]✅ Created worktree:[/]")
            console.print(f"  Path: {info.path}")
            console.print(f"  Branch: {info.branch}")
            console.print(f"  Base: {info.base_branch}")
            console.print(f"\n[dim]cd {info.path} to start working[/]")

    except RuntimeError as e:
        if output_json:
            print(json.dumps({"error": str(e)}, indent=2))
        else:
            console.print(f"[red]❌ Error: {e}[/]")
        raise SystemExit(1) from e


@worktree_group.command("list")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
def worktree_list_cmd(output_json: bool):
    """List all git worktrees.

    Shows all worktrees in the repository with their branches and paths.
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    worktrees = list_worktrees(repo_root)

    if output_json:
        print(json.dumps(worktrees, indent=2))
    else:
        if not worktrees:
            console.print("[dim]No worktrees found[/]")
            return

        console.print("[bold]Git Worktrees:[/]\n")
        for wt in worktrees:
            path = wt.get("path", "unknown")
            branch = wt.get("branch", "").replace("refs/heads/", "")
            detached = wt.get("detached", False)

            if detached:
                console.print(f"  📁 {path}")
                console.print(f"     [dim]HEAD: {wt.get('head', 'unknown')[:8]} (detached)[/]")
            else:
                console.print(f"  📁 {path}")
                console.print(f"     [cyan]Branch: {branch}[/]")


@worktree_group.command("status")
@click.argument("worktree_path", type=click.Path(exists=True))
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
def worktree_status_cmd(worktree_path: str, output_json: bool):
    """Show status of a worktree.

    Displays branch name, uncommitted changes, and commits ahead of origin/master.
    """
    console = Console()
    status = get_worktree_status(Path(worktree_path))

    if output_json:
        print(json.dumps(status, indent=2))
    else:
        console.print(f"[bold]Worktree Status:[/] {status['path']}\n")
        console.print(f"  Branch: [cyan]{status['branch']}[/]")
        console.print(f"  Commits ahead: {status['commits_ahead']}")

        if status["uncommitted_changes"]:
            console.print("  [yellow]⚠️ Uncommitted changes:[/]")
            for f in status["files_changed"][:10]:
                # A name like pages/[id].tsx is not markup
                console.print(f"    - {f}", markup=False)
            if len(status["files_changed"]) > 10:
                console.print(f"    [dim]... and {len(status['files_changed']) - 10} more[/]")
        else:
            console.print("  [green]✅ Working tree clean[/]")


@worktree_group.command("remove")
@click.argument("worktree_path", type=click.Path())
@click.option("--force", "-f", is_flag=True, help="Force removal even if dirty")
@click.confirmation_option(prompt="Are you sure you want to remove this worktree?")
def worktree_remove_cmd(worktree_path: str, force: bool):
    """Remove a worktree.

    Removes the worktree directory and unlinks it from git.
    Use --force to remove even if there are uncommitted changes.
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    if remove_worktree(Path(worktree_path), force=force, workspace=repo_root):
        console.print(f"[green]✅ Removed worktree: {worktree_path}[/]")
    else:
        console.print("[red]❌ Failed to remove worktree[/]")
        raise SystemExit(1)


@worktree_group.command("pr")
@click.argument("worktree_path", type=click.Path(exists=True))
@click.option("--title", "-t", required=True, help="PR title")
@click.option("--body", "-b", help="PR body/description")
@click.option("--draft", is_flag=True, help="Create as draft PR")
def worktree_pr_cmd(worktree_path: str, title: str, body: str | None, draft: bool):
    """Create a PR from a worktree branch.

    Pushes the worktree branch to origin and creates a GitHub PR.

    Examples:

    \b
        gptodo worktree pr .worktrees/task-foo --title "feat: implement foo"
        gptodo worktree pr .worktrees/task-foo -t "fix: bug" -b "Fixes #123" --draft
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    console.print("[dim]Pushing branch and creating PR...[/]")

    pr_url = create_pr_from_worktree(
        worktree_path=Path(worktree_path),
        title=title,
        body=body,
        draft=draft,
        workspace=repo_root,
    )

    if pr_url:
        console.print(f"[green]✅ Created PR: {pr_url}[/]")
    else:
        console.print("[red]❌ Failed to create PR[/]")
        raise SystemExit(1)


@worktree_group.command("merge")
@click.argument("worktree_path", type=click.Path(exists=True))
@click.option(
    "--target",
    default="master",
    help="Target branch to merge into (default: master)",
)
@click.option(
    "--keep",
    is_flag=True,
    help="Keep worktree after merge (default: remove)",
)
@click.confirmation_option(prompt="Are you sure you want to merge this worktree?")
def worktree_merge_cmd(worktree_path: str, target: str, keep: bool):
    """Merge a worktree branch into target branch.

    For local/swarm work that doesn't need a PR. Merges the worktree
    branch into the target branch and optionally removes the worktree.

    Examples:

    \b
        gptodo worktree merge .worktrees/task-foo
        gptodo worktree merge .worktrees/task-foo --target develop
        gptodo worktree merge .worktrees/task-foo --keep
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    # Resolved now: from inside the worktree, the path is gone after the merge
    path = Path(worktree_path).resolve()

    try:
        merged = merge_worktree(
            worktree_path=path,
            target_branch=target,
            workspace=repo_root,
            delete_after_merge=not keep,
        )
    except RuntimeError as e:
        console.print(f"❌ {e}", style="red", markup=False)
        raise SystemExit(1) from e

    if merged:
        console.print(f"[green]✅ Merged worktree into {target}[/]")
        if not keep:
            console.print("[dim]Worktree removed[/]")
    else:
        console.print("[red]❌ Not merged (reason above)[/]")
        raise SystemExit(1)


@worktree_group.command("cleanup")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.option(
    "--idle-days",
    type=float,
    default=7.0,
    show_default=True,
    help="Only remove worktrees with no tracked-file change in this many days",
)
def worktree_cleanup_cmd(output_json: bool, idle_days: float):
    """Remove worktrees that are merged and provably inactive.

    Ancestry alone is not evidence that a worktree is unused, so a worktree is
    only removed when its branch is merged into origin/master, it is clean, it
    is not locked, and no tracked file changed in the last --idle-days.
    """
    console = Console()
    repo_root = find_repo_root(Path.cwd())

    count = cleanup_merged_worktrees(repo_root, idle_days=idle_days)

    if output_json:
        print(json.dumps({"cleaned_up": count}, indent=2))
    else:
        if count > 0:
            console.print(f"[green]✅ Cleaned up {count} merged worktree(s)[/]")
        else:
            console.print("[dim]No merged worktrees to clean up[/]")


# Register generate-queue as a top-level subcommand
cli.add_command(generate_queue)


if __name__ == "__main__":
    cli()
