# GitHub Hygiene Action (warning-only)

Prototype of a gptme-powered GitHub Action that posts at most **one
warning-only comment** on newly-opened issues covering:

- **Likely duplicates** — scanned against recent open issues
- **Missing info** — version, OS, repro steps, expected vs actual
- **Routing suggestion** — a concrete routing problem supported by the issue context

It never closes issues, never edits labels, never edits the issue body. If the
model finds nothing to say it emits the sentinel `NO_ISSUES` and the
orchestrator skips commenting. Missing optional component labels alone are
not a reason to comment; label names and conventions must not be invented.
Code and test follow-ups only need reproduction details relevant to their
specific problem.

Inspired by OpenCode's `duplicate-issues.yml`/`triage.yml` pattern, with the
aggressive 2-hour auto-close policy deliberately left out. See the Bob research
note linked from the PR for the full peer analysis.

## How it runs

The model reads text that strangers wrote, so it never runs next to a token that
can write. `issue_hygiene.py` has three steps, in two jobs:

| Step | Job | Has | Does |
|---|---|---|---|
| `prepare` | `generate`, read-only | GitHub token (read) | Writes the issue and up to 15 recent titles to a JSON file |
| `generate` | `generate`, read-only | model key | Asks the model once, without tools, and saves its text |
| `post` | `post`, `issues: write` | GitHub token (write) | Checks the text and posts it |

- **Only a text file reaches `post`.** It must be UTF-8, at most 4,000 bytes, and
  either a warning or exactly `NO_ISSUES`. The repository and issue number come
  from the workflow's trigger.
- **A tool call is refused, never run.** `generate` calls gptme's model adapter
  directly, so there is no chat loop, hook, plugin or local config.
- **No links or HTML.** The sections need nothing but `#N`, so text with `//`,
  `](`, a Markdown reference definition, `www.` or a tag is refused. Duplicate
  reasons use the model's own words, not copied issue titles.
- **A failure posts nothing.** An empty, broken or late answer fails the job.
- **Comments can't ping anyone:** `@name` is broken up before posting.

The key must be an Anthropic (`sk-ant-`) or OpenRouter (`sk-or-`) key with a spend
limit, saved as the `ISOLATED_RESOLVER_SCOPED_INFERENCE_KEY` secret. gptme is
installed from the resolver's hash lock,
`scripts/github_isolated_resolver/agent-requirements.txt`.

## Idempotency

Every comment posted by this orchestrator leads with an HTML marker:

```
<!-- gptme-issue-hygiene: v1 -->
```

An issue that already has the marker is skipped before the model is asked, and
checked again right before posting. Runs for one issue wait for each other. The
marker is versioned on purpose: a schema-breaking change (new sections, different
output contract) must bump `v1` to `v2` so already-processed issues can be
re-evaluated.

## Local dry-run

```shell
# Needs gh, and a Python that has gptme for the second step
cd scripts/github_hygiene
python3 issue_hygiene.py prepare --repo gptme/gptme-contrib --issue 123 --out /tmp/request.json
HYGIENE_MODEL_KEY=... python3 issue_hygiene.py generate --request /tmp/request.json --out /tmp/result.txt
python3 issue_hygiene.py post --repo gptme/gptme-contrib --issue 123 --result /tmp/result.txt --dry-run
```

## Tests

```shell
uv run pytest scripts/github_hygiene/test_issue_hygiene.py -v
```

The `generate` tests run the real gptme library against a local server.

## Other repositories

The workflow can only be started by hand in this repository. It used to be
callable from others, but checked out the caller's code, where these scripts
don't exist. To offer it again, check out this repository at a fixed commit, as
`issue-resolver.yml` does.

## Staged rollout

1. **Land the prototype behind manual dispatch** on `gptme-contrib` only.
2. **One week warning-only** on `gptme-contrib`; audit comments for
   false-positive rate.
3. If FP rate is low, promote to `gptme/gptme`.
4. Only then consider expanding beyond hygiene (e.g. label application).

Do not copy OpenCode's 2-hour auto-close window until the false-positive rate
is demonstrated low on a small repo first.
