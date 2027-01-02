# Isolated issue resolver

An issue-resolver whose model-driven agent never shares a process, user,
filesystem or token with the step that publishes its work. It replaces
"agent and publisher in one job" designs, where the agent runs next to a
`contents: write` token.

## Design

```txt
issue_comment (/gptme-resolve, OWNER/MEMBER/COLLABORATOR)
  generate job   contents: read, no GitHub token
    bwrap --unshare-all --disable-userns, minimal root, no host /proc, empty env
    agent --TCP 127.0.0.1--> loopback_forward --unix socket--> llm_proxy --> provider
    output: patch.diff + status.json (nothing else)
  publish job    contents: write, pull-requests: write, persist-credentials: false
    fresh checkout at GITHUB_SHA + tools at a pinned contrib SHA
    patch_gate (patch as data) -> write-tree/commit-tree -> push gptme-bot/issue-N
    PR title/body/branch from the trigger, never from agent text
```

| Module | Role |
|---|---|
| `isolated_generate.py` | bubblewrap sandbox over a workspace copy. Only the patch and status come back. |
| `llm_proxy.py` | Unix-socket proxy with a fixed upstream, exact path/model/key allowlists, max_tokens clamp and request budget. It injects the provider key. Only tools the agent runs itself and inline content pass, nothing the provider would fetch. |
| `loopback_forward.py` | Binds 127.0.0.1 inside the sandbox netns, relays to the proxy socket, then execs the agent. If the relay dies, connections are refused (fail closed). |
| `patch_gate.py` | Deny-by-default patch parser. It accepts only mode-100644 text modify/add/delete and refuses `.git*`, `.github/`, symlinks, submodules, renames, binary or quoted paths, and lines smuggled past a hunk's count. |
| `publish.py` | Trusted publisher. Trigger-derived metadata; refuses a dirty or off-base checkout, auth persisted in local config, URL rewrites, and its own code inside the checkout. Hooks are off and auth lives only in the push env. |
| `jobs.py` | One CLI entry point per job: `generate` (bwrap preflight that refuses without a working sandbox, `git archive` export with the repository's export attributes off) and `publish` (artifact as bounded data, `base_sha` must equal `GITHUB_SHA`). |
| `agent-requirements.txt` | Hash-locked, wheels-only agent install (`gptme==0.41.2`, 80 pins), compiled from `agent-requirements.in` with `uv pip compile --generate-hashes --python-version 3.12 --python-platform x86_64-manylinux_2_39`. |
| `resolve-workflow.template.yml` | The two-job workflow. Copy it into the target repository. |

## Deploying to a repository

Two ways: call `.github/workflows/issue-resolver.yml` in this repository as a
reusable workflow (its header shows how; it takes the `gptme-resolve` label or a
`/gptme-resolve` comment), or copy the template:

1. Copy `resolve-workflow.template.yml` to `.github/workflows/`. Set
   `PIN-TOOLS-SHA` to a gptme-contrib commit that contains this directory.
2. Add the `ISOLATED_RESOLVER_SCOPED_INFERENCE_KEY` secret: a dedicated key with
   a provider-side spend limit. It reaches only the proxy process in the
   generate job.
3. Enable **Settings → Actions → General → Allow GitHub Actions to create and
   approve pull requests**. Without it, the publish job pushes the branch, but
   `gh pr create` is refused.
4. Remove or disable any older resolver workflow that runs an agent next to a
   write token.

The runner must be GitHub-hosted `ubuntu-24.04`, or another host where
unprivileged user namespaces work. The workflow relaxes
`kernel.apparmor_restrict_unprivileged_userns` on the ephemeral VM, and the
preflight refuses to start an agent if the sandbox fails. There is no
unsandboxed fallback.

A workflow calling `jobs.py generate` directly can select the files or
directories the agent receives with repeated literal `--path` arguments, for example
`--path README.md --path docs`. Without these arguments it exports the full
tree. This lets a small task run on a repository whose full tree exceeds the
sandbox's limits or includes unavailable links outside the selected paths.
The selected files keep the normal extraction checks. Files outside the export
are also absent from the generation baseline, so publication preserves them.
The agent may create files outside the selection at paths absent from the base
commit, under the normal patch rules. Writing an existing tracked path outside
the selection produces an add-patch that publication refuses.

The reusable workflow exposes the same selection as the optional `export-paths`
string input: one literal repository path per line, with blank lines ignored.
Omitting it (or passing an empty string) keeps full-tree export. For example,
a caller that only needs the README and docs can set:

```yaml
with:
  export-paths: |
    README.md
    docs
```

This selects the initial workspace, not a patch allowlist; the publication
rules above still apply. Pin the reusable workflow to a commit containing
this input before using it.

## Generation diagnostics

After generation, before proxy teardown, the trusted launcher writes one
`proxy_outcomes` JSON line to stderr (the Actions step log). It contains counts of fixed categories, never
agent output, provider error bodies, headers, keys, model names or prompts.
The two-file artifact and the publisher's status validation are unchanged.

Categories distinguish proxy policy rejection and local request-budget exhaustion
from upstream success, redirects, bad requests (400), authentication/authorization
errors (401/403), payment required (402, or Anthropic's 400 for an empty credit
balance), missing endpoint (404), rate limiting
(429), server errors, other HTTP errors, transport errors, and oversized replies.
Requests that consumed a budget slot but have no recorded completion at snapshot
time appear as `upstream_unfinished` (for example a slow request when the agent
times out). The launcher does not wait indefinitely for handler threads.

These are observations, not a diagnosis of the agent's exit: HTTP 200 does not
prove that an edit succeeded, and payment required does not identify which spending limit
was reached. Empty counts mean no classified proxy outcome was observed; they do
not establish why the agent failed. Agent stdout/stderr remain discarded. The
JSON line is a diagnostic record within stderr, not a promise that all stderr is
JSON; a launcher refusal can also emit its existing `refused:` line.

A successful run can show up to three `proxy_request_rejected`. gptme asks its
small default model for a chat name after each of its first replies, and the
proxy allows only the configured model. Those refusals do no harm.

## Verification

- `pytest scripts/github_isolated_resolver` passes. It uses no network, no
  model, temp Git repos and a local bare remote only. Most tests need `bwrap`
  and are skipped without it.
- Live smoke (2026-12-14, private disposable repository, GitHub-hosted
  ubuntu-24.04): real gptme 0.39.0 in the sandbox reached
  `deepseek/deepseek-v4-flash` through the proxy (3 requests). The publish job
  opened a PR whose diff was exactly the requested one-line file, and the key
  never entered the sandbox. An earlier live run whose agent failed to start
  published nothing. Fake-agent runs of the same workflow showed that a plain
  comment skips both jobs and that a repeat trigger updates the same branch
  without opening a second PR.
- Hash-locked agent install on a GitHub-hosted ubuntu-24.04 runner
  (2026-12-29): [run 52737286451](https://github.com/gptme/gptme-contrib/actions/runs/52737286451)
  installed the locked agent and opened a draft pull request.
- Wheel download (2027-01-01): every wheel in the `gptme==0.41.2` lock downloaded
  with the workflow's pip flags on Python 3.12.

Not yet exercised: self-hosted/ARC runners, and a trigger attempt from a
non-member account.

## Limits

- The provider key can still be *used* by the agent, within the proxy's
  model/token/request budget. It cannot be read.
- The agent can write anything into the patch that the gate accepts, including
  files your workflows execute (`conftest.py`, test files, `package.json`
  scripts, a Makefile). `.github/` changes are refused outright, but that does
  not make the patch safe to run. Treat the PR as untrusted code.
- The branch is in the repository itself. The publish job pushes and opens the
  PR with the workflow's `GITHUB_TOKEN`, and GitHub does not start `push` or
  `pull_request` workflow runs for events made with that token, so CI does not
  run on the patch by itself. Anything that does start it (a push or "Update
  branch" by a person, closing and reopening the PR, a `workflow_dispatch` on the
  branch) runs the patch with the repository's CI secrets. Review the diff
  first. As defense in depth, exclude `gptme-bot/**` from secret-holding
  `push`/`pull_request` workflows, or keep those secrets behind an environment
  that requires approval.
- Two `/gptme-resolve` comments on one issue are serialized per job, not as a
  pipeline: if run A's publisher is delayed past run B's whole generation, A
  force-pushes `gptme-bot/issue-N` after B and the PR shows the older request.
  The newest comment's run normally publishes last; re-comment to repeat it.
- Files with CRLF line endings (or any CR or NUL byte in the changed lines or
  their context) cannot be changed. The generate job refuses such a patch and
  names the file.
- Prompt injection is not prevented. The boundary is authority, not text
  filtering. The agent gets the issue's raw title and body, including text
  GitHub does not show, such as HTML comments. Before you start a run on
  someone else's issue, read its source: `gh issue view N --json title,body`.
  The run gets the text as it is when you start it, so an edit between your
  reading and your comment or label reaches the agent. Review the pull request
  in any case.
