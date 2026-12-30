# gptme-ci-ledger

What GitHub Actions costs per merged pull request, in each repository and stage, and a
warning when it gets worse again. It reads through the `gh` command; public repositories
need only read access.

```bash
gptme-ci-ledger --config ci-ledger.toml --db ci.sqlite collect            # every few hours
gptme-ci-ledger --config ci-ledger.toml --db ci.sqlite report             # JSON
gptme-ci-ledger --config ci-ledger.toml --db ci.sqlite note-prs [--post]  # comment on PRs that slow the tests
```

`collect` doesn't start on a repository when under 1,500 API calls are left in the hour.
To start with history, run `collect` once with `--hours 336 --jobs 250`.

## Configuration

```toml
[repos."owner/name"]          # this line is enough to be measured
budget = 180                  # runner minutes per merged PR, until the repo has a budget file
guards = ["cost", "repeats"]  # guards that may raise an alert; the others are only shown
partial_on_pr = ["test.yml"]  # workflows that run only some of the tests on a pull request
publish_on_master = ["images.yml"]  # publish from every master commit, so never a repeat there
junit_artifacts = ["junit-*"] # artifacts with junit files, for the two test guards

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

`report` gives each guard a `ratio` (above 1 is broken) and says whether it is `enabled`.
Turning a broken guard into a task or a page is up to the caller.

## How far to trust the numbers

- **Minutes are estimates.** Every run is listed, but only a sample has its jobs read. The
  others get the mean of the read runs with the same workflow, stage and outcome.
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
- **Runs are refreshed for two days**: those still running, and those that failed (a rerun
  is almost always of a failure). A successful run rerun after it left the listing window
  is not seen.
- **Failed tests come from the log**: pytest, vitest and playwright are understood.
- **The two test guards need junit artifacts** and read them within a day, before they expire.
  `missed_faults` works for pytest only and reports the pull requests it could not check as
  `unknown`.
  `slower_tests` skips runs that were started again: their artifacts mix the reports of all
  attempts.
