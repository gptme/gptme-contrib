#!/usr/bin/env python3
"""Pre-push: guard the open PR of a pushed gptme/gptme branch.

A PR in the merge queue takes no pushes: the queue entry stays on the head it
was added at, so the push could land a stale or unreviewed head
(gptme/gptme#5528). Disabling auto-merge does not dequeue.

A PR whose auto-merge another account armed takes no pushes either: they armed
the commit they reviewed, and a push would drop or outrun that request
(gptme/gptme#5533).

The pusher's own request is disabled. GitHub keeps auto-merge armed across a
push by someone with write access, so the new head could merge through the merge
queue unreviewed. The global ``pre-push`` hook passes its arguments and ref
lines here, so a plain ``git push`` is covered too.

With ``git config --global pre-push.redraftOwnPr true`` the pusher's own ready PR
also goes back to draft. The test suite skips drafts, and a push to a ready PR
cancels the run before it, so review fixes no longer cost one suite each. Mark
the PR ready again once its review is clean. ``pre-push.redraftRepo OWNER/NAME``
(repeatable) adds repos without a merge queue whose long suite skips drafts: they
get only this part, and it never refuses their pushes.

Exit codes:
  0  not a repo that gets armed, no open PR for the branch, unarmed, or disarmed
  1  refuse the push: the PR is queued or armed by someone else, or could not be
     looked up or disarmed
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator

# Repos whose PRs get auto-merge armed. Pushes to their forks are checked too.
_QUEUE_ARM_REPOS = ("gptme/gptme",)
_PROTECTED = {"master", "main"}

_QUEUE_ENTRY_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "repository(owner:$owner,name:$name){pullRequest(number:$number){"
    "mergeQueueEntry{id}}}}"
)

_OWN_READY_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "repository(owner:$owner,name:$name){pullRequest(number:$number){"
    "isDraft viewerDidAuthor}}}"
)

_GITHUB_REMOTE = re.compile(
    r"(?:https://(?:[^/@]+@)?github\.com/|(?:ssh://)?git@github\.com[:/])"
    r"(?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?",
    re.IGNORECASE,
)


def pushed_branches(ref_lines: Iterable[str]) -> Iterator[str]:
    """Branches receiving commits: no deletions, tags or default branches."""
    for line in ref_lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        _, local_sha, remote_ref, _ = parts
        if set(local_sha) == {"0"} or not remote_ref.startswith("refs/heads/"):
            continue
        branch = remote_ref[len("refs/heads/") :]
        if branch not in _PROTECTED:
            yield branch


def _gh(*args: str) -> tuple[bool, str]:
    # A cached "no open PR" answer would let an armed PR's push through.
    env = {**os.environ, "GH_API_CACHE_TTL": "0"}
    try:
        proc = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=30, env=env
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip()[:300]
    return True, proc.stdout


def _graphql_pr(base: str, number: str, query: str, jq: str) -> tuple[bool, str]:
    owner, name = base.split("/")
    return _gh(
        "api",
        "graphql",
        "-f",
        f"query={query}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"number={number}",
        "--jq",
        f".data.repository.pullRequest | {jq}",
    )


def _open_prs(base: str, owner: str, branch: str) -> tuple[bool, str]:
    return _gh(
        "api",
        "-X",
        "GET",
        f"repos/{base}/pulls",
        "-f",
        f"head={owner}:{branch}",
        "-f",
        "state=open",
        "--jq",
        ".[].number",
    )


def _machine_setting(*args: str) -> str:
    """The machine's own setting; never read from the pushed repository."""
    proc = subprocess.run(
        ["git", "config", "--global", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip()


def _redraft_wanted() -> bool:
    return _machine_setting("--type=bool", "pre-push.redraftOwnPr") == "true"


def _redraft_only_repos() -> list[str]:
    repos = _machine_setting("--get-all", "pre-push.redraftRepo").split()
    return [r for r in repos if r.count("/") == 1 and r not in _QUEUE_ARM_REPOS]


def _redraft(base: str, number: str) -> None:
    """Put the pusher's own ready PR back in draft. Only CI minutes are at
    stake, so a failure is reported and the push goes on."""
    ok, own_ready = _graphql_pr(
        base, number, _OWN_READY_QUERY, ".viewerDidAuthor and (.isDraft | not)"
    )
    if ok and own_ready.strip() != "true":
        return
    detail = own_ready
    if ok:
        ok, detail = _gh("pr", "ready", number, "--undo", "--repo", base)
    if ok:
        print(
            f"{base}#{number} is a draft again, so this push starts no test suite. "
            "Once its review is clean and the affected tests pass here, use the "
            "workspace's draft-readiness runner (e.g. scripts/github/ready-own-drafts.py). "
            "On machines without a draft-readiness runner: "
            f"gh pr ready {number} --repo {base}",
            file=sys.stderr,
        )
    else:
        print(
            f"WARNING: could not put {base}#{number} back in draft: {detail}",
            file=sys.stderr,
        )


def _refuse(what: str, detail: str) -> int:
    print(f"ERROR: push refused, could not {what}: {detail}", file=sys.stderr)
    print(
        "A queued or auto-merge-armed PR could merge an unreviewed head. "
        "Retry once gh works.",
        file=sys.stderr,
    )
    return 1


def _disarm(base: str, number: str) -> int:
    """Refuse a queued PR or one armed by someone else; disarm our own."""
    ok, entry = _graphql_pr(base, number, _QUEUE_ENTRY_QUERY, ".mergeQueueEntry")
    if not ok:
        return _refuse(f"read merge-queue state of {base}#{number}", entry)
    if entry.strip() not in ("", "null"):
        print(
            f"ERROR: push refused, {base}#{number} is in the merge queue. "
            "Put the fix in a follow-up PR, or have it dequeued first.",
            file=sys.stderr,
        )
        return 1
    # Read the armed state first: `gh pr merge --disable-auto` fails on a PR
    # that is not armed (notably a draft), which must not refuse a legitimate
    # push.
    ok, armed = _gh(
        "pr",
        "view",
        number,
        "--repo",
        base,
        "--json",
        "autoMergeRequest",
        "--jq",
        # Empty when unarmed; "?" when armed with no readable actor.
        'if .autoMergeRequest == null then "" '
        'else .autoMergeRequest.enabledBy.login // "?" end',
    )
    if not ok:
        return _refuse(f"read auto-merge state of {base}#{number}", armed)
    armed_by = armed.strip()
    if not armed_by:
        return 0
    ok, me = _gh("api", "user", "--jq", ".login")
    if not ok:
        return _refuse("read the pushing account's login", me)
    if armed_by != me.strip():
        print(
            f"ERROR: push refused, {base}#{number} has auto-merge armed "
            f"by {armed_by}. Do not disable it yourself: put the fix in "
            "a follow-up PR, or ask them first.",
            file=sys.stderr,
        )
        return 1
    disable = ("pr", "merge", number, "--repo", base, "--disable-auto")
    ok, detail = _gh(*disable)
    if not ok:
        ok, detail = _gh(*disable)
    if not ok:
        return _refuse(f"disable auto-merge on {base}#{number}", detail)
    return 0


def main(remote_url: str, ref_lines: Iterable[str]) -> int:
    match = _GITHUB_REMOTE.fullmatch(remote_url)
    if not match:
        return 0
    owner, name = match["owner"], match["name"].lower()
    branches = list(pushed_branches(ref_lines))
    redraft = _redraft_wanted()
    allowed: list[tuple[str, str]] = []
    for base in _QUEUE_ARM_REPOS:
        if name != base.split("/")[1]:
            continue
        for branch in branches:
            ok, out = _open_prs(base, owner, branch)
            if not ok:
                return _refuse(f"look up the {base} PR for {branch}", out)
            for number in out.split():
                if _disarm(base, number):
                    return 1
                allowed.append((base, number))
    if not redraft:
        return 0
    for base in _redraft_only_repos():
        if name != base.split("/")[1].lower():
            continue
        for branch in branches:
            ok, out = _open_prs(base, owner, branch)
            if ok:
                allowed += [(base, number) for number in out.split()]
            else:
                print(
                    f"WARNING: could not look up the {base} PR for {branch}: {out}",
                    file=sys.stderr,
                )
    for base, number in allowed:
        _redraft(base, number)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[2] if len(sys.argv) > 2 else "", sys.stdin))
