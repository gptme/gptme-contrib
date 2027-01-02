# gptme-ci-ledger

What GitHub Actions costs per merged pull request, in each repository and stage, and a
warning when it gets worse again. It reads through the `gh` command; public repositories
need only read access.

```bash
gptme-ci-ledger --config ci-ledger.toml --db ci.sqlite collect            # every few hours
gptme-ci-ledger --config ci-ledger.toml --db ci.sqlite report             # JSON
gptme-ci-ledger --config ci-ledger.toml --db ci.sqlite note-prs [--post]  # comment on PRs that slow the tests
```

`collect` doesn't start on a repository when under 1,500 API calls are left in the hour,
and stops there: every call of the pass counts, pages of a large job matrix, logs and
artifacts too, and the quota is asked again before the parts that can wait. It reads in
this order: the runs and the budget file, the jobs and logs of the failures the guards
need, the test reports (artifacts can expire within a day), the sample, and last the jobs
of full runs of days long past. What is cut off is read in a later pass.
To start with history, run `collect` once with `--hours 336 --jobs 250`.

## Configuration

```toml
[repos."owner/name"]          # this line is enough to be measured
budget = 180                  # runner minutes per merged PR, until the repo has a budget file
guards = ["cost", "repeats"]  # guards that may raise an alert; the others are only shown
partial_on_pr = ["test.yml"]  # workflows that run only some of the tests on a pull request
publish_on_master = ["infra.yml"]  # publish from every master commit, so never a repeat there
junit_artifacts = ["junit-*"] # artifacts with junit files, for the three test guards
junit_jobs = ["Test (*"]      # the jobs that write them, one artifact each
required = ["lint.yml", "test.yml"]  # workflows with the checks a merge requires, for `latency`

[limits]                      # optional, for all repositories
cost_over_budget = 0.25
```

A repository sets its own budget in `.github/ci-budget.json`, so raising it is a visible
change in a pull request:

```json
{"runner_minutes_per_merged_pr": 180}
```

## Guards

| Guard | Broken when |
|---|---|
| `cost` | runner minutes per merged PR over 7 days are 25% over the budget |
| `repeats` | over 2% of the week's runner time tested a tree the same workflow had already passed |
| `false_alarms` | the same test failed and then passed unchanged 3 times in 14 days |
| `missed_faults` | the full run fails on a test the PR's own run had left out, in more than 1 of 100 merges |
| `slower_tests` | a pull request adds more than a minute to the full run |
| `suite_growth` | on each of the last 3 days a full run took over 3 runner minutes more than a week before |

`report` gives each guard a `ratio` (above 1 is broken) and says whether it is `enabled`.
Turning a broken guard into a task or a page is up to the caller.

## What the report holds

For each repository, over the last 7 days unless a key says otherwise:

| Key | What it is |
|---|---|
| `cost` | all runner minutes divided by merged pull requests: one average, also over master, nightly and deployment runs |
| `per_pr` | count, mean, p25, p50, p90 and p99 of the minutes of each pull request merged in the 7 days: all its draft, pull request and merge queue runs, whenever they ran |
| `per_push` | the same per commit pushed to a pull request (`pr`) and to the default branch (`master`), with the 7 days before (`previous_week`) and each of the 14 `days` |
| `outcomes` | finished runs that were ok (also neutral), failed, cancelled (also stale) or skipped, per day too, and the minutes the cancelled ones had used |
| `jobs` | the jobs inside the runs by how they `ended`, estimated from `read_runs` read runs; `covered` is the share of runs whose kind has at least one read run |
| `workflows` | minutes, outcomes and minutes per pull request of the ten most expensive workflows; the rest is `(other)` |
| `suite` | the full test runs of 28 days, see below. `null` without `junit_artifacts` and `junit_jobs` |
| `latency` | how long pushes wait for CI and merges for the queue, see below. `null` without `required` |
| `collected_at` | every run up to this time was listed. It stops at a gap (no successful pass for longer than `--hours`, because passes failed or none ran) until one `collect --hours N` reaches back over it |

The averages have different denominators, so compare each one only with its own past. A
number that could not be measured is `null`, not 0. A configured repository with no
finished run in 14 days is under `missing`; one whose runs were all skipped is not.

- `per_pr.without_runs` counts merged pull requests with no known finished run. They are
  left out of the distribution; PRs with only skipped runs count with 0 minutes.
  `older_than_ledger` counts those that may have had runs before the
  ledger began, so their cost is a lower bound.
- A push whose workflows were all skipped counts with 0 minutes. Several commits pushed at
  once are one push, because GitHub tests only the last. A push with a run still going is
  left out until it ends. The date is its first known run in the ledger; a later workflow
  on a commit first seen before the 14-day window does not become a new push.
- A failed listing conservatively moves `collected_at` back to the earliest known gap,
  even if a concurrent short pass has already reported success. A successful backfill
  never moves it backwards.
- `outcomes` counts workflow runs and `jobs` counts the jobs inside them. A run that was
  skipped whole is only in `outcomes`. A job that was started again counts once, by its
  last attempt, using GitHub's `filter=latest` listing so distinct same-named jobs
  are preserved. Reading a rerun needs an extra jobs listing; first attempts reuse
  the listing read for runner minutes. Runs read before the ledger kept job results
  have none, so `covered` starts low and rises as new runs are read; the kinds it
  leaves out are not in the sum.

### How long do people wait?

`latency` has the waits in minutes, for pushes and merges of the last 7 days, and the same
for the 7 days before under `previous_week`:

| Key | From | To |
|---|---|---|
| `push_to_green` | the push | every `required` workflow was passing at once on that commit (one that failed on a rerun is failing until it passes again) |
| `ready_to_green` | the same, or when it was marked ready if that was later; a commit replaced before the mark has no ready time | the same |
| `push_to_failure` | the push | the first failed job of a `required` workflow; the end of its run if the jobs were not read |
| `merge.approval_to_merge` | the last approval of the merged commit | the merge |
| `merge.green_to_queue` | green | the merged commit first entered the merge queue |
| `merge.queue_to_merge` | that entry | the merge, including times it was thrown out (`queued_again`) |
| `runner_wait` | a job was ready to run | it got a runner; only jobs that were read, each execution once (a partial rerun's copies of jobs it did not repeat are left out) |

- **A rerun of a passing workflow is not dated.** A failed attempt is recorded when it ends,
  so a workflow that failed is not green until it passes again. The start of a rerun is not
  kept, so one still running, or one that failed after all required workflows had passed,
  leaves the green that was reached before it.
- **The time of a push is a stand-in.** GitHub doesn't keep it, so it is the first run of
  that commit. For four force pushes to gptme/gptme, whose time is known, that was 3 to 5
  seconds late. A commit's author or commit time is never used. Returning to an earlier
  commit is a separate push when its force-push timeline event was read; a delayed
  workflow on an older commit alone is not a new push. This needs newly created runs
  after the return (reruns keep their original creation time). Collection reads the
  latest 100 force-push events and retains those already seen; missing events or deleted
  target commits can leave historical returns indistinguishable from delayed workflows.
- **Nothing is dropped.** `ends` counts every push: `green`, `failed`, `superseded` by a
  newer push first (`superseded_draft`: while still a draft), `running`, `draft` (the long
  checks were never asked for) and `incomplete` (cancelled, or waiting for approval to
  run). The times describe green pushes only, so read them together with `ends`.
- **A skipped workflow is no pass.** But a workflow passes when some of its jobs were
  skipped, so for those in `partial_on_pr` green is not a full test run.
  If the required workflows already passed while the PR was a draft, its
  `ready_to_green` wait is zero; `push_to_green` keeps the original completion time.
- **Failures are split by what came next:** `fixed_by_push` (the workflow passed on a later
  commit), `passed_unchanged` (it passed on the same commit, so a flaky test or the
  infrastructure) and `unknown`. The first is the best sign of a failure worth acting on,
  not proof: a flaky test can also pass after an unrelated push.
- An observed failure remains in `ends.failed` while a retry is pending or skipped,
  unless the push reached green. The failure and outcome use the same timestamp;
  a failed job before a replacement push counts even if its run finished later.
- Recovery means the first later success of the failed workflow: a late success of
  the old commit does not override an earlier success on a replacement push.
- Failed jobs time a failure only when that same workflow attempt failed. A failed
  job in a successful attempt (for example with `continue-on-error`) is not a
  workflow failure. Without jobs for a known failed attempt, its run end is used.
- `lost_attempts` are runs started again before the ledger kept each attempt, or between
  two passes. They may hide an earlier failure.
- `merge.missing` says why a merge has no time: `never_approved`, `stale_approval` (only an
  older commit was approved), `not_queued`, `queued_before_green`, `no_runs` and
  `timeline_not_read` (merged before the ledger read approvals).

### Is the whole suite growing?

`slower_tests` looks at one pull request at a time, so many small additions pass below
its limit. `suite` compares the full runs of the merge queue with each other, for each
workflow:

- `days` and `weeks` (by their Monday): the median runner minutes, minutes from start to
  end (waiting for a runner included) and seconds of test time. Test time is a sum over
  parallel tests, so it is not a part of the runner minutes. Nothing here is estimated.
- Only runs that are alike are `compared`: green at the first attempt, no shard of an
  "x (1/4)" missing, and the same jobs on the same runner labels as most runs of the last
  3 days. `left_out` counts the others by reason. `unknown` are runs whose jobs were not
  read; each pass reads some until every day of the 28 has 20.
- `growth` holds the smallest of the last 3 days' differences to each corresponding day
  a week before. Each entry in `days` includes its own `before` median and `before_runs`
  count; the top-level baseline describes all 3 days together, not the growth calculation.
  One slow day is not growth, and a step that stays is over after two weeks. With
  under 5 comparable runs in any of the 6 daily windows it is `null`. The guard uses `peak`, the largest
  growth seen in the last 2 days, so that a value near the limit, or a quiet day without
  enough runs, gives one alert and not several. It has no value when `peak` is `null`.
- `changes` splits the change in test time by file: `added`, `removed`, `slower`, `faster`
  and `general` (all files alike, as on a slower machine). The parts add up to `seconds`.
  Files only, because their single tests are in their sums. Each has a run as an example.
  `maybe_added` and `maybe_removed`: not every report of that period is known to have been
  there, so the file may only be missing from the data. `renamed` maps new names to old
  where the two files share most of their slow tests. `maybe_renamed` does so where one
  of them has no slow test to compare and only the file name, in another folder, is the
  same: `tests/api/test_utils.py` and `tests/cli/test_utils.py` can be unrelated. Their
  rows say `maybe_renamed_from` and `maybe_renamed`. Either is a note only: the files
  still count as added and removed.
- `doubts` lists what else changed: versions of the workflow file, other jobs or runners,
  runs that were started again or not complete.

The limit comes from 408 full runs of gptme/gptme from 12 December 2026 to 1 January 2027.
Weeks without growth, drawn from their scatter, stay below 2.7 minutes in 999 of 1,000
cases with 8 runs a day. Replaying the same noise model through the paired-day
calculation detects growth of 0.7 minutes a day in 281 of 300 trials (94%).

## How far to trust the numbers

- **Minutes are estimates.** Every run is listed, but only a sample has its jobs read. The
  others get the mean of up to five reads before and five at or after their creation
  time, with the same workflow, stage and outcome. This is not the ten closest reads
  by elapsed time: a sparse side can include distant reads. Sums and means hold up well.
  The percentiles are smoothed, so
  with a low `read_share` the real tail is somewhat longer than p99 says.
  `read_share` says how large the sample is.
- **The `master` stage means the repository's default branch**, including repositories
  that call it `main`. Other branch/tag pushes go to `other`, unless the workflow name
  identifies a deployment.
- **Required failure logs take priority over sampling** within the job-read budget;
  excess runs stay unread for a later pass.
- **Waiting for a runner is not counted**, nor are GitHub's own rounding and price factors.
- **Repeats on a pull request** compare the branch's own tree. GitHub doesn't say which
  base a run was merged with, so a rerun after the base moved counts as a repeat. A green draft run never makes a
  later run a repeat, because many workflows skip their long jobs on drafts.
- **Runs are refreshed for two days**: those still running or waiting for
  approval, and those that failed (a rerun is almost always of a failure). A successful run rerun after it left the listing window
  is not seen.
- **Failed tests come from the log**: pytest, vitest and playwright are understood.
- **The test guards need junit artifacts** and read them within a day, before they expire.
  `missed_faults` works for pytest only and reports the pull requests it could not check as
  `unknown`. A test the PR's run didn't have yet, because it reached master or a PR ahead
  in the queue later, is `unknown` too: the test file at the run's head, or for a
  `pull_request` run at master as it was then, must define the test's function. Master's
  head then is taken from the ledger's last master run before it. So an inherited or
  generated test is `unknown` as well.
  `slower_tests` skips runs that were started again: their artifacts mix the reports of all
  attempts.
