# gptme-review

Self-hosted PR-review engine, lifecycle tracking and transport admission.

## Install

The package is a library with no console script. It depends on the workspace
packages `gptme-agent-utils` and `gptme-block-registry`, so install it
from a gptme-contrib checkout (Python 3.11+):

```bash
uv sync --package gptme-review
uv run python -c "import gptme_review"
```

## Modules

| Module | What it holds |
|--------|---------------|
| `core` | Shared reviewer pieces: the one-shot `llm` engine, finding normalisation (severity, class, summary-only), `confidence_score`, merge/disposition verdicts, subscription-model availability |
| `writer` | Per-PR review writer: marker comment, publish, threads, disposition, rendering, checkout and preflight. I/O resolves at call time through `bind_io`, so a host injects its own GitHub access and identity |
| `marker_store` | Where the marker lives: a PR comment, or a `COMMENT` review body on an advisory private fork, whose issues (and so PR comments) are disabled |
| `routing` | Transport admission: which reviewer (OpenRouter or a subscription CLI) may serve a request, consensus admission across distinct model families |
| `panel` | One-shot subscription transports (Codex, Claude Code, Grok, Copilot) and multi-model panels; see below |
| `lifecycle` | Append-only, best-effort review lifecycle ledger; `python -m gptme_review.lifecycle` prints a read-only per-run JSON summary |
| `sweep` | Sweep candidate selection, marker policy and bounded dispatch; see below |
| `sweep_outcome` | Classifies one sweep attempt: quota exhaustion vs. broken reviewer, superseded head, deferred review, failure counts |
| `claude_host` | Opt-in (`AI_REVIEW_CLAUDE_MODEL`): peer reviews on the agent's own Claude Code login instead of OpenRouter |
| `sweep_run` | One end-to-end peer sweep: select, review each PR with `python -m gptme_review.review`, classify; see below |
| `sweep_fallback` | Retries selected primary-engine failures on a fallback engine, skipping heads already reviewed and diffs too large to retry |
| `shard` | Shard planning for diffs larger than one review prompt; see below |

## Per-PR execution exclusion

Every `writer.bind_io(...).review_main(...)` call takes the same host-local,
nonblocking per-PR lock **before** reading the head or completed marker. Sweep,
immediate and peer entry points therefore cannot spend concurrently on the same
PR. Contention returns exit 75 with `ai-review-deferred:`; callers use their
existing retry/backstop policy rather than waiting on a stale decision. A later
call rereads the current marker normally. `--force` bypasses completed-head dedup,
not execution exclusion. Different PRs remain independent.

The key is the case-folded repository plus PR number, independent of engine,
reviewer identity and head SHA. Locks live under
`~/.local/state/gptme-review/locks`, or an explicit absolute
`$GPTME_REVIEW_LOCK_DIR` (after `~` expansion) configured identically for all
callers. Neither `XDG_STATE_HOME` nor `XDG_RUNTIME_DIR` changes the default:
cron, ssh and systemd can have different XDG environments.
Files stay in place to preserve inode identity. The kernel releases a
lock on exit or crash. The lock directory must be a real directory owned by the
current user with mode 0700; an unsafe pre-existing path (including a file or
symlink), a relative override, or an inaccessible directory defers (exit 75,
stderr names the path) before any head read or review. It is
never chmodded or removed automatically. All callers for a user share that
directory.
This is host-local exclusion, not cross-host coordination or a new automatic
review trigger. Existing publication locking remains separate.

## Finding identity across review passes

Full findings use the content-word matcher for fan-out deduplication. Stored
thread and suppression markers carry only twelve identifying tokens. Fuzzy
marker recognition compares those compact tokens on both sides and requires
half of the smaller token set to agree, plus the existing shared-token and
location guards. Exact
fingerprints retain their identity when lines move. Weak marker matches may
produce an extra thread; a few shared API names must not hide a distinct defect.
The fingerprint hash and marker format are unchanged.

## Request billing evidence

The request usage ledger distinguishes `openrouter_generation` (generation
metadata), `openrouter_response` (the completion response's billed `usage.cost`)
and `prompt_estimate` (not billing evidence). Generation metadata takes precedence;
a failed or lagging lookup must not erase a valid response cost. The ledger keeps
`generation_id` for later reconciliation. Missing cost remains unknown/estimated,
not a billed zero. Subscription list-price equivalents are not OpenRouter charges.

## Subscription reviewer panels

`gptme_review.panel` provides one-shot Codex, Claude Code, Grok and Copilot
transports plus `PanelReviewer`, `run_reviewer` and `panel_review`. A caller
passes a **pre-admitted** roster and the complete review prompt. The package
owns bounded transport execution, response parsing, consensus merging and
per-reviewer result rows. It refuses to label a partially failed, empty panel
as a clean review, and retains individual failure rows in `PanelReviewError`.
Transport provenance is stamped by the executor, not trusted from model output.
Lifecycle stages use the shared `gptme_review.lifecycle` context, including in
panel threads. A shared deadline is checked before starting requests and caps
each transport's timeout; exhausted joins retain per-reviewer failure rows.
Consensus usage reports both requested and effective agreement, including
rejected findings. The aggregate list-price equivalent remains unknown when
any reviewer price is unknown, rather than presenting an incomplete sum as zero.

The host still owns private-repository/provider consent, quota admission,
reviewer identities, roster selection, budget policy and ledger persistence.
Importing this module does not select reviewers or grant permission to run
one. Optional CLI transports use the current user's own installed tools and
credentials; they never copy credentials from another workspace. Grok's direct
transport reads the local CLI-owned auth file but does not refresh it.

Each CLI call gets a fresh mode-0700 working directory under the current user's
home (which must be trusted and writable). Both the subprocess cwd and any CLI
cwd flag point there. Scratch is not placed under shared `/tmp`: ancestor
instruction discovery could still load `/tmp/CLAUDE.md` or `/tmp/AGENTS.md` from
an otherwise private child directory. Claude disables settings sources; Grok's
prompt file stays inside the private directory. Scratch is removed on success
and failure; CLI-owned audit trajectories outside it remain enabled. This
isolates shared-directory injection, not the user's own trusted home/global
configuration or administrator-managed policy.

List-price equivalents are not billed subscription spend. Pass a price table
explicitly, or load one with `load_prices(path)`. Without an explicit table/path,
prices remain unknown; the portable module never guesses a brain config path.
`choose_primary_route` accepts caller-supplied availability and budget counts;
it does not perform admission or read production ledgers. Explicit per-call
arguments override the existing `AI_REVIEW_PANEL_*` defaults.

Hosts can pass a private transport mapping to `run_reviewer(..., transports=...)`
and a `ReviewerRunner` callback to `panel_review(..., runner=...)`. The runner
receives the reviewer, prompt, deadline-capped timeout and price table, and must
return a `ReviewerResult` (including failure results). If a runner raises an
`Exception`, the panel records a failed result with the exception type, message
and measured runner duration, rather than reporting a deadline abandonment.
A host wrapper can call
`run_reviewer` with its own transport mapping, preserving local policy and test
seams without mutating the package's globals. An explicit empty mapping disables
all transports for that call; it does not fall back to the built-in table.
Omitting these arguments retains the package defaults, resolved at call time.

The original host adapter continues to own production panel execution until it
adopts this package.

## Sweep candidate selection

`gptme_review.sweep` decides which open PRs still need a review. The host
passes an explicit `SweepIdentity` (login + marker namespace), a `SweepConfig`
(authors, consensus-upgrade repos, min-age), and a `SweepHost` (GitHub listing,
comments, mergeability, outage probe, reactions, file/patch fetch). The package
has no default agent login and does not read a brain checkout.

`select_candidates(repo, config, host, now)` returns the dispatchable PRs, or
`None` when listing failed (distinct from an empty list). `SweepHost.pr_comments`
also distinguishes failure (`None`) from an empty comment list: an unreadable PR
is skipped for that pass, not admitted as never reviewed. Marker parsing and
`@login review` triggers are identity-scoped, so two reviewers on the same PR
do not consume each other's markers. Duplicate-PR tagging, consensus-upgrade
eligibility, and trusted-request opt-in live here.

Reviewer finalization, disposition rows/verdicts, and sweep preflight use the
same all-severity disposition rule as self-merge: an ordinary P2 is not clean
until disposed. Confidence scores are unchanged (P2-only is still 4/5).
Explicit `non_blocking: true` P2 demotions remain exempt; P0/P1 never inherit
that exemption. An unchanged head with an undisposed P2 is not selected merely
to upgrade its review evidence. Disposed or explicitly demoted findings can
still receive an evidence upgrade under the existing policy; a changed head
or explicit review request remains independently eligible.

"Disposed" here means stamped and supported by read-time evidence. For non-demoted findings, the sweep reads the
marker's `dispositions` map, and only a stamped disposition reply writes an entry
there. A non-demoted P2 finding thread replied to and resolved by hand still passes
the self-merge gate's thread rule, but the sweep does not count it as settled, so an unchanged
head is not picked for a same-head evidence upgrade. To make it count, have the
host stamp a disposition reply into the marker, or ask for a review explicitly
(gptme/gptme-contrib#2961). This package ships no stamping command; Bob's
deployment uses its own `ai-review-dispose.py`, which is not in this repo.

`disposition_evidence` supplies the common checks. A `fixed` stamp must name
a uniquely resolved commit on the actual PR head repository's current ancestry,
strictly after the finding's original reviewed commit. Both comparisons use
full commit ids and checked merge bases. Unknown or ambiguous ids, a moved
head, off-branch history, missing review provenance and failed API reads leave
the claim unsettled. The default transport bypasses a host `gh` cache for mutable PR/root metadata
and abbreviated-id resolution. Full-commit and full-SHA compare reads reuse the
host cache; memoization lasts one evaluation.

A P0/P1 rejection argument is retained as counter-evidence, but does not by
itself establish that the finding is false. These claims are not suppressions,
and a resolved P0/P1 thread with an arbitrary reply is not a verified disposition.
`accepted-tradeoff` and `wontfix` remain deliberate decisions under the host's
existing authority policy; these checks grant no reviewer identity or merge
authority. Ancestry proves where a commit belongs, not that its code repairs the
defect. Hosts still need their writer's code checks and independent review.

Marker-only consumers cannot verify commit history from a cached `dispositions`
map. The sweep keeps such fixed claims outstanding; monitoring recognizes a recorded
response solely to prevent unchanged-input dispatch loops, without granting
merge authorization; readiness
hosts can recover the own root's immutable review commit with
`reviewed_commit_from_root` and verify against the exact current head.

`writer.build_disposition_rows` accepts `non_blocking_findings` from the same
marker being projected, so an omitted demoted thread does not regain a hold
just because the current finding list is empty. A fresh ordinary finding or
reopened retired thread overrides that demotion. Hosts must not supply a
historical marker's demotions as evidence for another review.

It also accepts that marker's `finding_comment_ids` (fp to root inline comment
id). Threads need a `root_comment_id` for it to apply. A resolved, outdated
thread whose root matches, and that has a disposition reply on that same root,
is the finding's own disposed thread after a pushed fix, so the finding stays
anchored to it. `all_dispositions` preserves the REST reply's `in_reply_to_id`
as `root_comment_id`, with a `by_root` map retaining each thread's latest stamp
when fingerprints collide; hosts supplying dispositions must retain that provenance.
Hosts must also pass this marker's `completed_at`. The own-thread exception
requires the REST disposition reply's `created_at` to be strictly later than
that completion time. Missing, invalid, or timezone-less timestamps do not
qualify. This prevents a failed repost followed by fallback to an old root
from clearing a re-raised finding with its old stamp. `all_dispositions`
overwrites any payload timestamp with the REST reply's timestamp.
A thread from an older pass that only shares the fingerprint, or an ordinary
reply without its own stamp, still does not cover a current finding
(gptme/gptme-contrib#3485).

Hosts may optionally implement
`review_carries_to_head(repo, base_ref, marker_sha, head_sha) -> bool`. Selection
uses this predicate only for finished review markers and a nonempty PR
`baseRefName`; provisional/publishing evidence never carries. Return true only
when the reviewed diff is unchanged (for example, after a base-only rebase).
Unchanged evidence skips redundant review, but degraded evidence can still need
an upgrade under the existing policy; a complete single pass needs no second
review. Trusted explicit requests still select. Carried findings are not fix
iterations, and unreviewable metadata carries only from the reviewed marker SHA.
Subscription deferrals, history budgets, and execution-time head checks remain
SHA-bound. Callback errors propagate rather than accepting unproven evidence;
hosts can catch probe failures and return false to fall back to fresh review.
Hosts without the method, including `GhCliHost`, retain exact-head behavior.

### Bounded dispatch

`dispatch_reviews(selected, host, workers=1, started=None, clock=...)` schedules
an already-selected queue. Its `DispatchHost` has three callbacks:

- `admission(pr, elapsed, already_started)` returns `DispatchAdmission()`,
  `DispatchAdmission(reason)` to stop, or `DispatchAdmission(reason, defer=True)` to skip one oversized
  PR without starving smaller PRs. It runs immediately before each submission,
  even when the worker pool has idle slots. The host owns deadline, shard-wave,
  credit-reserve and first-review-exception policy.
- `run_review(pr)` executes on a worker. The host owns command construction,
  subprocess timeout/cleanup, result classification, durable attempts/failures,
  alerts, reactions and optional self-merge follow-through.
- `stop_reason()` returns a breaker reason or `None` on the scheduler thread.
  Once observed, a stop drains existing workers without new submissions. Breakers
  are polled before and after admission, not atomically with submission: a host
  needing strict spend reservations must enforce them in execution too. Hosts
  must synchronize mutable state shared with their workers.

The scheduler bounds concurrency and considers each `(repo, number)` only once
per dispatch call, independent of worker timing. The first selected entry wins,
including when deferred or when later entries list a different head; execution
still owns head-freshness checks, and a later sweep can retry. Duplicate entries
are classified before admission, even in a stopped queue's tail, and returned in
`DispatchResult.duplicates` without invoking host admission/execution for them.
Unexpected callback exceptions propagate; they do not become clean outcomes.
`DispatchResult` reports scheduling, not review successes or merge evidence:
`attempted + len(size_deferred) + len(budget_skipped) + len(duplicates)` equals
`len(selected)` on a normal return.
Pass the sweep's original monotonic `started` to charge candidate-listing time,
and pass a host clock explicitly when maintaining local test/clock seams.

This is the first dispatch extraction, not a turnkey production driver. The
host still owns subprocess review execution, fallback routing, outcome accounting,
alerts, self-merge and REVIEW-key budget. Dry-run callers must not invoke the
side-effecting dispatcher. The CLI remains candidate listing only:

```txt
python -m gptme_review.sweep --login reviewer-bot --marker-namespace agent-ai-review \
  --repos owner/repo --authors reviewer-bot --dry-run
```

`--login` and `--marker-namespace` are required. This is candidate listing, not
a production sweep: it does not run reviews. If every repository listing fails,
the CLI exits non-zero rather than reporting an empty successful sweep. Partial
listing failures are reported on stderr while available repositories still run.

### Running a sweep (`sweep_run`)

`python -m gptme_review.sweep_run` is the turnkey peer sweep. It selects
candidates, reviews each one in a subprocess (`python -m gptme_review.review
OWNER/REPO N` by default) under a deadline and worker cap, and classifies the
outcomes. The identity comes from `AI_REVIEW_REVIEWER_LOGIN` and
`AI_REVIEW_MARKER_NAMESPACE`, the same variables the per-PR entry point reads:

```txt
AI_REVIEW_REVIEWER_LOGIN=reviewer-bot AI_REVIEW_MARKER_NAMESPACE=agent \
  python -m gptme_review.sweep_run --repos owner/repo --authors any --post \
  --failure-state ~/.local/state/agent-review-failures.json
```

Without `--post` the sweep is a dry run: each review runs with `--dry-run`,
nothing is published, and `--failure-state` is never written, so an accidental
manual run across `--repos` cannot post or strike a head. The state is still
read, so the preview quarantines and backs off the same heads a real sweep
would instead of re-reviewing them.

Success is the reviewer's exit status, not a run-ledger row. Sharded reviews
skip the per-call `log_run` when a shard label is set, so the ledger cannot
count reviews. Deferred and superseded runs are not failures. The sweep exits
non-zero when every repository listing fails, or when every spent review failed
for a reason no transient class explains (a single PR, diffs too large, quota
exhaustion and capacity refusals all exit 0). A quota breaker stops the queue after three consecutive quota failures with no success.
Superseded, quota, capacity and too-large outcomes are read from marker lines
the reviewer prints on stderr (`sweep_outcome.*_MARKER`), matched as whole
lines. A custom reviewer command must print them too, or its failures count as
unexplained.

`--failure-state` enables per-head backoff and quarantine.

An agent with a Claude Code login needs no OpenRouter credits: with
`AI_REVIEW_CLAUDE_MODEL=claude-opus-5-6` in the environment, every review runs
its passes as one-shot `claude -p` calls on that login. The passes are samples of
one model, so `--min-agreement` works as before. Setting it is the consent to
send the swept repositories, private ones included, to that login. It replaces
OpenRouter rather than backing it up: a refused login is a failed review.

REVIEW-key budget preflight, outage and multi-model subscription routing,
fallback engines, alerts and self-merge stay host policy.

## Large-diff shard planning

`gptme_review.shard` provides the pure planning and result-merging layer used
by a review driver when a diff exceeds a single prompt's budget:

- `plan_shards(diff)` groups files by package/directory and splits oversized
  files at hunk boundaries, recomputing split-hunk anchors.
- `estimate_shard_waves(additions, deletions, changed_files)` estimates
  admission cost before fetching a diff; it is not an exact shard plan.
- `shard_context_note(shard, plan)` describes the full file inventory so each
  shard can flag cross-file inconsistencies.
- `merge_shard_findings(...)` deduplicates findings across shards;
  `merge_shard_usage(...)` preserves the weakest achieved consensus rather
  than promoting one successful shard into whole-PR evidence.

This module performs no GitHub, inference or credit-balance calls. The driver
owns execution, concurrency admission, request deadlines, credit policy and
publication. It must reject plans exceeding its reserved waves or byte caps;
planning alone does not authorize spending or establish review coverage.

The initial implementation was extracted from Bob's `ai_review_shard.py` for
use by other agents without importing a brain checkout. Bob's REVIEW-key
balance/reserve calculation remains in his host adapter, not this package.

Run package tests with `python3 -m pytest packages/gptme-review/tests` from the
repository root in its development environment.
