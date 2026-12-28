# Shared-worktree Git helpers

`git-safe-commit`, `git-safe-pull` and `git-safe-push-master` share a commit
flock for cooperating operations. Ordinary editors and other filesystem writers
do not acquire it. Never remove the lock pathname to resolve contention.

## Setting up a shared checkout

`setup-shared-checkout.sh [--check] [REPO]` prepares a checkout several sessions
commit to: it sets `safety.sharedCheckout=true` (the opt-in for the Claude Code
guard in `scripts/claude-code-hooks/`), `pull.ff=only` and local
`rebase.autoStash=false`/`merge.autoStash=false`, and installs a pre-commit hook
that execs `pre-commit-auto-stage`. That hook serializes on the commit flock and
runs prek/pre-commit with `--files <staged paths>`, so unlike a plain
`prek install` hook it never stashes other sessions' unstaged changes. An
existing different hook is kept as `pre-commit.bak.<timestamp>`; `--check`
reports what is missing and exits 1. All four helpers need `flock`
(macOS: `brew install flock`). See `lessons/workflow/shared-checkout-git-safety.md`.

Both setup and `--check` refuse a `core.worktree` entry in a conventional main
checkout's shared `.git/config`, before changing config or installing hooks.
Run `--check` at session startup, **before** pull, status-based cleanup or restore:
a leaked value can make the main checkout show another worktree's files as its
own dirty changes, even when the target no longer exists. The warning names the
common config and prints a shell-quoted, file-anchored repair command. Preserve
that config and coordinate with other sessions before deciding to unset the
value; do not restore the apparent dirty files or bypass hooks with `--no-verify`.
This check never repairs automatically and does not identify the writer. One known
writer is uv older than 0.11.8: run in a commit hook from a linked worktree, it
runs `git init` for an uncached git dependency without clearing `GIT_DIR` and
`GIT_WORK_TREE`. Upgrade uv before repairing, or the value comes back.
Submodule configs, separate Git directories not named `.git`, and per-worktree
`config.worktree` entries are not flagged. The `.git` basename is a heuristic:
a separate Git directory itself named `.git` is also refused, even when its
`core.worktree` is intentional. A self-pointing shared value is refused too.
For these intentional layouts, preserve the value and configure the safety
settings/hooks manually; do not blindly run the suggested repair command.
It is an explicit setup/startup check, not a periodic monitor or a new
commit-hook check; existing installations must invoke `--check` to use it.

## Committing from a dirty shared checkout

`git-safe-commit` refuses to run pre-commit while other files have unstaged
changes. `git-safe-commit --scope-only <paths> -m "..."` commits exactly those
paths instead of waiting for the other sessions:

- Checks run against a private index (HEAD plus the named paths), so they do not
  see what other sessions have staged. A generated prek/pre-commit hook is
  replaced by `prek run --files <paths>` (or `pre-commit`), which never stashes.
  `pre-commit-auto-stage` and the dotfiles hook already work that way and run as
  they are. Any other pre-commit hook is refused unless
  `GIT_SAFE_COMMIT_DIRTY_GUARD=off` says it is safe.
- Only `pre-commit` is skipped in the commit itself. `commit-msg` and the other
  hooks still run, unlike with `--no-verify`.
- A path that changes after its checks, or an uncommitted check config, aborts
  the commit. An abort unstages what the run staged.
- `--all-staged`, `--allow-empty`, `--no-verify`, `--amend`,
  `--pathspec-from-file` and exclusion pathspecs are refused.

Paths are committed whole: check that nobody else is editing the same file.

## Committing a file under an ignored directory

`git-safe-commit --force-add <files> -m "..."` (or `-f`) stages the named files
with `git add -f`, for the odd tracked file inside an ignored directory, such as
a script in an ignored `bin/`. It works with `--scope-only`. It takes existing
files only and refuses directories, globs, pathspec magic, `--all-staged` and
`--pathspec-from-file`: force-adding a directory would stage everything ignored
beneath it. If a whole directory belongs in git, unignore it in `.gitignore`.

## Safe-push publication and local materialization

`git-safe-push-master` derives the remote/trunk, fetches, and publishes a linear
fast-forward when it can. On divergence it replays the local commits off-tree onto
the remote trunk, keeping each message, trailer and author, and falls back to one
squash commit only when the replay cannot reproduce the merged tree exactly (a
conflicting pick, or a local merge carrying content of its own). A squash
preserves the resulting committed tree but collapses the local commit window.
Local trunk moves only after successful publication, using a compare-and-swap
ref update.

Publishers serialize on `.git/push.lock`. The commit flock is held only while the
helper reads or moves local trunk, so commits can land during the fetch and during
a fast-forward push. Commits made during the fetch go out in the current run;
commits made during a successful fast-forward push are published by the next run. After a fast-forward push
the helper says how many newer local commits are still unpublished, and warns if
local trunk no longer contains the commit it published. A divergent publish moves
local trunk and keeps the commit flock until that is done.

After a replay or squash, the helper separately attempts to materialize upstream changes
into the index and working tree. Publication success does **not** mean every
local path now matches the published tree. The summary reports updated,
skipped and failed groups, including an all-skipped run.

A changed group is admitted only when its entire index matches the old local
commit (mode, object and stage) and disk matches its tracked file types, raw
bytes, symlink targets and executable modes. Missing tracked paths, untracked
or ignored collisions, staged changes, flagged index entries, special files
and submodules are retained rather than overwritten. Proper ancestors must be
real directories with no index leaf. File/directory transitions are checked as
a unit, including unexpected or dirty descendants; ordinary sibling paths can
still update independently. Names are NUL-delimited and pathspecs literal.

When `index.lock` blocks a restore, each retry rechecks the live index, flags,
ancestors and disk against the old commit. A sibling change during contention
skips that group and records it in `gsc-unreconciled.tsv`; a prior clean check
does not authorize overwriting later work.

Every changed group is recorded in `gsc-unreconciled.tsv` before the first
restore, and its row is removed once it is restored. A killed run therefore
leaves rows for the files it did not reach. SIGTERM and SIGHUP are ignored from the
ref move until the restores are done, and blocked for the materializer's git
children, because git replaces an ignored signal with its own handler once it holds
`index.lock`.

Checks intentionally use raw bytes without clean filters. A file that Git
considers clean only after normalization/filtering may therefore be skipped.
This is conservative preservation, not a promise to materialize every Git-clean
path. Git's restore may still apply configured checkout transformations to
admitted paths.

**Concurrency boundary:** quiesce uncoordinated filesystem writers during
materialization. Checking a path followed by restoring it is not atomic against
an editor changing it between those steps. The flock does not fix that race.
A failed restore can be partially applied; the helper stops further restores,
warns, and retains publication success. It does not attempt destructive rollback.

If a path is skipped or a local ref update fails, inspect disk, index and refs
separately. Preserve local work and coordinate path-scoped reconciliation with
its owner. Never recover a shared checkout with `git reset --hard`, stash,
force-push, or a blanket checkout. Re-running an already-in-sync push does not
replay a prior materialization step.

## Preview

`--help` performs no Git operation or lock acquisition. Unknown arguments fail
before Git. `--dry-run` fetches, takes the commit lock (not the push lock), then previews without
publication, local-trunk update, index changes or filesystem materialization.
Fetch updates tracking metadata and merge-tree computation may write Git objects.
A successful preview is not a publication receipt.

## Regression coverage

`tests/test_git_safe_push_trunk.py` covers CLI/trunk/publication behavior.
`tests/test_git_safe_push_materialization.py` uses isolated local/bare/peer
repositories and asserts remote publication independently of local preservation.
`TEST_SAFE_PUSH_SCRIPT` can point the latter at an exported baseline executable
for RED verification without replacing the current implementation.

## Path-scoped direct publication (`direct-publish-policy.py`)

The global `pre-commit` and `pre-push` hooks block direct default-branch
commits and pushes except for allow-listed repositories. `direct-publish.json`
(next to `allowed-repos.conf`; absent or empty means no exception) can name an
**exact** `github.com/owner/name` identity, its protected branch, and whole-path
globs (`*` never crosses `/`, no `**`) that may be published directly.

Both hooks call `scripts/git/direct-publish-policy.py` from *their own install
root*, never from the repository being committed or pushed. A missing, broken
or non-approving checker or config leaves the block in place, and every other
guard (identity, mass-delete, force-reset, submodules, hook runners, worktree
tracking) still runs on an approved change.

Approval is conservative. Pre-commit checks the staged index; pre-push checks
each tuple's own `remote_old..local_new` range, **per outgoing commit** (a code
add/revert cannot hide in the net diff). It denies a zero/unknown/unavailable
old tip, deletion, non-fast-forward, merge or root commits, ranges over 100
commits, renames crossing the allowed boundary (both paths are checked as a
deletion and an addition), type changes, and any symlink, submodule or executable
entry. Renames between two allowed paths qualify. Paths must be plain, free of
control characters, traversal and dot-components (`.github`, `.git*`), and match
an `allow` glob.
The push destination URL must match the configured identity exactly: hostile
lookalikes (userinfo, ports, extra path, other hosts) are rejected.

The checker classifies *paths and modes only*. Whether prose contains something
runnable stays the committer's judgment. Tests:
`tests/test_direct_publish_policy_hooks.py`.

## Global hooks install (`install-global-hooks.sh`, `check-global-hooks-drift.py`)

Agents on one machine share `core.hooksPath`. Pointing it into a working
checkout of this repo makes every `git checkout` there silently change the
hooks for every session and timer. `install-global-hooks.sh` installs the hooks,
the guards they reach by path walk (mass-delete, worktree push guard, auto-merge
disarm, direct-publish policy) and the `gptme_coordination` package from a git
**ref** (default `origin/master`) into `~/.local/share/git-hooks`. The swap is
atomic (Linux `renameat2` / macOS `renamex_np`; unsupported exchanges fail
without replacing the live tree), the manifest records every hash, and the
walk-up is verified before replacement. Pass
`--activate` to set `core.hooksPath`. Run the installer from the same ref it
installs from:

```bash
git -C "$CONTRIB_DIR" show origin/master:scripts/git/install-global-hooks.sh > /tmp/install-hooks.sh
CONTRIB_DIR="$CONTRIB_DIR" bash /tmp/install-hooks.sh --workspace "$AGENT_WORKSPACE" --activate
```

An agent workspace can overlay three files from an immutable commit of its own
repo: `--session-hook-ref` (`prepare-commit-msg`), `--publish-policy-ref`
(`direct-publish.json`) and `--allowed-repos-ref` (`allowed-repos.conf`).
Reinstalls keep each recorded overlay SHA. The commit is kept reachable under
`<ref_namespace>/{session-trailer,direct-publish,allowed-repos}` (default
`refs/agent-hooks`). Optional `config/git/global-hooks.json` in the workspace
chooses the overlay source paths and namespace. Validation stays in the
installer, keyed by overlay kind:

```json
{"ref_namespace": "refs/agent-hooks",
 "overlays": {"session_hook": {"source": "scripts/git/prepare-commit-msg-session-trailer"},
              "publish_policy": {"source": "config/git/direct-publish.json"},
              "allowed_repos": {"source": "dotfiles/.config/git/allowed-repos.conf"}}}
```

The machine-local `~/.config/git/allowed-identities.conf` is copied into the
installed config directory and hashed in the manifest, not extracted from a
ref. Configure that file and `git config --global user.email` before installing:
the installer refuses a missing or disallowed global identity before replacing
the live tree. Reinstall after changing the local policy; the drift checker
reports local changes separately from upstream staleness. For a curated
`allowed-repos.conf`, commit it in the workspace and pass `--allowed-repos-ref`
so the contrib template does not replace your policy.

`--pin PATH=REF` takes one path from an unmerged ref. A reinstall refuses to
drop a recorded pin unless `--drop-pins` is passed.
`check-global-hooks-drift.py [--workspace DIR] [--json]` reports hooks served
from a working tree, tampered or missing files, and an unreachable guard as
critical. Stale files, leftover pins and unversioned hooks are warnings. Exit
0 means clean, 1 warnings, 2 critical. Tests: `tests/test_global_hooks_install.py`.
