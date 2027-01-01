# gptme-coordination

Serverless coordination for multiple agents (or parallel sessions of one agent)
sharing a machine or filesystem: atomic work claims so two agents don't grab the
same task, an append-only message bus, a TTL'd fact bus, and a durable event
queue — all in one SQLite file, no server.

**Status:** experimental (`0.1.0`, alpha), stdlib-only. Used to coordinate
parallel autonomous agent sessions; the schema and CLI may still change.

## Why

Once you run more than one agent session at a time, they start duplicating work
and clobbering each other. This package gives them cheap shared primitives:

- **Work claims** — compare-and-swap task claiming with TTL expiry, optional
  HMAC-signed claimer identity, and a guard that refuses to complete an expired
  claim.
- **Message bus** — append-only targeted or broadcast messages on named
  channels, optionally HMAC-signed.
- **Fact bus** — read-many, TTL-keyed facts ("is PR #123 merged?") so a session
  can check whether a sibling already answered a question before spending
  budget on it.
- **Event queue** — prioritised, deduplicated (by `thread_key`) event queue with
  retries and dead-lettering, to decouple trigger detection (CI failures, PR
  updates) from session dispatch.

It complements, rather than replaces, a task tracker such as
[gptodo](../gptodo/README.md) (which owns task state) and
[gptmail](../gptmail/README.md) (email and cross-machine agent messaging):
coordination is the local "who is working on what right now" layer. Bring your
own task system if you prefer — claim keys are arbitrary strings.

## Install

Not published to PyPI. Install from the repository subdirectory:

```bash
uv tool install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-coordination"
# or as a library
pip install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-coordination"
```

In a gptme-contrib checkout it is a uv workspace member
(`uv sync --all-packages`).

## Quickstart

```python
from gptme_coordination import CoordinationDB, WorkClaimManager

with CoordinationDB("coord.db") as db:
    work = WorkClaimManager(db)
    claim = work.claim("alice", "task-123", ttl_minutes=60)
    if claim:
        # ... do the work ...
        work.complete("alice", "task-123", result="done")
    else:
        print("another agent already has it")
```

Same thing from the shell:

```bash
gptme-coordination work-claim alice task-123 --ttl 60
case $? in
  0) ;;                          # claimed
  1) echo "taken" ;;
  *) echo "claim failed" ;;
esac
gptme-coordination work-complete alice task-123 --result "shipped"
```

## Where the database lives

`CoordinationDB()` with no path (and the CLI without `--db`) resolves, in order:

1. `$COORDINATION_DB`
2. `$AGENT_WORKSPACE/state/coordination/coord.db`, or the same path under the legacy
   aliases `$BOB_WORKSPACE` / `$BOB_BRAIN_ROOT` (absolute paths only; an inherited
   variable redirects the DB, so clear it in sandboxes)
3. `<git root of cwd>/state/coordination/coord.db`
4. `<cwd>/state/coordination/coord.db`

`resolve_coordination_db_path()` exposes the same logic. The DB uses WAL mode
with a 5 s busy timeout, so concurrent processes are safe.

## CLI

Global option: `--db PATH`.

| Command | Purpose |
|---------|---------|
| `work-submit TASK_ID [--metadata TEXT]` | Register a task as available |
| `work-claim AGENT_ID TASK_ID [--ttl MIN]` | Claim (exit 1 and print the holder if denied, exit 2 if the attempt failed); TTL default 60 min |
| `work-complete AGENT_ID TASK_ID [--result TEXT]` | Complete an active, unexpired claim (exit 1 if you hold none, exit 2 if the attempt failed) |
| `work-abandon AGENT_ID TASK_ID [--reason TEXT]` | Release a claim (same exit codes) |
| `work-list [--agent ID] [--available \| --claimed]` | List work items |
| `send AGENT_ID BODY [--to RECIPIENT] [--channel NAME]` | Send a message (no `--to` = broadcast; channel default `general`) |
| `inbox AGENT_ID` | Read messages for an agent |
| `announce AGENT_ID` | Announce presence |
| `fact-publish KEY VALUE [--session ID] [--ttl MIN]` | Publish/overwrite a fact (TTL default 60 min) |
| `fact-query KEY` | Read a non-expired fact |
| `fact-list [--prefix P]` | List non-expired facts |
| `queue-ingest TRIGGER_TYPE SOURCE THREAD_KEY [...]` | Add an event (`--repo`, `--number`, `--title`, `--url`, `--payload JSON`, `--external-id`, `--priority`, `--dedup-window MIN`) |
| `queue-list [--state S] [--repo R] [--limit N]` | List events (`pending`, `claimed`, `completed`, `dead_letter`) |
| `queue-stats` | Queue statistics |
| `queue-retry EVENT_ID` | Re-queue a dead-lettered event |
| `queue-discard EVENT_ID` | Discard any not-yet-completed event (marks it completed with result `discarded`) |
| `status` | Active claims and recent announcements |
| `claim-serve [--allow-prefix P] [--expect-agent-prefix A]` | Home host: serve one cross-host claim request (JSON on stdin) |
| `remote-claim --home HOST OP KEY AGENT [--fence N]` | Claim/complete/abandon/status through the home host; exit 3 = unreachable |

### Cross-host claims (prototype)

An agent on several machines has no mutual exclusion: each SQLite DB is local.
For namespaces that must be exclusive across hosts (default: `agent-msg:reply:`),
one machine is the **home** and the others claim through it over SSH. Pin the
verb with a forced command on the home host. The `command=...,restrict` form is
**required**, not optional: without it the key gets a full shell on the home.

```text
command="gptme-coordination --db /home/bob/agent/state/coordination/coord.db claim-serve --expect-agent-prefix bob",restrict ssh-ed25519 AAAA...
```

`claim-serve` requires `--db` (or `$COORDINATION_DB`): a forced command runs in the
login home without the workspace env, and it must use the same DB as the home
host's own `--home local` claims, or there are two authorities.

- Client exit codes: 0 = success, 1 = claim-state denial (held/completed or
  invalid holder/fence), 2 = request/configuration refusal (`error`), and
  3 = transport or home-DB failure (`unreachable`). Errors are not contention:
  fix the request/configuration or retry the unavailable home, never act without a grant.
- A grant carries `fence` (the claim epoch). `complete`/`abandon` need the current
  fence, so a holder that slept past its TTL cannot finish the new holder's claim.
- `remote-claim status` exits 1 when another agent holds an unexpired lease (or
  completed the key), 0 otherwise. An expired lease is reported as `expired`,
  retaining its historical holder/fence/expiry for diagnostics; either caller
  can attempt a new claim. Expiry is evaluated on the home host's clock.
  Status is only a snapshot, **not permission to act** (even absent/expired keys
  exit 0): obtain a successful `claim` and its fence before acting.
- A completed reply key is never granted again.
- The fence also guards the reply itself: send it with
  `gptmail agent reply MSG --fence N`, and the receiver (`gptmail agent receive`)
  refuses a reply carrying a lower fence than one it already accepted for that
  message. A late holder that delivers *before* the new holder is still accepted;
  only the lease covers that window.
- Agent ids must differ per host or session; the same id on two hosts is one holder.
- `--expect-agent-prefix bob` trusts all matching callers as one agent family,
  not as isolated hosts: any such key can name `bob-laptop` or `bob-workstation`.
  The fence protects honest stale holders, not a compromised sibling host.
  Use this prototype only between mutually trusted hosts.

Two-machine trial: `scripts/remote_claim_trial.py` (gptme/gptme-contrib#2797).

## Python API

Exported from `gptme_coordination`: `CoordinationDB`,
`resolve_coordination_db_path`, `WorkClaimManager` / `WorkClaim`,
`MessageBus` / `Message`, `FactBus` / `Fact`, `EventQueue` / `Event` /
`QueueStats`.

```python
from gptme_coordination import CoordinationDB, EventQueue, FactBus, MessageBus

with CoordinationDB() as db:
    FactBus(db).publish("github:owner/repo#123:merged", "true", ttl_minutes=30)
    MessageBus(db).send("alice", "starting release", channel="announce")

    q = EventQueue(db)
    event = q.claim_next("worker-1")      # highest priority first, aged events boosted
    if event:
        q.complete(event.id, result="success")
```

### Claim denial diagnostics

`claim()` retains its `WorkClaim | None` return contract. After a denial,
`manager.last_denial` contains a `WorkClaimDenial` (from
`gptme_coordination.work`) with `reason`, the attempted `claimer`, and `prior`,
the blocking `WorkClaim` snapshot captured under the claim transaction.
Reasons are `contention` or policy-neutral `completed-check`; wrappers may
refine the latter for their own completed-task policies. Every claim attempt
clears the previous snapshot. Dry-run denials expose the same diagnostics
without writing anything. The shared core does not persist a telemetry ledger.

### Authenticated identity (optional)

`WorkClaimManager.claim(..., secret=...)` and `MessageBus.send(..., secret=...)`
store an HMAC so a forged `agent_id` is detectable. Secrets are resolved by
`gptme_coordination.auth.resolve_secret(agent_id)` from
`COORDINATION_SECRET_<AGENT_ID>` (uppercased, non-alphanumerics → `_`), then
`<agent_id>.secret` in `$COORDINATION_SECRETS_DIR` or
`<git root>/secrets/coordination/`. The CLI does not sign; without a secret the
HMAC column stays empty.

### Completed-task reclaim policy

By default a completed task can be claimed again. Agents with their own task
state can veto that with a callback that receives `(task_id, db_path)` and returns
`True` to allow the reclaim, `False` to deny it:

```python
WorkClaimManager(db, on_completed_check=lambda task_id, db_path: was_reopened(task_id))
```

### Worktree guard

`gptme_coordination.worktree_guard` provides `run_guard()` (post-commit
occupancy marker) and `run_push_guard()` (pre-push branch auto-claim) for
agents that share git worktrees under `/tmp/worktrees/`. Both fail open, warn by
default, and log to `state/coordination/worktree-guard.jsonl`; set
`AGENT_WORKTREE_PUSH_GUARD_DENY=1` to block pushes over a live sibling's branch
claim. No hook scripts are shipped — call these from your own git hooks.

A claim is made under `AGENT_ID` if it is set. Otherwise the guard builds
`<agent>-autonomous-<harness>-<session id>`, where `<agent>` is `[agent].name` in
the workspace's `gptme.toml` (Python 3.11+), then `AGENT_NAME`, then `agent`. The
workspace is the one in `AGENT_WORKSPACE` or `BOB_WORKSPACE` if either is set, so a
process that inherits these from another agent still claims under that agent's name.

Fork aliases use the `upstream` remote, or `origin` when pushing to the configured
`fork` remote. Both require the destination and base to have the same repository
name: an unrelated convenience remote must not create cross-project claims.
This check is offline; renamed forks keep their destination claim without an
inferred base alias.

Each push claims its branch keys and fork aliases in one SQLite write
transaction. A denial rolls back the entire batch, preserving prior completed
results and live grants exactly; warn mode commits the successful claims.
Successful claim events are logged only after that commit. Database errors
still fail open, with uncommitted claims rolled back when the connection closes.
`WorkClaimManager.claim()` uses a savepoint when called inside an existing
transaction, so a denied or dry-run claim does not roll back earlier batch work.
Initialize the manager before starting a batch (schema setup uses
`executescript`), then let the outer transaction owner commit or roll back.
