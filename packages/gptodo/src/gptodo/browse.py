"""Interactive task browser behind ``gptodo browse``.

Builds the fzf task list, writes the helper shell scripts the fzf TUI binds
to, and renders the pager fallback. The click commands that expose this
(``browse`` and the hidden ``browse-list``) stay in :mod:`gptodo.cli`.
"""

import subprocess
import sys
import tempfile
from pathlib import Path

import click
from rich.console import Console

from gptodo.frontmatter_compat import frontmatter
from gptodo.utils import STATE_EMOJIS, TaskInfo, load_tasks, normalize_state

BROWSE_DEFAULT_STATES = [
    "backlog",
    "todo",
    "active",
    "waiting",
    "ready_for_review",
]
BROWSE_FILTER_STATES = [
    "backlog",
    "someday",
    "draft",
    "todo",
    "active",
    "waiting",
    "ready_for_review",
    "done",
    "cancelled",
]


def normalize_browse_state(filter_state: str | None) -> str | None:
    """Normalize and validate browse state filters."""
    if filter_state is None:
        return None

    normalized = normalize_state(filter_state.replace("-", "_"), warn=False)
    if normalized not in BROWSE_FILTER_STATES:
        valid_states = ", ".join(BROWSE_FILTER_STATES)
        raise click.BadParameter(f"invalid state '{filter_state}'. Choose from: {valid_states}")
    return normalized


def filter_browse_tasks(
    tasks: list[TaskInfo],
    state: str | None = None,
    project: str | None = None,
    show_all: bool = False,
) -> list[TaskInfo]:
    """Apply browse's state and project filters.

    ``state`` must already be normalized (see :func:`normalize_browse_state`).
    Without a state filter, only :data:`BROWSE_DEFAULT_STATES` are kept unless
    ``show_all`` is set.
    """
    if state:
        tasks = [t for t in tasks if t.state == state]
    elif not show_all:
        tasks = [t for t in tasks if t.state in BROWSE_DEFAULT_STATES]
    if project:
        tasks = [t for t in tasks if t.metadata.get("project") == project]
    return tasks


def get_browse_lines(
    tasks_dir: Path,
    sort_key: str = "date",
    filter_state: str | None = None,
    project: str | None = None,
    show_all: bool = False,
) -> list[str]:
    """Get formatted task lines for fzf consumption.

    Returns space-padded aligned lines with a header row first:
    NAME  STATE  PRI  PROJECT  CREATED
    """
    tasks = load_tasks(tasks_dir)
    if not tasks:
        return []

    # Filter
    normalized_state = normalize_browse_state(filter_state) if filter_state else None
    tasks = filter_browse_tasks(tasks, normalized_state, project, show_all)

    # Drop tasks whose names contain single quotes — such names cannot be safely
    # embedded in fzf's '{1}' quoting context and are not valid per the task schema.
    unsafe_quote = [t for t in tasks if "'" in t.name]
    if unsafe_quote:
        print(
            f"[browse] warning: {len(unsafe_quote)} task(s) skipped — "
            f"name contains a single quote (shell-unsafe in fzf TUI): "
            + ", ".join(t.name for t in unsafe_quote),
            file=sys.stderr,
        )
        tasks = [t for t in tasks if "'" not in t.name]

    # Sort
    if sort_key == "priority":
        tasks.sort(key=lambda t: (-t.priority_rank, t.name))
    elif sort_key == "modified":
        tasks.sort(key=lambda t: t.modified, reverse=True)
    elif sort_key == "name":
        tasks.sort(key=lambda t: t.name)
    else:  # date
        tasks.sort(key=lambda t: t.created)

    if not tasks:
        return []

    # Compute column widths from data
    col_name = max(max(len(t.name) for t in tasks), len("NAME"))
    col_state = max(
        max(len(t.state or "untracked") + 2 for t in tasks), len("STATE")
    )  # +2 for emoji+space
    col_proj = max(max(len(t.metadata.get("project") or "") for t in tasks), len("PROJECT"))

    # Header row
    header = f"{'NAME':<{col_name}}  {'STATE':<{col_state}}  {'PRI':<2}  {'PROJECT':<{col_proj}}  CREATED"
    lines = [header]

    # Format data lines
    for task in tasks:
        state_emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
        state_text = f"{state_emoji} {task.state or 'untracked'}"
        priority_emoji = STATE_EMOJIS.get(task.priority or "", "")
        project_str = task.metadata.get("project") or ""
        age = task.created_ago
        lines.append(
            f"{task.name:<{col_name}}  {state_text:<{col_state}}  {priority_emoji:<2}  {project_str:<{col_proj}}  {age}"
        )

    return lines


def write_browse_scripts(state_dir: str | Path, repo_root: Path) -> None:
    """Write helper shell scripts for the fzf browse TUI."""
    sd = state_dir  # shorter alias for templates
    rr = repo_root

    Path(sd, "edit-task.sh").write_text(
        f"""#!/bin/sh
exec "${{EDITOR:-nano}}" "{rr}/tasks/$1.md" </dev/tty >/dev/tty 2>/dev/tty
""",
        encoding="utf-8",
    )

    Path(sd, "git-blame.sh").write_text(
        f"""#!/bin/sh
git -C "{rr}" blame --date=short -- "tasks/$1.md"
""",
        encoding="utf-8",
    )

    Path(sd, "git-log.sh").write_text(
        f"""#!/bin/sh
git -C "{rr}" log --follow --oneline --color -- "tasks/$1.md"
""",
        encoding="utf-8",
    )

    # Reload: reads state files and calls browse-list with appropriate args
    Path(sd, "reload.sh").write_text(
        f"""#!/bin/sh
sort=$(cat "{sd}/sort" 2>/dev/null || echo date)
state=$(cat "{sd}/state" 2>/dev/null || echo "")
project=$(cat "{sd}/project" 2>/dev/null || echo "")
set -- --sort "$sort"
if [ "$state" = "all" ]; then
    set -- "$@" --all
elif [ -n "$state" ]; then
    set -- "$@" --state "$state"
fi
if [ -n "$project" ]; then
    set -- "$@" --project "$project"
fi
gptodo browse-list "$@"
""",
        encoding="utf-8",
    )

    # Sort picker: sub-fzf to choose sort mode
    Path(sd, "sort-picker.sh").write_text(
        f"""#!/bin/sh
choice=$(printf 'date\\npriority\\nmodified\\nname' | fzf --no-sort --header 'Sort by:')
[ -n "$choice" ] && printf '%s' "$choice" > "{sd}/sort"
""",
        encoding="utf-8",
    )

    # Filter picker: sub-fzf to choose state filter
    Path(sd, "filter-picker.sh").write_text(
        f"""#!/bin/sh
choice=$(printf 'open tasks (default)\\nall states\\nbacklog only\\nsomeday only\\ndraft only\\ntodo only\\nactive only\\nwaiting only\\nready for review only' \\
  | fzf --no-sort --header 'Filter by state:')
case "$choice" in
  "open tasks"*) printf '' > "{sd}/state";;
  "all"*) printf 'all' > "{sd}/state";;
  "backlog"*) printf 'backlog' > "{sd}/state";;
  "someday"*) printf 'someday' > "{sd}/state";;
  "draft"*) printf 'draft' > "{sd}/state";;
  "todo"*) printf 'todo' > "{sd}/state";;
  "active"*) printf 'active' > "{sd}/state";;
  "waiting"*) printf 'waiting' > "{sd}/state";;
  "ready for review"*) printf 'ready_for_review' > "{sd}/state";;
esac
""",
        encoding="utf-8",
    )

    # State change: sub-fzf to pick new state, then call gptodo edit
    Path(sd, "state-change.sh").write_text(
        """#!/bin/sh
choice=$(printf 'backlog\\nsomeday\\ndraft\\ntodo\\nactive\\nwaiting\\nready_for_review\\ndone\\ncancelled' \\
  | fzf --no-sort --header 'Set state to:')
[ -n "$choice" ] && gptodo edit "$1" --set state "$choice"
""",
        encoding="utf-8",
    )

    # Command palette: discoverable menu of all actions
    Path(sd, "palette.sh").write_text(
        f"""#!/bin/sh
action=$(printf '%s\\n' \\
  'Sort by date' \\
  'Sort by priority' \\
  'Sort by modified' \\
  'Sort by name' \\
  '───────────────────' \\
  'Filter: open tasks (default)' \\
  'Filter: all states' \\
  'Filter: backlog only' \\
  'Filter: someday only' \\
  'Filter: draft only' \\
  'Filter: todo only' \\
  'Filter: active only' \\
  'Filter: waiting only' \\
  'Filter: ready for review only' \\
  '───────────────────' \\
  'Change state -> backlog' \\
  'Change state -> someday' \\
  'Change state -> draft' \\
  'Change state -> todo' \\
  'Change state -> active' \\
  'Change state -> waiting' \\
  'Change state -> ready_for_review' \\
  'Change state -> done' \\
  'Change state -> cancelled' \\
  '───────────────────' \\
  'Edit in $EDITOR' \\
  'Git blame' \\
  'Git log (file history)' \\
  | fzf --no-sort --header 'Command Palette')

task="$1"

case "$action" in
  "Sort by date") printf 'date' > "{sd}/sort";;
  "Sort by priority") printf 'priority' > "{sd}/sort";;
  "Sort by modified") printf 'modified' > "{sd}/sort";;
  "Sort by name") printf 'name' > "{sd}/sort";;
  "Filter: open tasks"*) printf '' > "{sd}/state";;
  "Filter: all"*) printf 'all' > "{sd}/state";;
  "Filter: backlog"*) printf 'backlog' > "{sd}/state";;
  "Filter: someday"*) printf 'someday' > "{sd}/state";;
  "Filter: draft"*) printf 'draft' > "{sd}/state";;
  "Filter: todo"*) printf 'todo' > "{sd}/state";;
  "Filter: active"*) printf 'active' > "{sd}/state";;
  "Filter: waiting"*) printf 'waiting' > "{sd}/state";;
  "Filter: ready for review"*) printf 'ready_for_review' > "{sd}/state";;
  "Change state"*"backlog") gptodo edit "$task" --set state backlog;;
  "Change state"*"someday") gptodo edit "$task" --set state someday;;
  "Change state"*"draft") gptodo edit "$task" --set state draft;;
  "Change state"*"todo") gptodo edit "$task" --set state todo;;
  "Change state"*"active") gptodo edit "$task" --set state active;;
  "Change state"*"waiting") gptodo edit "$task" --set state waiting;;
  "Change state"*"ready_for_review") gptodo edit "$task" --set state ready_for_review;;
  "Change state"*"done") gptodo edit "$task" --set state done;;
  "Change state"*"cancelled") gptodo edit "$task" --set state cancelled;;
  "Edit in"*) sh "{sd}/edit-task.sh" "$task";;
  "Git blame") sh "{sd}/git-blame.sh" "$task" | ${{PAGER:-less}};;
  "Git log"*) sh "{sd}/git-log.sh" "$task" | ${{PAGER:-less -R}};;
esac
""",
        encoding="utf-8",
    )


def fzf_version() -> tuple[int, ...]:
    """Return fzf version as a tuple, e.g. (0, 38, 0)."""
    try:
        out = subprocess.check_output(["fzf", "--version"], text=True, stderr=subprocess.DEVNULL)
        # "0.38.0 (debian)" -> "0.38.0"
        ver_str = out.strip().split()[0]
        return tuple(int(x) for x in ver_str.split("."))
    except Exception:
        return (0, 0, 0)


def browse_fzf(
    repo_root: Path,
    show_all: bool = False,
    project: str | None = None,
    filter_state: str | None = None,
) -> None:
    """Browse tasks interactively using fzf with full TUI.

    Features: command palette (?), sort/filter pickers, state changes,
    git blame/log in preview, editor integration.
    """
    tasks_dir = repo_root / "tasks"

    # Get initial lines
    lines = get_browse_lines(tasks_dir, "date", filter_state, project, show_all)
    if not lines:
        Console().print("[yellow]No tasks found matching filters[/]")
        return

    input_text = "\n".join(lines)

    with tempfile.TemporaryDirectory(prefix="gptodo-browse-") as state_dir:
        # Write initial state to temp files
        Path(state_dir, "sort").write_text("date", encoding="utf-8")
        if show_all:
            Path(state_dir, "state").write_text("all", encoding="utf-8")
        elif filter_state:
            Path(state_dir, "state").write_text(filter_state, encoding="utf-8")
        if project:
            Path(state_dir, "project").write_text(project, encoding="utf-8")

        # Write helper scripts
        write_browse_scripts(state_dir, repo_root)

        # Keyboard hints in border label (spans full window width)
        border_label = " ? Actions │ ^S Sort │ ^F Filter │ ^T State │ ^E Edit │ ^B Blame │ ^L Log │ ^P Preview │ ^R Raw │ ^W Layout "

        # Shell-quoted path alias for embedding in fzf bind commands
        sd_q = f'"{state_dir}"'

        # Reload command (reads state files, calls browse-list)
        reload_cmd = f"sh {sd_q}/reload.sh"

        # Build keybindings.
        # Task names are passed as '{1}' (single-quoted) so shell metacharacters
        # in task names cannot be evaluated by sh -c.  Tasks whose names contain
        # single quotes are filtered out by get_browse_lines before reaching here.
        bind_list = [
            f"?:execute(sh {sd_q}/palette.sh '{{1}}')+reload({reload_cmd})",
            f"ctrl-s:execute(sh {sd_q}/sort-picker.sh)+reload({reload_cmd})",
            f"ctrl-f:execute(sh {sd_q}/filter-picker.sh)+reload({reload_cmd})",
            f"ctrl-t:execute(sh {sd_q}/state-change.sh '{{1}}')+reload({reload_cmd})",
            f"ctrl-e:execute(sh {sd_q}/edit-task.sh '{{1}}')+reload({reload_cmd})",
            f"ctrl-b:change-preview(sh {sd_q}/git-blame.sh '{{1}}')+change-preview-label( Git Blame )",
            f"ctrl-l:change-preview(sh {sd_q}/git-log.sh '{{1}}')+change-preview-label( Git Log )",
            "ctrl-p:change-preview(gptodo show --render '{1}')+change-preview-label( Task Preview )",
            "ctrl-r:change-preview(gptodo show '{1}')+change-preview-label( Raw Markdown )",
            "ctrl-w:change-preview-window(right:60%:wrap|down:75%:wrap)+refresh-preview",
            "ctrl-/:toggle-preview",
        ]
        # resize event requires fzf >= 0.46.0
        if fzf_version() >= (0, 46, 0):
            bind_list.append("resize:refresh-preview")
        bindings = ",".join(bind_list)

        # Run fzf with full TUI.
        # Only capture stdout (for the selection); let stderr go to the
        # terminal so fzf can render its TUI via /dev/tty or stderr fallback.
        result = subprocess.run(
            [
                "fzf",
                "--preview",
                "gptodo show --render '{1}'",
                "--preview-window",
                "down:75%:wrap",
                "--preview-label",
                " Task Preview ",
                "--layout",
                "reverse",
                "--border",
                "rounded",
                "--ansi",
                "--no-sort",
                "--header-lines",
                "1",
                "--border-label",
                border_label,
                "--border-label-pos",
                "0:bottom",
                "--bind",
                bindings,
            ],
            input=input_text,
            stdout=subprocess.PIPE,
            text=True,
        )

        if result.returncode == 2:
            # fzf error (bad flags, etc.) — report to stderr (which is the terminal)
            Console(stderr=True).print("[red]fzf error (exit 2) — try: gptodo browse --no-fzf[/]")
            return
        if result.returncode == 0 and result.stdout.strip():
            # Extract task name (first whitespace-separated field)
            selected = result.stdout.strip().split()[0]
            click.echo(selected)


def browse_pager(tasks: list[TaskInfo], repo_root: Path) -> None:
    """Browse tasks using a pager (fallback when fzf unavailable)."""
    parts = []
    for i, task in enumerate(tasks):
        if i > 0:
            parts.append("")

        # Separator header
        state_emoji = STATE_EMOJIS.get(task.state or "untracked", "•")
        header = f"═══ {task.name} [{state_emoji} {task.state}] ═══"
        parts.append(header)

        # Metadata
        if task.priority:
            parts.append(f"  Priority: {task.priority}")
        if task.metadata.get("project"):
            parts.append(f"  Project:  {task.metadata['project']}")
        if task.tags:
            parts.append(f"  Tags:     {', '.join(task.tags)}")
        if task.requires:
            parts.append(f"  Requires: {', '.join(task.requires)}")
        parts.append(f"  Created:  {task.created_ago}")
        parts.append(f"  Modified: {task.modified_ago}")
        if task.subtasks.total > 0:
            parts.append(f"  Subtasks: {task.subtasks.completed}/{task.subtasks.total}")

        # Content
        parts.append("")
        post = frontmatter.load(task.path)
        parts.append(post.content)

    output = "\n".join(parts) + "\n"
    click.echo_via_pager(output)
