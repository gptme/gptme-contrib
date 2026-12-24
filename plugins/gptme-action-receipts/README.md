# gptme-action-receipts — audit ledger and scope gate for agent tool calls

Records a hashed, append-only receipt of every gptme tool call *before* it runs,
and checks high-impact shell commands (`gh pr merge`, `git push --force`,
`gh repo delete`, `gh release delete`) against an operator allowlist of
repositories.

**Status:** experimental. The ledger format is stable. `warn` mode logs a
violation; `block` mode denies the call before it runs on gptme 0.37+ (older
gptme only logs that it could not block) — see [Known issues](#known-issues)
for what the gate does not model.

## Why

Autonomous agents occasionally do things nobody authorized — e.g. the
[gptme-contrib#1175](https://github.com/gptme/gptme-contrib/issues/1175)
unauthorized self-merge. This plugin gives you:

1. **An audit trail** — "what did the agent do, in which session, with which
   model, in which workspace" as one JSON line per action.
2. **A pre-action gate** — sensitive commands are checked against a
   `scope.yaml` allowlist before execution, so an out-of-scope merge is flagged
   in the log.

It is a pure hook plugin (no tools are added). Pairs well with
[gptme-hooks-examples](../gptme-hooks-examples/README.md) if you want to write
your own `TOOL_EXECUTE_PRE` hooks.

## Install

Not published on PyPI. Install into the same environment as gptme:

```bash
pip install "gptme-action-receipts @ git+https://github.com/gptme/gptme-contrib.git#subdirectory=plugins/gptme-action-receipts"
```

The package registers a `gptme.plugins` entry point, so once installed it loads
automatically. If you use a `[plugins] enabled` allowlist, add
`action_receipts` to it.

Alternatively, load it from a gptme-contrib checkout without installing
(PyYAML must be available):

```toml
# gptme.toml
[plugins]
paths = ["path/to/gptme-contrib/plugins/gptme-action-receipts"]
```

From Python, `from gptme_action_receipts import register; register()` registers
the hook manually.

## Receipts

Each tool call appends one line to `$XDG_DATA_HOME/gptme/receipts.jsonl`
(default `~/.local/share/gptme/receipts.jsonl`):

```json
{
  "session_id": "ses-abc123",
  "model": "claude-sonnet-4-6",
  "action_type": "shell",
  "target": "gh pr merge --squash 625",
  "workspace": "/path/to/workspace",
  "timestamp": "2026-07-04T18:00:00+00:00",
  "denied": false,
  "receipt_hash": "sha256:abc123..."
}
```

- `denied` is `true` when the call was denied at `TOOL_EXECUTE_PRE`, by this
  gate in `block` mode or by a higher-priority hook. It is part of the hashed
  payload. Receipts written before it existed have no `denied` field and still
  verify (each line is hashed on its own; there is no chain).

- `target` is the first 512 characters of the tool content (e.g. the shell
  command). For file-writing tools (`save`, `append`, `patch`,
  `patch_anchored`, `morph`) it is the **file path**, not the file body.
- `receipt_hash` is a deterministic SHA-256 over the other fields. It detects
  accidental corruption of a line; it is **not** tamper-proof — anyone who can
  write the ledger can rewrite a line and recompute the hash.
- Write failures are logged and never crash the agent.

Inspecting the ledger:

```bash
tail -10 ~/.local/share/gptme/receipts.jsonl | jq .
jq 'select(.action_type == "shell" and .session_id == "ses-abc123")' ~/.local/share/gptme/receipts.jsonl
jq -r '.action_type' ~/.local/share/gptme/receipts.jsonl | sort | uniq -c | sort -rn
```

## Scope gate

After writing the receipt, shell-type tool calls (`shell`, `bash`, `execute`)
are matched against the gated commands. The target repo is taken from `--repo`,
a positional argument, or the workspace's git remote, and checked against
`fnmatch` patterns in the scope manifest:

```yaml
# ~/.config/gptme/scope.yaml  (template: examples/scope.yaml)
version: 1
violation_action: warn   # 'warn' (default) or 'block' — see Known issues
scopes:
  merge_repos: [my-org/my-agent]     # gh pr merge
  force_push_repos: [my-org/*]       # git push --force / -f
  force_push_protected_refs: [master, main]  # branches no force push may rewrite
  repo_delete: []                    # gh repo delete
  release_delete: []                 # gh release delete
```

`force_push_repos` judges the repo a force push goes to. Routine PR work
(`git push --force-with-lease` after a rebase) hits many repos, so a repo list
short enough to mean anything blocks it, and `*` gates nothing. Set
`force_push_protected_refs` to judge the destination branch as well: a force
push whose destination matches one of these `fnmatch` patterns is denied in
every repo, whatever `force_push_repos` says. The destination is read from each
forced refspec (`src:dst`, `+src:dst`, `+name`, `refs/heads/name`); with no
refspec it is the branch `git push` would update (the current branch, or the
upstream branch under `push.default=upstream`), read through the same `git -c`
settings and the remote git would pick (`branch.<name>.pushRemote`,
`remote.pushDefault`); an explicit `HEAD` is always the current branch, and
under `push.default=upstream` a bare branch name is judged as itself and as the
branch it tracks (`heads/main` is `refs/heads/main`). A
destination the gate cannot determine (a glob refspec, `$VAR`, detached HEAD,
`--all`/`--branches`/`--mirror`, `push.default=matching`, a `remote.<name>.push`
refspec, or a `--config-env` variable or `git config` call it cannot read on a
push the command forces) is denied in `block` mode like an unresolved repo.
Command-text config arguments needing shell expansion are also unresolved,
even without a force flag, since the config may itself force the push.
The unreadable-config restriction includes a
concrete checkout path that does not exist yet (create the checkout in a
separate call before pushing, or give an explicit `src:dst` refspec).
One case is judged on its name alone: a bare branch name pushed from a directory
the gate cannot resolve (`cd "$WT" && git push -f origin feat`). Denying it would
block routine PR-branch rebases, and a repo-local `push.default=upstream` or
`remote.<name>.push` there that sends `feat` elsewhere goes unseen; use
`src:dst` when that matters. The key is off while empty or unset,
so existing manifests behave as before. `tmux`/`ipython` paths stay ungated.

In `warn` mode the gate is fail-open: a missing or unparsable manifest, or a
repo it can't resolve, never blocks. With no manifest every allowlist is empty,
so each gated command whose repo it resolves logs a `SCOPE VIOLATION` warning
(an unresolvable repo is skipped silently). In `block` mode it fails closed: a
sensitive command whose repo can't be resolved is judged as `<unresolved: …>`,
which only a `*` allowlist entry permits, and an unexpected error denies the
call. Run in `warn` for a while and add legitimate repos to the allowlist.

Matching is case-sensitive on command names (`GH PR ...` is not a `gh` command)
and case-insensitive on `violation_action` (`BLOCK` works).

The [operator guide](../../docs/plugins/gptme-action-receipts.md) covers the
warn → block transition and log interpretation in detail.

## Configuration

| Env var | Default | Description |
|---|---|---|
| `GPTME_RECEIPTS_LEDGER` | `$XDG_DATA_HOME/gptme/receipts.jsonl` | Ledger path override |
| `GPTME_SCOPE_MANIFEST` | `~/.config/gptme/scope.yaml` | Scope manifest path override |
| `GPTME_SESSION_ID` | `unknown` | Session ID fallback when gptme doesn't provide one |
| `GPTME_MODEL` | `unknown` | Model attribution; falls back to `CC_MODEL` |

## Limitations

- File-write tools are recorded but not gated.
- Only the four command families above are gated; anything else is
  recorded only.
- The ledger is append-only by convention, not enforced.

## Known issues

- **`block` needs gptme 0.37+.** It denies through `ToolExecutePreData.deny()`
  (gptme/gptme#4918). On older gptme the hook logs "not blocked" and the call
  runs; the receipt records `denied: false`.
- **The gate reads one shell command's text; it is not a shell.** It walks
  simple commands, `cd`/`pushd`/`popd`, `export`, subshells, `$(...)`,
  `bash -c`/`eval`, and `timeout`/`nice`/`sudo` prefixes. Text it cannot see into
  (backticks, process substitution, a heredoc fed to a shell, control-flow
  keywords, an unknown prefix such as `ssh host`) is judged as `<unresolved: …>`
  and denied in `block` mode.
- **Known gaps: deliberate obfuscation.** The gate is a tripwire against a
  well-meaning agent acting out of scope by mistake, not containment against
  someone hiding a command. These are not caught, and will not be chased here:
  interpreters that run a string (`awk system()`, `python -c`, `perl -e`),
  `$'\x67h'` and other quoting that spells `gh`/`git` without the letters,
  `"$(echo gh)"`, `X=gh; $X ...`, backtick quote tricks, and git config that
  retargets a push from a file the gate does not read (`git -c
  include.path=...`, a changed `HOME` or `XDG_CONFIG_HOME`). Use a sandbox or an
  OS-level permission when a hostile command is in scope. A push resolves to
  its `pushurl`, not only its fetch URL.
- **An escaped `\"` inside a wrapper's double quotes** (`bash -c "gh pr merge 5
  --body \"a; b\""`) is not unescaped, so the quote-aware cut can end the
  command at the `;` in the body: an in-scope merge can be denied, and with a
  single in-scope `-R` in that body and an out-of-scope current directory, a
  merge can be allowed. Quote the wrapper with single quotes.
- **A GraphQL query mixing literal text and a shell variable** (`-f query="mutation { ${OP}(...) }"`)
  is not denied; only a query that is entirely a variable is. Write the
  mutation out in the command.
- **State from an earlier call is mostly invisible.** gptme's shell is one
  persistent bash, but the gate sees one call at a time. The exceptions are
  `GH_REPO`, `GIT_DIR` and `GIT_CONFIG*`. Once a call that ran contains one of these names, other than
  as a plain `$VAR` / `${VAR}` read, that variable is tainted for the rest of the
  session (`GH_REPO` retargets `gh`; `GIT_DIR` retargets `git` and the checkout
  `gh` reads). The gate does not model which command wrote it, so `export`,
  `declare`, `read`, `printf -v`, `eval`, a pipeline stage or `VAR=x cmd` all
  taint, and so does any longer name containing one (`MY_GH_REPO`) or a commit
  message that mentions them. After that, a command that relies on the variable
  (a PR merge with no repo, a force push with no remote URL) is judged
  `<unresolved>`; only an explicit `--repo`, PR URL or remote URL resolves it
  (while `GIT_DIR` is tainted, an unforced push is resolved only by an explicit
  `src:dst` refspec or a tags-only form; a remote URL alone does not resolve it).
  A `GIT_CONFIG*` taint can rewrite any push URL, so there not even an explicit
  remote URL resolves a force push; run it from a fresh session.
  Assigning the variable again in the same call does not make it known: whether
  that assignment reaches the shell depends on subshells, pipeline stages and
  background jobs. A push with no force flag is also judged
  `<unresolved>` while `GIT_DIR` is tainted, because the checkout's git config
  could force it. An explicit `src:dst` refspec or a tags-only push is not.
  A call that does not run (denied by the gate in block mode, or by a hook that ran before this one)
  taints nothing; a hook ordered after it can still veto a call this gate has
  already recorded, which over-blocks later bare merges and unforced pushes rather than letting one
  through. gptme's native `gh` tool runs outside the persistent shell, so it
  neither reads nor adds to that taint. The
  per-session table is not bounded: forgetting a session would make the gate
  trust a checkout the live shell no longer matches. `source`, `.`, `set -a` and
  an `eval`/`export` of an expansion taint `GH_REPO` and `GIT_DIR`, because the
  gate cannot see what they set. That includes `source .venv/bin/activate` and
  `eval "$(ssh-agent -s)"`: afterwards, name the target (`--repo`, or a remote
  URL for a force push). An unforced push is not affected. They do not taint `GIT_CONFIG*`, which would leave no
  way to force push in that session, so a sourced file that sets an `insteadOf`
  rewrite is a known gap. A function or alias defined earlier, or a name built at
  runtime that sets them, is still not known.
- **Git config settings fail closed.** A `GIT_CONFIG_GLOBAL` or
  `GIT_CONFIG_SYSTEM` naming a file (not empty or `/dev/null`), or a
  `url.*.insteadOf` rewrite or a `remote.*.url` in `-c`, `--config-env` or `GIT_CONFIG_*`, leaves a
  force push unresolved. A force push inside text the gate does not parse
  (`script -c "..."`) is unresolved when the call names any `GIT_CONFIG*`
  variable or such a rewrite. An earlier call that named `GIT_CONFIG*`
  taints these variables too. A rewrite already
  saved in `.git/config` or `~/.gitconfig` (`git config url.X.insteadOf Y`), or in a
  `GIT_CONFIG_*` variable gptme itself was started with, is a
  known gap for an explicit push URL: the gate judges the URL as written.
- **A quoted command name is data only for print/search commands.**
  `rg "<command>" dir/` is allowed; the same text after `ssh`, `xargs` or a pipe
  to a shell is not.
- **A script written in one call and run in another is not read.**
  `echo '...' > m.sh; bash m.sh` passes: the gate sees `bash m.sh`, not the file
  it runs. The same goes for a command read from a file or built from a
  variable at runtime.
- **Decoded or downloaded commands are unresolved.** `eval "$(… | base64 -d)"`,
  a bare `$(… | base64 -d)` and `bash -c "$(curl …)"` count as an unresolved
  merge, because the gate cannot see what they run. `eval "$(ssh-agent -s)"` is
  not judged a merge, but it does taint the session (see "State from an earlier
  call").
- **A shell expansion among a gh command's arguments is unresolved.** An
  unquoted `$ARGS` or `$(...)` can expand to `-R other/repo`, so it gets the
  same treatment as a `$PR` selector. Values of `--body`, `--subject` and the
  other value flags are not read: the gate cannot tell a quoted `"$MSG"` from
  an unquoted one that word-splits.
- **A force push is judged against every push URL** of its remote
  (`git remote get-url --push --all`), not the fetch URL.
