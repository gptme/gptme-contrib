"""May the first PR in a repo without any CI merge? Used by self-merge-check.py."""

from __future__ import annotations

import json
from collections.abc import Callable

_FIRST_MERGE_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED) { totalCount }
    defaultBranchRef {
      name
      target { ... on Commit { statusCheckRollup { state } } }
    }
    workflows: object(expression: "HEAD:.github/workflows") { __typename }
  }
}
"""


def first_merge_without_ci(
    repo: str,
    base_branch: str,
    files: list[str],
    run_gh: Callable[..., str],
    has_pull_request_runs: Callable[[str], bool | None],
) -> bool:
    """Whether this would be the first merge in a repo that has no CI at all.

    Such a repo has no history for ``repo_gates_prs_with_checks`` in
    ``self-merge-check.py``, so its ``None`` lasts until somebody merges by
    hand. Where only the account running this gate can merge, nobody can.

    ``True`` needs every signal to be read and to say "no CI": no merged PR, no
    workflow on the default branch or in this PR, no check or commit status of
    any provider on the default branch, and no ``pull_request`` run ever. Any
    failed or unexpected answer is ``False``, so an outage still fails closed.
    """
    owner, _, name = repo.partition("/")
    if any(path.startswith(".github/workflows/") for path in files):
        return False
    raw = run_gh(
        ["api", "graphql", "-f", f"query={_FIRST_MERGE_QUERY}"]
        + ["-f", f"owner={owner}", "-f", f"name={name}"],
        timeout=10,
    )
    try:
        found = json.loads(raw)["data"]["repository"]
        branch = found["defaultBranchRef"]
        no_ci_seen = (
            found["pullRequests"]["totalCount"] == 0
            and found["workflows"] is None
            and branch["name"] == base_branch
            and branch["target"]["statusCheckRollup"] is None
        )
    except (json.JSONDecodeError, KeyError, TypeError):
        return False
    return no_ci_seen and has_pull_request_runs(repo) is False
