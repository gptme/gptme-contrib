"""Git operations with retry logic (shared-worktree-safe)."""

import logging
import subprocess
import time
from pathlib import Path

from gptme_runloops.utils.execution import _kill_process_group

# Callers hold the run lock, so a git call that never returns would block every
# later run of that type.
FETCH_TIMEOUT_S = 120.0
# Local work, and stopping it mid-checkout leaves a half-updated tree: only a
# real hang (a stuck hook or filter) should ever reach this.
MERGE_TIMEOUT_S = 300.0


def _run_git(
    cmd: list[str], cwd: Path, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run git with a deadline; raise ``TimeoutExpired`` once it is stopped.

    Not ``subprocess.run(timeout=...)``: that SIGKILLs git alone, which leaves
    transport children (ssh) running and ``index.lock`` behind. SIGTERM lets git
    remove its lock files.
    """
    with subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            _kill_process_group(proc)
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


# Why fast-forward only, never a plain ``git pull``:
# ``git_pull_with_retry`` runs on the shared brain workspace (/home/bob/bob),
# which is written concurrently by ~20 sessions. A plain ``git pull`` in a
# dirty tree is a tree-wide operation: with the merge default (pull.rebase
# unset/false) it can overwrite or orphan other sessions' uncommitted edits,
# and any autostash variant snapshots the WHOLE tree and drops the pop on a
# raced rebase. The brain repo already hardened its own pull path to
# ``git-safe-pull`` (fast-forward only, takes the commit flock, never stashes)
# — see scripts/git/git-safe-pull and scripts/util/git-pull.sh. This package
# default replicates the same guarantee for runloops run-item sessions, which
# call this hook on the shared tree during pre_run.
#
# ``fetch`` + ``merge --ff-only`` never creates a merge commit, never stashes,
# and refuses (rather than overwriting) when local changes overlap the incoming
# diff. A sibling's dirty file is left untouched; the pull simply doesn't land
# this cycle, and the retry loop still gives transient failures a few chances.
def git_pull_with_retry(
    workspace: Path,
    max_retries: int = 3,
    retry_delay: int = 5,
    logger: logging.Logger | None = None,
) -> bool:
    """Pull latest changes from git with retry logic.

    Fast-forward only: never stashes, never rebases, never merges. If the
    local tree is dirty in a way that blocks a clean fast-forward, the pull is
    skipped rather than clobbering other sessions' uncommitted work.

    Args:
        workspace: Git repository path
        max_retries: Maximum number of retry attempts
        retry_delay: Seconds to wait between retries
        logger: Optional logger for messages

    Returns:
        True if the fast-forward succeeded, there was nothing to pull,
        or the fast-forward was refused because of local uncommitted changes
        (safe skip — nothing was clobbered).
        False if the fetch failed or timed out on every attempt,
        if the merge timed out,
        or if the merge failed for a structural reason (diverged branch,
        no upstream configured, lock-file race exhausting all retries).
    """

    def log(msg: str) -> None:
        if logger:
            logger.info(msg)
        else:
            print(msg)

    for attempt in range(1, max_retries + 1):
        try:
            # Fetch first; a failed fetch (network) should retry.
            fetch = _run_git(["git", "fetch", "--quiet"], workspace, FETCH_TIMEOUT_S)
            if fetch.returncode != 0:
                raise subprocess.CalledProcessError(
                    fetch.returncode, ["git", "fetch"], stderr=fetch.stderr
                )
            # Fast-forward the current branch onto its upstream, refusing to
            # clobber local uncommitted changes or create a merge commit.
            try:
                merge = _run_git(
                    ["git", "merge", "--ff-only"], workspace, MERGE_TIMEOUT_S
                )
            except subprocess.TimeoutExpired:
                # No retry: a half-updated tree makes the next attempt look like
                # the safe dirty-tree skip below and report success.
                log(
                    f"ERROR: Git fast-forward timed out after {MERGE_TIMEOUT_S:.0f}s; "
                    f"check {workspace} for a partly updated working tree"
                )
                return False
            if merge.returncode != 0:
                stderr = merge.stderr.strip()
                # Dirty-tree refusal: local uncommitted changes block the
                # fast-forward. On the shared worktree this is the SAFE
                # outcome — nothing was clobbered. Return True so pre_run
                # continues with the current local state.
                if (
                    "overwritten by merge" in stderr
                    or "Please commit your changes" in stderr
                ):
                    log(
                        f"Git fast-forward skipped (dirty tree, "
                        f"attempt {attempt}/{max_retries}): {stderr}"
                    )
                    return True
                # Transient lock-file race (common in a 20-session shared
                # worktree): retry rather than declaring failure.
                if "index.lock" in stderr or "Unable to create" in stderr:
                    log(
                        f"WARNING: Git merge lock race (attempt "
                        f"{attempt}/{max_retries}), retrying in {retry_delay}s..."
                    )
                    if attempt < max_retries:
                        time.sleep(retry_delay)
                        continue
                # Structural failure (diverged branch, no upstream, etc.):
                # the local branch was NOT updated — surface as False so
                # callers know the workspace may be stale.
                log(
                    f"Git fast-forward failed (attempt {attempt}/{max_retries}): "
                    f"{stderr or 'not a clean fast-forward'}"
                )
                return False
            log(f"Git pull successful (attempt {attempt}/{max_retries})")
            return True

        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            reason = (
                f"timed out after {FETCH_TIMEOUT_S:.0f}s"
                if isinstance(e, subprocess.TimeoutExpired)
                else "failed"
            )
            if attempt < max_retries:
                log(
                    f"WARNING: Git fetch {reason} (attempt {attempt}/{max_retries}), "
                    f"retrying in {retry_delay}s..."
                )
                time.sleep(retry_delay)
            else:
                log(
                    f"ERROR: Git fetch {reason}, giving up after {max_retries} attempts, "
                    "continuing with current state"
                )
                return False

    return False
