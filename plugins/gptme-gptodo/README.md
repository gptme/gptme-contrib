# gptme-gptodo

**A gptme plugin for running a "coordinator" agent that delegates work to sub-agents
through [gptodo](../../packages/gptodo/README.md).** It exposes the gptodo CLI as a few
Python functions, so the top-level agent can hand out tasks and track them instead of
editing code itself.

**Status:** experimental. It is a thin wrapper around the `gptodo` CLI. For
everyday task management, use the `gptodo` CLI directly from the agent's shell. This
plugin is only needed for coordinator-only setups.

## What it provides

A gptme tool named `gptodo` that registers these functions in gptme's Python (`ipython`)
tool:

| Function | Runs |
|----------|------|
| `delegate(prompt, task_id=None, backend="gptme", agent_type="execute", timeout=600, background=True)` | `gptodo spawn <task_id> --prompt ...` in the background or `gptodo run ...` in the foreground. Without `task_id` it first creates a task from the prompt, in state `waiting` so that `gptodo next` and `gptodo loop` don't offer it to another agent. `backend` is `gptme` or `claude`. `agent_type` is `general`, `explore`, `plan` or `execute`. |
| `check_agent(session_id)` | `gptodo output <session_id>`: status and output |
| `list_agents()` | `gptodo sessions --json` |
| `list_tasks(state="active")` | `gptodo list`, plus `--active-only` when `state="active"`. Other valid states list only tasks in that state; `"all"` lists everything. Unknown states return an error. |
| `task_status(compact=True)` | `gptodo status --compact`, or `--full` when `compact=False` |
| `add_task(title, description="", priority="medium", task_type="action")` | `gptodo add --priority ... --type ... <title>`, with the description as the task body |

The tool also gives the model instructions for working as a coordinator: break the work
down, delegate focused sub-tasks, monitor them, then synthesize the results.

With named task stores (`GPTODO_TASKS_PATH`), filtered listings and delegated
sessions retain `store:task-id` identities. Delegation resolves the task in its
owning store but runs the agent and keeps its session in the caller's workspace,
so `list_agents()` and `check_agent()` still find it there.

## Requirements

- gptme
- One of:
  - the `gptodo` CLI on `PATH` (see [gptodo's install section](../../packages/gptodo/README.md#install))
  - this plugin running from a gptme-contrib checkout with `uv` available, in which case
    it falls back to `uv run python3 -m gptodo` inside `packages/gptodo`

  If neither is found, the tool reports itself as unavailable.
  Use the CLI from the same gptme-contrib revision as this plugin:
  `task_status(compact=False)` requires a CLI that supports `status --full`.
- For background delegation, everything `gptodo spawn` needs: `tmux` and the chosen
  backend CLI (`gptme` or `claude`).

## Install

Point gptme at the plugin directory and enable it in `gptme.toml`:

```toml
[plugins]
paths = ["path/to/gptme-contrib/plugins/gptme-gptodo"]
enabled = ["gptme_gptodo"]
```

The package also registers a `gptme.plugins` entry point (`gptme_gptodo`), so installing
it into the same environment as gptme works as well.

## Usage

The functions are called from Python code blocks, so enable the `ipython` tool alongside
this one:

```bash
gptme --tools gptodo,ipython,save "coordinate work on project X"
```

Example of what the coordinator runs:

```python
task_status()
delegate("Fix the failing test in tests/test_auth.py by updating the mock",
         agent_type="execute")
list_agents()
check_agent("agent_a1b2c3d4")
```

From a shell, `gptodo sessions`, `gptodo output <session_id>` and
`gptodo kill <session_id>` work on the same sessions.

### After an agent ends

A background spawn only confirms that the agent started. Check `list_agents()` and
`check_agent(session_id)` for its eventual result. A failed or killed agent can have
made partial changes; it does **not** automatically requeue its task. The task stays
`waiting` and is visible in `list_tasks("waiting")`, but not in the default active
queue. The coordinator must inspect the output and any changes before deciding
what to do next:

- To retry, call `delegate("Retry after inspecting the partial work", task_id="the-task-id")`.
  Use the `task_id` in `list_agents()`; this reuses the task instead of creating another.
  For a numeric task name, use the explicit filename (`123.md` or `work:123.md`):
  a bare number is a CLI row selector, not an unambiguous filename.
- To return it to the shared queue, run
  `gptodo edit the-task-id --set state backlog --set waiting_for none`.
- To finish it, verify the result and close the task through the normal task workflow.

If a background spawn is refused, no agent ran: `delegate` tries to return a task it
just created to the backlog and reports whether that succeeded. A foreground run
that fails may have made partial changes, so its task stays waiting like a failed
background agent. An unknown `backend` or `agent_type` is refused before a task is
made. A timeout of the enclosing CLI call is an unknown outcome instead:
its agent may still be running, so the task stays waiting and the coordinator
must check it before retrying or requeuing. `timeout=0` disables both the agent
timeout and the enclosing call's deadline. Background failures after a successful
spawn require the explicit coordinator decision above. Successful agents do not
automatically close tasks either.

## See also

- [gptodo](../../packages/gptodo/README.md): the task CLI this plugin wraps, including the
  task file format, states, and the full command reference.
- [docs/DESIGN-multi-agent-coordination.md](docs/DESIGN-multi-agent-coordination.md): the
  original design notes for multi-agent coordination on top of gptodo (draft, partly
  implemented).
- [gptme-agent-template](https://github.com/gptme/gptme-agent-template): an agent workspace
  that uses gptodo for task management.
