#!/usr/bin/env bash
# Prepare a checkout that several agent sessions (or hosts) commit to.
#
# Usage: setup-shared-checkout.sh [--check] [REPO]   (REPO defaults to cwd)
#
# What it does, all local to REPO (nothing global, nothing pushed):
#   1. git config safety.sharedCheckout true   -> opts the repo into the Claude
#      Code guard (scripts/claude-code-hooks/shared-checkout-git-guard.py).
#   2. git config pull.ff only, rebase.autoStash false, merge.autoStash false
#      -> a pull in a dirty tree refuses instead of silently stashing other
#      sessions' work (an orphaned or conflicting autostash loses it).
#   3. Installs a pre-commit hook that execs scripts/git/pre-commit-auto-stage:
#      commits are serialized on .git/commit.lock and hooks run with
#      --files <staged paths>, so they never stash unstaged changes the way a
#      plain `prek install` / `pre-commit install` hook does.
#
# The hook locates gptme-contrib through $HOME when this checkout lives under
# $HOME, so a .git synced between hosts with different home paths keeps working.
# An existing different hook is kept as pre-commit.bak.<timestamp>.
#
# --check reports the current state and exits 1 if anything is missing.

set -euo pipefail

CHECK=0
REPO="."
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    -h | --help)
      sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    -*)
      echo "setup-shared-checkout: unknown option $arg" >&2
      exit 2
      ;;
    *) REPO="$arg" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
AUTO_STAGE="$SCRIPT_DIR/pre-commit-auto-stage"
MARKER="setup-shared-checkout.sh"

if ! git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
  echo "setup-shared-checkout: $REPO is not a git repository" >&2
  exit 2
fi
# --git-common-dir may be relative to REPO, not to our cwd.
COMMON_DIR="$(cd "$REPO" && cd "$(git rev-parse --git-common-dir)" && pwd -P)"

# Read the common file directly: --show-toplevel follows a leaked core.worktree
# and can point at another session's files (or a directory that no longer exists).
# The .git basename is a heuristic: submodules and differently named separate
# Git directories are excluded, but a separate Git directory named .git also
# needs manual review. Never remove an intentional core.worktree automatically.
if [ "$(basename "$COMMON_DIR")" = ".git" ] &&
  git config --file "$COMMON_DIR/config" --get-all core.worktree >/dev/null 2>&1; then
  echo "warning: core.worktree is set in shared config $COMMON_DIR/config" >&2
  echo "Git may be showing another worktree's files as this checkout's changes." >&2
  echo "Do not restore those files or bypass hooks with --no-verify." >&2
  echo "Preserve the config and coordinate with other sessions before repair." >&2
  echo "A known cause is uv older than 0.11.8 in a commit hook: check 'uv --version' and upgrade first." >&2
  printf 'After confirming this is an unintended redirect, repair with:\n  git config --file %q --unset-all core.worktree\n' "$COMMON_DIR/config" >&2
  exit 1
fi

if [ -n "$(git -C "$REPO" config --get core.hooksPath || true)" ]; then
  HOOKS_PATH_SET=1
else
  HOOKS_PATH_SET=0
fi
HOOK="$COMMON_DIR/hooks/pre-commit"

# Escape a path for a double-quoted shell string (\ " $ ` are special there),
# so a checkout path with shell metacharacters can't run code in the hook.
dq_escape() { printf '%s' "$1" | sed 's/[\\"$`]/\\&/g'; }

# Location of pre-commit-auto-stage as written into the hook.
case "$AUTO_STAGE" in
  "$HOME"/*) HOOK_TARGET="\$HOME/$(dq_escape "${AUTO_STAGE#"$HOME"/}")" ;;
  *) HOOK_TARGET="$(dq_escape "$AUTO_STAGE")" ;;
esac

hook_body() {
  cat <<EOF
#!/usr/bin/env bash
# Installed by gptme-contrib scripts/git/$MARKER: serialize commits and run
# hooks on staged files only (never stash other sessions' unstaged changes).
HOOK="$HOOK_TARGET"
if [ ! -x "\$HOOK" ]; then
  echo "pre-commit: \$HOOK not found (is gptme-contrib cloned at the same path on this host?)" >&2
  exit 1
fi
command -v flock >/dev/null 2>&1 || { echo "pre-commit: flock not found (macOS: brew install flock; Linux: util-linux)" >&2; exit 1; }
exec "\$HOOK" "\$@"
EOF
}

# key=value pairs (no associative arrays: macOS ships bash 3.2).
WANT="safety.sharedCheckout=true pull.ff=only rebase.autoStash=false merge.autoStash=false"

# Values are compared as git resolves them (--type=bool normalizes yes/on/1),
# so a per-worktree override (extensions.worktreeConfig) or another scope
# that wins is caught, not just the local file.
effective() {
  case "$2" in
    true | false) git -C "$REPO" config --type=bool --get "$1" 2>/dev/null || true ;;
    *) git -C "$REPO" config --get "$1" 2>/dev/null || true ;;
  esac
}

missing=0
for pair in $WANT; do
  key="${pair%%=*}"
  want="${pair#*=}"
  have="$(effective "$key" "$want")"
  if [ "$have" != "$want" ]; then
    if [ "$CHECK" = 1 ]; then
      missing=1
      origin="$(git -C "$REPO" config --show-scope --get "$key" 2>/dev/null | cut -f1 || true)"
      echo "missing: git config $key $want (effective: ${have:-unset}${origin:+ from $origin config})"
      continue
    fi
    git -C "$REPO" config --local "$key" "$want"
    if [ "$(effective "$key" "$want")" != "$want" ] &&
      [ -n "$(git -C "$REPO" config --worktree --get "$key" 2>/dev/null || true)" ]; then
      git -C "$REPO" config --worktree "$key" "$want"
    fi
    if [ "$(effective "$key" "$want")" = "$want" ]; then
      echo "set: git config $key $want"
    else
      missing=1
      echo "warning: git config $key is still overridden (effective: $(effective "$key" "$want"))" >&2
    fi
  fi
done

if [ "$HOOKS_PATH_SET" = 1 ]; then
  echo "warning: core.hooksPath is set; install the pre-commit hook there by hand" >&2
  missing=1
elif [ -f "$HOOK" ] && [ "$(cat "$HOOK")" = "$(hook_body)" ] && [ -x "$HOOK" ]; then
  :
elif [ -f "$HOOK" ] && [ "$(cat "$HOOK")" = "$(hook_body)" ]; then
  # Git ignores a hook without the executable bit.
  if [ "$CHECK" = 1 ]; then
    echo "missing: executable bit on $HOOK"
    missing=1
  else
    chmod +x "$HOOK"
    echo "fixed: made $HOOK executable"
  fi
elif [ "$CHECK" = 1 ]; then
  echo "missing: $HOOK (non-stashing pre-commit hook)"
  missing=1
else
  mkdir -p "$COMMON_DIR/hooks"
  if [ -e "$HOOK" ] || [ -L "$HOOK" ]; then
    backup="$HOOK.bak.$(date +%Y%m%d%H%M%S)"
    mv "$HOOK" "$backup"
    echo "kept old hook: $backup"
  fi
  hook_body >"$HOOK"
  chmod +x "$HOOK"
  echo "installed: $HOOK"
fi

if ! command -v flock >/dev/null 2>&1; then
  echo "warning: flock not found; commits will fail until it is installed (macOS: brew install flock)" >&2
  missing=1
fi

if [ "$CHECK" = 1 ]; then
  [ "$missing" = 0 ] && echo "ok: $(cd "$REPO" && pwd -P) is set up as a shared checkout"
  exit "$missing"
fi

# Global settings can reintroduce silent stashing in other repos; point them out.
if [ "$(git config --global --get rebase.autoStash || true)" = "true" ]; then
  echo "note: global rebase.autoStash=true still applies to other repos (overridden here)"
fi
if [ "$HOOKS_PATH_SET" = 1 ]; then
  echo "incomplete: config set, but the pre-commit hook was not installed (core.hooksPath)" >&2
  exit 1
fi
echo "done. Claude Code guard: add scripts/claude-code-hooks/shared-checkout-git-guard.py"
echo "as a PreToolUse Bash hook in ~/.claude/settings.json (see its docstring)."
exit 0
