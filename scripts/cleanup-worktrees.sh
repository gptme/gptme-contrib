#!/usr/bin/env bash
# Cleanup stale worktrees in /tmp/worktrees/ that correspond to merged/closed PRs.
#
# Usage:
#   ./scripts/cleanup-worktrees.sh           # Dry run (show what would be deleted)
#   ./scripts/cleanup-worktrees.sh --delete  # Actually delete stale worktrees
#
# Checks each worktree's branch against GitHub PRs to determine if the
# associated PR has been merged or closed. Only deletes worktrees where
# the PR is definitively merged/closed and
# `git status --porcelain --untracked-files=normal` is empty.
# --untracked-files=normal overrides status.showUntrackedFiles=no, which
# otherwise hides untracked files. Ignored files (e.g. `.env`) are not
# checked. Uncommitted or untracked files, a status that cannot be read,
# and (for standalone clones) linked worktrees, stashes, or commits on any local branch or tag that
# are reachable from neither the PR head (`headRefOid`) nor a remote-tracking
# ref, are kept.
#
# Environment variables:
#   WORKTREE_DIR    Directory containing worktrees (default: /tmp/worktrees)
#   GH_USERNAME     GitHub username for cross-fork PR lookup
#                   (default: auto-detected via `gh api user`)
#   UPSTREAM_ORGS   Comma-separated list of upstream orgs to check for fork PRs
#                   (default: gptme,ActivityWatch)

set -euo pipefail

WORKTREE_DIR="${WORKTREE_DIR:-/tmp/worktrees}"
DRY_RUN=true

if [[ "${1:-}" == "--delete" ]]; then
    DRY_RUN=false
fi

if [[ ! -d "$WORKTREE_DIR" ]]; then
    echo "No worktree directory found at $WORKTREE_DIR"
    exit 0
fi

# Auto-detect GitHub username for fork PR lookup
GH_USERNAME="${GH_USERNAME:-$(gh api user --jq '.login' 2>/dev/null || echo "")}"

# Print the worktrees linked to the clone in $1 that are still in use: those
# whose directory exists, and locked ones, whose directory may only be away for
# now (`git worktree lock` is for removable drives and network mounts).
linked_worktrees() {
    local list line path="" count=0
    list=$(git -C "$1" worktree list --porcelain 2>/dev/null) || return 1
    while IFS= read -r line; do
        case "$line" in
            "worktree "*)
                path="${line#worktree }"
                count=$((count + 1))
                # The first entry is the clone itself.
                if [[ $count -eq 1 ]]; then path=""; fi
                if [[ -n "$path" && -d "$path" ]]; then echo "$path"; path=""; fi
                ;;
            locked | "locked "*)
                if [[ -n "$path" ]]; then echo "$path"; fi
                ;;
        esac
    done <<< "$list"
}

SAFE_TO_DELETE=()
KEEP=()
UNKNOWN=()

for dir in "$WORKTREE_DIR"/*/; do
    [[ -d "$dir" ]] || continue
    name=$(basename "$dir")

    # Skip non-git directories
    if ! git -C "$dir" rev-parse --git-dir &>/dev/null; then
        UNKNOWN+=("$name (not a git repo)")
        continue
    fi

    branch=$(git -C "$dir" branch --show-current 2>/dev/null || echo "")
    remote=$(git -C "$dir" remote get-url origin 2>/dev/null || echo "")

    if [[ -z "$branch" || -z "$remote" ]]; then
        UNKNOWN+=("$name (no branch or remote)")
        continue
    fi

    # Extract owner/repo from remote URL
    repo=""
    if [[ "$remote" =~ github\.com[:/]([^/]+/[^/.]+) ]]; then
        repo="${BASH_REMATCH[1]}"
        repo="${repo%.git}"
    fi

    if [[ -z "$repo" ]]; then
        UNKNOWN+=("$name (can't parse repo from $remote)")
        continue
    fi

    # Check for PR with this branch — try the repo first, then upstream if it's a fork
    pr_info=$(gh pr list --repo "$repo" --state all --head "$branch" \
        --json number,state,headRefOid \
        --jq 'if length > 0 then .[0] | "\(.number) \(.state) \(.headRefOid // "")" else "" end' 2>/dev/null || echo "")

    # If no PR found and username is known, check upstream org repos with cross-fork syntax
    # UPSTREAM_ORGS: comma-separated list of orgs to check (default: gptme,ActivityWatch)
    if [[ -z "$pr_info" && -n "$GH_USERNAME" && "$repo" == "$GH_USERNAME"/* ]]; then
        upstream_name="${repo#"$GH_USERNAME"/}"
        IFS=',' read -ra upstream_orgs <<< "${UPSTREAM_ORGS:-gptme,ActivityWatch}"
        for org in "${upstream_orgs[@]}"; do
            pr_info=$(gh pr list --repo "$org/$upstream_name" --state all \
                --head "$GH_USERNAME:$branch" \
                --json number,state,headRefOid \
                --jq 'if length > 0 then .[0] | "\(.number) \(.state) \(.headRefOid // "")" else "" end' 2>/dev/null || echo "")
            [[ -n "$pr_info" ]] && repo="$org/$upstream_name" && break
        done
    fi

    if [[ -z "$pr_info" ]]; then
        UNKNOWN+=("$name (branch=$branch, repo=$repo, no PR found)")
        continue
    fi

    pr_number=$(echo "$pr_info" | awk '{print $1}')
    pr_state=$(echo "$pr_info" | awk '{print $2}')
    pr_head_oid=$(echo "$pr_info" | awk '{print $3}')

    # Handle null/empty results from jq on empty arrays
    if [[ "$pr_number" == "null" || -z "$pr_state" || "$pr_state" == "null" ]]; then
        UNKNOWN+=("$name (branch=$branch, repo=$repo, no matching PR)")
        continue
    fi

    dir_size=$(du -sh "$dir" 2>/dev/null | awk '{print $1}')

    if [[ "$pr_state" == "MERGED" || "$pr_state" == "CLOSED" ]]; then
        # Those files live only in this directory. worktree remove --force
        # and the rm -rf fallback below both destroy them.
        if ! dirty=$(git -C "$dir" status --porcelain --untracked-files=normal 2>/dev/null); then
            KEEP+=("$name")
            echo "  KEEP:   $name (PR #$pr_number $pr_state, cannot read status)"
        elif [[ -n "$dirty" ]]; then
            KEEP+=("$name")
            echo "  KEEP:   $name (PR #$pr_number $pr_state, uncommitted changes)"
        elif [[ -d "$dir/.git" ]]; then
            # Standalone clone: rm -rf destroys its entire object store, so
            # also keep if there are stashes, or commits on any branch or tag
            # that neither the PR head nor a remote has.
            # Worktrees linked to this clone keep their history in its .git and
            # stop working without it.
            if ! linked=$(linked_worktrees "$dir"); then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, cannot list linked worktrees)"
            elif [[ -n "$linked" ]]; then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, used by worktree(s): ${linked//$'\n'/, })"
            elif ! stashes=$(git -C "$dir" stash list 2>/dev/null); then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, cannot read stashes)"
            elif [[ -n "$stashes" ]]; then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, stashed changes)"
            elif [[ ! "$pr_head_oid" =~ ^[0-9a-f]{40}$ ]]; then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, missing or invalid PR headRefOid)"
            elif ! unpushed=$(git -C "$dir" rev-list --count --branches --tags \
                --not "$pr_head_oid" --remotes 2>/dev/null); then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, cannot verify local commits)"
            elif [[ "$unpushed" != "0" ]]; then
                KEEP+=("$name")
                echo "  KEEP:   $name (PR #$pr_number $pr_state, $unpushed unpushed commit(s))"
            else
                SAFE_TO_DELETE+=("$name")
                echo "✓ DELETE: $name (PR #$pr_number $pr_state, $dir_size)"
            fi
        else
            SAFE_TO_DELETE+=("$name")
            echo "✓ DELETE: $name (PR #$pr_number $pr_state, $dir_size)"
        fi
    else
        KEEP+=("$name")
        echo "  KEEP:   $name (PR #$pr_number $pr_state)"
    fi
done

echo ""
echo "=== Summary ==="
echo "Safe to delete: ${#SAFE_TO_DELETE[@]}"
echo "Keep: ${#KEEP[@]}"
echo "Unknown: ${#UNKNOWN[@]}"

if [[ ${#UNKNOWN[@]} -gt 0 ]]; then
    echo ""
    echo "Unknown worktrees (review manually):"
    for item in "${UNKNOWN[@]}"; do
        echo "  ? $item"
    done
fi

if [[ ${#SAFE_TO_DELETE[@]} -eq 0 ]]; then
    echo ""
    echo "Nothing to clean up."
    exit 0
fi

if $DRY_RUN; then
    echo ""
    echo "Dry run — pass --delete to actually remove stale worktrees."
else
    echo ""
    echo "Deleting ${#SAFE_TO_DELETE[@]} stale worktrees..."
    for name in "${SAFE_TO_DELETE[@]}"; do
        target="${WORKTREE_DIR:?}/$name"
        if [[ -f "$target/.git" ]]; then
            # Linked worktree: use git worktree remove to clean up .git/worktrees/ metadata
            gitdir=$(sed 's/^gitdir: //' "$target/.git")
            # Navigate: .git/worktrees/<name> -> .git/ -> repo root
            main_git_dir=$(dirname "$(dirname "$gitdir")")
            main_repo=$(git --git-dir="$main_git_dir" rev-parse --show-toplevel 2>/dev/null || echo "")
            if [[ -n "$main_repo" ]]; then
                git -C "$main_repo" worktree remove --force "$target" 2>/dev/null \
                    || rm -rf "$target"
            else
                rm -rf "$target"
            fi
        else
            rm -rf "$target"
        fi
        echo "  Deleted: $name"
    done

    after_size=$(du -sh "$WORKTREE_DIR" 2>/dev/null | awk '{print $1}')
    echo ""
    echo "Done. Remaining worktree dir size: $after_size"
fi
