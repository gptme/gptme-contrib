# Waiting: typed gates, watching and triage

For workspaces with many waiting tasks. One waiting task needs only `waiting_for:` or `wait:`. Back to the [README](../README.md).

## Typed wait gates

A free-text `waiting_for` can wait forever: nothing reads it as a contract. A
`gate` block states what the task waits on, who must act and what happens at
the deadline:

```yaml
state: waiting
gate:
  kind: decision          # decision | pr | issue | task | time | event
  actor: erik             # who must act; gate_actor(meta) == "erik" is the predicate
  question: "Rotate the API key now? y/n"
  default: "rotate on the deadline"
  deadline: 2026-11-26T18:00:00+00:00
  on_timeout: escalate    # default | escalate | drop
  reversible: false       # false forbids on_timeout: default
```

- `kind` is a closed set. `pr`, `issue`, `task` and `time` gates are derived
  from `ref`/`deadline` (`gptodo.gate.derived_probe`; a `task` gate must also
  be in the effective dependencies: nonempty `requires`, otherwise `depends`),
  so an authored `probe:` next to them is refused. `event`
  is the only kind that takes an authored probe.
- `decision` gates need `actor`, `question`, `default`, `deadline`,
  `on_timeout` and `reversible`. An irreversible gate never auto-applies its
  default.
- The deadline may be pushed later once. The first push records
  `original_deadline` (stamped automatically by `mutate_task`/`gptodo edit`);
  a second push is refused. Bringing the deadline forward (even before the
  original date) keeps that historical stamp. A deadline cannot be removed
  while the gate keeps its kind and ref. Escalate or drop instead.

The schema is checked by `gptodo check` and on every write through the shared
lifecycle. Existing malformed gates do not block unrelated edits, but a write
cannot introduce a new gate error.

### Waiting on a gate in-session: `gptodo gate watch`

`gptodo gate watch <task-id> [--timeout 2h] [--interval 60]` blocks until the
task's wait condition resolves, then prints what resolved and exits 0. It uses
the same probe as the gate checker. In order:

1. `pr`, `issue` and `time` gates use the derived probe.
2. `task` gates wait for every effective dependency (nonempty `requires`,
   otherwise `depends`) to be `done` or `cancelled`. A dependency written as a
   GitHub or Linear URL resolves when that issue is closed or its PR is merged.
3. `event` gates (or a task with no gate) run the authored `probe:` command.
4. Otherwise, structured `waiting_for` conditions are checked.

An unreachable API, a failing or timed-out probe, or a missing dependency
counts as still waiting, never as resolved. The command exits 0 on the first
resolution (the point of a background watch is to wake the session), 124 on
timeout, and 2 when the task has no checkable condition. It runs one probe per
interval, never stacking them, so a shared GitHub token is not hammered. A
single probe that itself takes longer than `--interval` (a `gh` call against an
unreachable API can spend up to 60 s) is not interrupted, so `--interval` is a
lower bound on the spacing, not a hard cap. The same applies to `--timeout`: it
is checked between probes, so a probe already in flight can overrun it by up to
that probe's own 60 s limit. With `--follow` it instead prints
each state change and keeps watching until the timeout, still exiting 0 if the
probe resolved at any point; `--once` remains accepted as a deprecated alias
for the default behaviour.

To wait on a gate in a session, run it as a background task. The harness wakes
the session when the command exits:

```bash
# Claude Code: Bash(run_in_background=true); gptme: background shell
gptodo gate watch my-task --timeout 2h
```

### Sweeping every gate: `gptodo gate sweep`

`gptodo gate sweep [--apply]` evaluates every `state: waiting` task once, so a
workspace can put one command on a timer instead of writing its own evaluator:

- `pr`/`issue` gates resolve through one batched GraphQL query (a PR when
  merged or closed, an issue when closed); `time` gates at the deadline;
  `task` gates as in `gate watch`; `event` gates through the authored `probe:`.
  Event, task-dependency and legacy checks run at most once per
  `--event-interval` (default 15m, `--force` ignores it). Only typed `pr`/`issue`
  refs are batched; dependency URLs and legacy conditions may make individual
  requests, bounded by that interval.
  `decision` gates are only resolved by someone editing the task.
- With `--apply`, a resolved gate releases the task to `todo`. A deadline that
  passed unresolved runs `on_timeout`: `default` releases a `reversible: true`
  gate with the default as `next_action` (otherwise it escalates); `escalate`
  stamps `gate.escalated` and reports the task once, after which the owner
  decides; `drop` cancels the task with a notice appended to its body.
- A gate belongs to one waiting spell. When the task leaves `waiting`, by the sweep
  or by an edit, `gate:` is removed along with `waiting_for`, and so is the `probe:`
  of an `event` gate. A gate written later
  is a new one, with its own single deadline push.
- Without `--apply` nothing in `tasks/` is written; planned actions are shown.
- Ungated waiting tasks are evaluated and reported, never released.
- Applying an action compares the evaluated metadata with the fresh file under
  the mutation lock. A concurrent edit aborts the action with an error receipt;
  the next sweep must evaluate the changed task. Body-only edits are preserved.

Every evaluation writes a receipt (`last_checked`, `result`, `source`,
`next_eligible`, planned/applied action) to `state/gate-receipts.json` next to
`tasks/` (override with `GPTODO_GATE_RECEIPTS`). `gptodo show`, `explain` and
`check-waiting` display it, and a gated waiting task never swept says so.
`--json` prints the receipts.

An optional `value:` block (`kind: revenue|risk|legal|public|unblocks|internal`,
`note`) records why a task matters, separately from how stale it is; `gptodo
check` validates it and `gptodo lint` accepts it as a known field.

### Auditing waiting stock: `gptodo triage`

`gptodo triage [--json]` is report-only: no probes, network requests, task
writes or receipt writes. Run `gate sweep` first to refresh remote evidence.
It reports resolved typed refs from matching stored receipts, locally terminal
dependencies, gate deadlines passed without a subsequent receipt, and tasks
with `waiting_spell_count >= 3`. The last is a repeated-parking hint, **not**
proof that a deadline was pushed three times: there is no deadline-edit counter.
URL dependencies are unknown to this offline audit. A stored result is historical
evidence, not a live check, and a receipt for a different ref is ignored.

`gptodo lint` warns when a waiting task has no gate, probe, dependency, `wait:`
floor or checkable `waiting_for` (a structured `{type, ref}` condition or the
id of an existing task). Prose such as `waiting_for: maintainer reply`, or a
one-word `waiting_for: erik`, does not count: the sweep reports it as
uncheckable, so give it a `decision` gate or a `gate.deadline`. Top-level
`ref:`/`deadline:` are not read either; use `gate.ref`/`gate.deadline`. It also
warns that the shared sweep does not consume `review_by`; use
`gate.deadline`/`on_timeout` or retain a workspace consumer. These are warnings
rather than schema errors, so existing stocks can migrate without breaking
normal task mutations (`--strict` makes warnings fail). Since these
waiting-stock checks were added, `gptodo lint --strict` (and a hook that runs
it) exits non-zero for a stock of prose-only waiting tasks that it accepted
before; fix the waits or drop `--strict`.
