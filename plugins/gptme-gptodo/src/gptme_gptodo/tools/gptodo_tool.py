"""
gptodo delegation tool for gptme.

Provides Python functions for the coordinator agent to delegate work
to subagents without needing shell access. Wraps gptodo CLI commands.

This enables the "autonomous-team" pattern where the top-level agent
uses only delegation tools (gptodo + save) and cannot directly execute
shell commands or modify code.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import textwrap
from pathlib import Path

from gptme.tools.base import ToolSpec

logger = logging.getLogger(__name__)


def _find_gptme_contrib_root() -> Path | None:
    """Find gptme-contrib root by walking up from this file."""
    for parent in Path(__file__).resolve().parents:
        if parent.name == "gptme-contrib":
            return parent
    return None


def _check_gptodo_available() -> bool:
    """Check if gptodo CLI is available."""
    if shutil.which("gptodo") is not None:
        return True

    contrib_root = _find_gptme_contrib_root()
    if contrib_root is None:
        return False

    gptodo_pkg = contrib_root / "packages" / "gptodo"
    return gptodo_pkg.exists() and shutil.which("uv") is not None


def _call_gptodo(
    *args: str, body: str | None = None, timeout: int | None = 30
) -> tuple[bool | None, str]:
    """Run a gptodo CLI command in the current directory.

    Returns success and output (with stderr after a failure). Success is None
    on a wrapper timeout: the CLI's agent may still be running.
    """
    if shutil.which("gptodo") is not None:
        cmd = ["gptodo", *args]
    else:
        contrib_root = _find_gptme_contrib_root()
        gptodo_pkg = (contrib_root / "packages" / "gptodo") if contrib_root else None
        if not (gptodo_pkg and gptodo_pkg.exists() and shutil.which("uv") is not None):
            return False, (
                "Error: gptodo CLI not found. Install with: uv pip install gptodo\n"
                "Or ensure gptme-contrib is present with packages/gptodo and uv is available."
            )
        # --project, not cwd: gptodo finds the tasks through the current directory.
        cmd = [
            "uv",
            "run",
            "--project",
            str(gptodo_pkg),
            "python3",
            "-m",
            "gptodo",
            *args,
        ]

    try:
        result = subprocess.run(
            cmd,
            # Never inherit stdin: `gptodo add` reads a task body from it.
            input=body or "",
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return None, f"Error: gptodo command timed out after {e.timeout}s"
    except Exception as e:
        return False, f"Error running gptodo: {e}"

    output = result.stdout.strip()
    if result.returncode != 0 and result.stderr:
        output += f"\nError: {result.stderr.strip()}"
    return result.returncode == 0, output


def _run_gptodo(*args: str, timeout: int | None = 30) -> str:
    """Run a gptodo CLI command and return output."""
    return _call_gptodo(*args, timeout=timeout)[1]


def _title_from_prompt(prompt: str) -> str:
    """The first line of the prompt, short enough for a task title."""
    lines = prompt.strip().splitlines()
    return textwrap.shorten(lines[0], width=80, placeholder="...") if lines else ""


def delegate(
    prompt: str,
    task_id: str | None = None,
    backend: str = "gptme",
    agent_type: str = "execute",
    timeout: int = 600,
    background: bool = True,
) -> str:
    """Delegate a task to a subagent.

    Spawns a new agent to work on the given task. The subagent runs
    independently with its own context window.

    Args:
        prompt: Clear description of what the subagent should do.
            Include specific files, goals, and success criteria.
        task_id: Optional task ID to associate with the agent.
            If None, a task is created from the prompt.
        backend: Agent backend to use ('gptme' or 'claude').
        agent_type: Type of agent ('execute', 'plan', 'explore', 'general').
        timeout: Maximum time in seconds for the agent (default: 600; 0 disables it).
        background: If True, spawn in background (default). If False, run
            in foreground and wait for completion.

    Returns:
        Status message with session ID for tracking.

    Example:
        >>> delegate("Fix the failing test in tests/test_auth.py by updating the mock")
        'Created task: fix-the-failing-test-...\\n...Agent spawned: agent_abc123...'
        >>> delegate("Analyze the codebase structure", agent_type="explore")
        'Created task: analyze-the-codebase-structure\\n...Agent spawned: agent_def456...'
    """
    if backend not in ("gptme", "claude"):
        return f"Error: unknown backend {backend!r}: use 'gptme' or 'claude'"
    if agent_type not in ("execute", "plan", "explore", "general"):
        return (
            f"Error: unknown agent_type {agent_type!r}: "
            "use 'execute', 'plan', 'explore' or 'general'"
        )
    created = ""
    if not task_id:
        title = _title_from_prompt(prompt)
        if not title:
            return "Error: the prompt is empty"
        # Waiting, not active: `gptodo next` and `gptodo loop` offer active tasks to others.
        ok, output = _call_gptodo(
            "add",
            "--state",
            "waiting",
            "--waiting-for",
            "the agent it was delegated to",
            "--body-stdin",
            # The prompt is free text for an agent, even if it opens with a `---` block.
            "--allow-frontmatter-body",
            "--",
            title,
            body=prompt,
        )
        if not ok:
            return output
        task_id = output
        created = f"Created task: {task_id}\n"
        # Bare digits are CLI row selectors, not names of the file just created.
        if task_id.rsplit(":", 1)[-1].isdigit():
            task_id += ".md"

    ok, output = _call_gptodo(
        "spawn" if background else "run",
        f"--prompt={prompt}",
        "--backend",
        backend,
        "--type",
        agent_type,
        "--timeout",
        str(timeout),
        "--",
        task_id,
        timeout=timeout + 30 if timeout > 0 else None,
    )
    if created and ok is None:
        output += (
            f"\nThe task {task_id!r} is still waiting: its agent may still be running. "
            "Check list_agents() and its output before retrying or requeuing."
        )
    elif created and not ok and not background:
        # A foreground run fails after the agent ran as well, and it may have
        # changed files: the coordinator decides whether the task is retried.
        output += (
            f"\nThe task {task_id!r} is still waiting: its agent may have made partial "
            "changes. Inspect them before retrying or requeuing."
        )
    elif created and not ok:
        # A refused spawn started no agent, so the task must not stay hidden as waiting.
        moved, error = _call_gptodo(
            "edit", task_id, "--set", "state", "backlog", "--set", "waiting_for", "none"
        )
        if moved:
            output += "\nThe task is in the backlog."
        else:
            output += f"\nThe task is still waiting, move it to the backlog: {error}"
        output += f" To retry, pass task_id={task_id!r}."
    return created + output


def check_agent(session_id: str) -> str:
    """Check the status of a delegated agent.

    Args:
        session_id: The session ID returned by delegate().

    Returns:
        The agent's task, its status and its output so far.

    Example:
        >>> check_agent("agent_abc123")
        'Session: agent_abc123\\nTask: fix-tests\\nStatus: completed\\n...'
    """
    return _run_gptodo("output", "--", session_id)


def list_agents() -> str:
    """List all active and recent agent sessions.

    Returns:
        JSON list of agent sessions with status, task and start time.

    Example:
        >>> list_agents()
        '[{"session_id": "agent_abc123", "task_id": "fix-tests", "status": "completed", ...}]'
    """
    return _run_gptodo("sessions", "--json")


def list_tasks(state: str = "active") -> str:
    """List tasks in the workspace.

    Args:
        state: A task state such as 'backlog', 'waiting' or 'done', or 'all'.
            'active' (default) lists the open work: backlog, todo and active.

    Returns:
        List of tasks with their status and priority.

    Example:
        >>> list_tasks()
        'Active tasks:\\n  fix-auth-bug (high) - Fix authentication...'
    """
    # --limit 0: this tool hands the whole listing to the agent, so keep the
    # unbounded behaviour that `gptodo list` has by default for machine use.
    args = ["list", "--limit", "0"]
    if state == "active":
        return _run_gptodo(*args, "--active-only")
    if state == "all":
        return _run_gptodo(*args)

    # gptodo reads the old names 'new' and 'paused' as backlog.
    wanted = "backlog" if state in ("new", "paused") else state
    states = (
        "backlog",
        "todo",
        "active",
        "waiting",
        "ready_for_review",
        "draft",
        "someday",
        "done",
        "cancelled",
        "expired",
    )
    if wanted not in states:
        return (
            f"Error: unknown task state {state!r}. "
            f"Valid states: {', '.join(states)}, all (aliases: new, paused)."
        )

    # The CLI has no --state option.
    ok, output = _call_gptodo("list", "--json", "--pool", "all")
    if not ok:
        return output
    tasks = [t for t in json.loads(output)["tasks"] if t["state"] == wanted]
    lines = [
        f"{t['store'] + ':' if t.get('store') else ''}{t['name']} "
        f"({t['priority'] or 'no priority'})"
        for t in tasks
    ]
    return "\n".join([f"{len(tasks)} {wanted} tasks", *lines])


def task_status(compact: bool = True) -> str:
    """Get overview of all task statuses.

    Args:
        compact: If True, show compact summary (default).

    Returns:
        Task status overview.

    Example:
        >>> task_status()
        'Tasks: 3 active, 5 done, 2 new'
    """
    args = ["status"]
    args.append("--compact" if compact else "--full")
    return _run_gptodo(*args)


def add_task(
    title: str,
    description: str = "",
    priority: str = "medium",
    task_type: str = "action",
) -> str:
    """Create a new task.

    Args:
        title: Short title for the task.
        description: Detailed description of what needs to be done.
        priority: Task priority ('low', 'medium', 'high').
        task_type: Task type ('action' for single-step, 'project' for multi-step).

    Returns:
        Confirmation with the created task ID.

    Example:
        >>> add_task("Fix auth bug", "The login endpoint returns 500", priority="high")
        'Created task: fix-auth-bug'
    """
    args = ["add", "--priority", priority, "--type", task_type]
    if description:
        args.append("--body-stdin")
    ok, output = _call_gptodo(*args, "--", title, body=description)
    return f"Created task: {output}" if ok else output


instructions = """\
Use these Python functions to delegate work to subagents and manage tasks.

**You are a COORDINATOR agent.** Your role is to:
1. Break down complex work into focused subtasks
2. Delegate each subtask to a specialized subagent
3. Monitor progress and synthesize results
4. Write the session journal with full context

**Available functions:**

```python
# Delegate work to a subagent
delegate(prompt, task_id=None, backend="gptme", agent_type="execute", timeout=600, background=True)

# Check agent status and read its output
check_agent(session_id)

# List all agents
list_agents()

# Task management
list_tasks(state="active")
task_status(compact=True)
add_task(title, description="", priority="medium", task_type="action")
```

**Delegation best practices:**
- Write clear, specific prompts with file paths and success criteria
- Use `agent_type="execute"` for code changes, `"explore"` for research
- Use `background=True` (default) for parallel work
- Use `background=False` to wait for the agent, then read its result with `check_agent`
- `delegate` without `task_id` creates a waiting task, which stays open until someone closes it
- Check agent status before synthesizing results
- Background failures do not requeue tasks: inspect partial work before retrying
- Use `list_tasks("waiting")` to see delegated tasks, including failed attempts
- To retry a failed agent, reuse its `task_id` from `list_agents()` in `delegate`
- For numeric task names, use `123.md` or `work:123.md`; bare numbers select CLI rows
- A CLI timeout is an unknown outcome: its agent may still be running; check before retrying
- `timeout=0` disables the agent timeout and the enclosing CLI call's deadline

**Example workflow:**
```python
# 1. Check what needs doing
task_status()

# 2. Delegate focused subtasks
s1 = delegate("Fix the failing test in tests/test_auth.py by updating the mock setup")
s2 = delegate("Add type hints to src/auth/handler.py", agent_type="execute")

# 3. Check progress
check_agent("agent_abc123")
list_agents()
```
"""

examples = """\
### Delegate a task to a subagent

> User: fix the failing tests and update docs
> Assistant: I'll delegate these as separate focused tasks.
```ipython
result = delegate("Fix failing test in tests/test_auth.py - update mock to match new API response format", agent_type="execute")
print(result)
```
> System: ✓ Agent spawned: agent_a1b2c3
> Assistant: Now the documentation update:
```ipython
result = delegate("Update README.md authentication section to reflect new OAuth2 flow", agent_type="execute")
print(result)
```
> System: ✓ Agent spawned: agent_d4e5f6
> Assistant: Both tasks delegated. Let me check their progress:
```ipython
print(list_agents())
```

### Check agent status

> User: how's the work going?
> Assistant: Let me check on the agents:
```ipython
print(check_agent("agent_a1b2c3"))
```
"""


tool = ToolSpec(
    name="gptodo",
    desc="Delegate work to subagents and manage tasks (coordinator mode)",
    instructions=instructions,
    examples=examples,
    functions=[
        delegate,
        check_agent,
        list_agents,
        list_tasks,
        task_status,
        add_task,
    ],
    available=_check_gptodo_available,
)
