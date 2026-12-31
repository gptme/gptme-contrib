# Machine-readable output and planning

JSON output, exit codes, and `next --limit`. Back to the [README](../README.md).

## Machine-readable output

Scripts should parse `--json` rather than the rendered output, because the emoji and
formatting may change. Most commands accept `--json`, including `status`, `list`, `ready`,
`next`, `stale`, `plan`, `fetch`, `sync`, `import`, `expire`, `archive`, `lint`, `transitions` and
`edit`. `list`, `ready` and `stale` also accept `--jsonl` (one task per line).

```bash
# Is any task active?
gptodo status --json | jq -e 'any(.tasks[]; .state == "active")'

# Per-state counts
gptodo status --json | jq '.summary.by_state'
```

`status --json` returns:

```json
{
  "type": "tasks",
  "tasks": [ { "id": "...", "state": "active", "priority": "high", "...": "..." } ],
  "summary": { "total": 12, "by_state": { "active": 1, "backlog": 11 }, "issues": 0, "untracked": 0 }
}
```

With `--all`, the results are grouped under `types`, keyed by directory type, and each
group has the same `{type, tasks, summary}` shape.

### `edit --json` — mutation result

```bash
# Capture the new state after a mutation
gptodo edit my-task --set state active --json
```

Success response (exit 0):

```json
{
  "tasks": [
    {
      "id": "my-task",
      "changes": {
        "state": { "from": "backlog", "to": "active" }
      }
    }
  ],
  "exit": 0
}
```

Error response (exit 1, JSON still on stdout):

```json
{ "id": "my-task", "error": "terminal state reopen requires --force", "exit": 1 }
```

`changes` is a dict of fields that actually changed; it is empty when the edit was a
no-op (the field was already at the requested value). Human-facing warnings and
state-transition notices still go to stderr. Edit-level validation and lifecycle refusals
use the error response above; `id` is the failing task id (or the sole requested selector),
or `null` when a batch-wide refusal cannot identify one task. Click argument/option parsing
errors happen before the edit callback, exit 2, and use the usual stderr diagnostics
rather than JSON. Unexpected exceptions are not converted into refusal responses.

YAML values outside JSON's type system are normalized for the response: dates and
other non-JSON scalars become strings, non-finite floats become `"nan"`, `"inf"`, or
`"-inf"` strings, and mapping keys become strings. Finite numbers remain numbers. If distinct
keys would collide (for example, integer `1` and string `"1"`), that mapping is
represented as `{"$yaml_mapping": [[key, value], ...]}` instead, preserving every
entry in order. Keys in this pair list use the same scalar normalization, so the
response is a JSON diff, not a lossless YAML round-trip format. These conversions
apply recursively and do not change the stored frontmatter.

For a recurring task that resets on `done`, the per-task result also includes
`"recurred": true` and `"next_wait": "YYYY-MM-DD..."`.

### `add` — id echo contract

`gptodo add` prints the new task id (the filename stem) on **stdout** and the
confirmation line on **stderr**, so the id can be captured directly:

```bash
TASK_ID=$(gptodo add "My task title" </dev/null)
gptodo edit "$TASK_ID" --set priority high
```

Always pass `</dev/null` from automation to prevent stdin-read hangs.

### Exit codes

| Exit | Meaning |
|------|---------|
| 0 | Success (mutation applied, or clean no-op) |
| 1 | Refusal or not-found (invalid value, unknown field, missing task, terminal reopen without `--force`, no mutation args) |
| 2 | Click usage error (unknown option, missing argument, invalid option choice, or invalid `add` waiting options) |

`run`, `spawn`, `output` and `kill` exit 1 when the task or session does not exist.
`run` and `spawn` also exit 1 when the agent fails or cannot start, including when
`spawn` hits `--max-concurrent`. `kill` on a session that has already ended exits 0
and keeps its result.

These are expected statuses for `add`, `edit`, and `show`, not a classification of
unexpected failures: an unhandled exception can also exit 1. In particular,
`gptodo add "Later" --state waiting </dev/null` exits 2 when `--waiting-for` is
missing. Scripts can use `&&` chaining (`gptodo edit … && <next-step>`) to require
success, but must inspect diagnostics (or the `edit --json` error object) rather
than treating every nonzero status as fatal.

## Sequential planning (`next --limit`)

`ready` and a bare `next` answer a parallel question: what is unblocked right now. If task
A unblocks task B, B is invisible to both until A is done, so a deep queue can look one
task deep.

`gptodo next --limit N` answers the sequential question instead. It simulates completing
each pick in memory (task files are never written), recomputes the ready set, and lets
newly unblocked tasks join the list:

```bash
gptodo next --limit 5                 # next 5, in unblocking order
gptodo next -n 5 --order unblock      # take the task that unblocks the most first (critical path)
gptodo next --limit 5 --json          # ordered array; each item says what unblocked it
```

- **Reachability.** If fewer than N tasks are reachable, the output says so instead of
  quietly returning a short list.
- **Filters.** `--pool`, `--exclude-pool` and `--use-cache` apply at every step.
- **Cycles.** A dependency cycle ends the simulation.
- **Compatibility.** `--limit 1`, the default, gives exactly the old output, including the
  `--json` shape. In multi-task mode the JSON gains `sequence`, `order`, `requested`,
  `reachable`, `complete` and `note` keys next to `next_task` / `alternatives`.
