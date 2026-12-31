"""Whether a pull request changed only because a failed session pushed to it."""

import json
import logging
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


def only_own_push(
    repo: str,
    pr_number: int,
    author: str,
    began: float,
    last_seen: str,
    is_ai_reviewer_output: Callable[[str], bool],
) -> bool:
    """Did the try that *began* then push, and nobody else do anything since?

    Such an update must not start the item's retry count again. False if a
    lookup fails. Changes that leave no comment, review or commit (a label, the
    description) aren't looked for: the item keeps its count then, and the next
    try sees them. A commit created in an earlier try and pushed in this one
    starts the count again: commit dates cannot prove when it was pushed.

    *last_seen* is what check_pr_updates stored when it last read the PR: its
    updatedAt, the head last handed out as work and when it was read. The last
    two can be missing.
    """
    attempted = datetime.fromtimestamp(int(began), timezone.utc)
    # Discovery saves updatedAt before begin() runs. Include activity after
    # that observation as well as activity in the attempt's boundary second.
    updated_at, seen_head, read_at = [*last_seen.split("\n"), "", ""][:3]
    try:
        observed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        # GitHub's times are whole seconds. A read close to the observed second
        # may have missed the rest of it; allow for clocks that differ a little.
        if read_at and int(read_at) <= observed.timestamp() + 2:
            observed -= timedelta(seconds=1)
    except ValueError:
        return False
    # REST's since is exclusive, while the attempt boundary is inclusive.
    since = min(attempted, observed) - timedelta(seconds=1)
    pr = f"repos/{repo}/pulls/{pr_number}"

    def lines(*args: str) -> list[dict]:
        """gh's output, one JSON object per line."""
        result = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=30, check=True
        )
        return [json.loads(line) for line in result.stdout.split("\n") if line]

    def is_new(row: dict) -> bool:
        """Did it happen during the last try, or after the observation?"""
        at = datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
        return at >= attempted or at > observed

    try:
        commits = lines(
            "api",
            "--paginate",
            f"{pr}/commits?per_page=100",
            "--jq",
            ".[] | {sha, parents: [.parents[]?.sha], "
            "by: [.author.login, .committer.login], at: .commit.committer.date}",
        )
        # A commit's date says when it was made, not when it was pushed, so
        # what counts is whether the head seen last time contains it. After a
        # rebase that head is gone, and only the dates are left.
        parents = {c["sha"]: c["parents"] for c in commits}
        known: set[str] = set()
        todo = [seen_head]
        while todo:
            sha = todo.pop()
            if sha in parents and sha not in known:
                known.add(sha)
                todo += parents[sha]
        commits = [
            c for c in commits if (c["sha"] not in known if known else is_new(c))
        ]
        if not any(
            datetime.fromisoformat(c["at"].replace("Z", "+00:00")) >= attempted
            for c in commits
        ) or any(c["by"] != [author] * 2 for c in commits):
            return False
        owner, name = repo.split("/", 1)
        said = lines(
            "api",
            "graphql",
            "--paginate",
            # Not -F, which turns a name like 1 or null into another type.
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={pr_number}",
            "-f",
            "query=query($owner: String!, $name: String!, $number: Int!, "
            "$endCursor: String) { repository(owner: $owner, name: $name) { "
            "pullRequest(number: $number) { reviews(first: 100, after: $endCursor) { "
            "nodes { author { login } body submittedAt lastEditedAt } "
            "pageInfo { hasNextPage endCursor } } } } }",
            "--jq",
            ".data.repository.pullRequest.reviews.nodes[] | "
            "select(.submittedAt != null) | "
            "{by: .author.login, body, at: ([.lastEditedAt, .submittedAt] | max)}",
        )
        # gh pr view omits comment edit times. Review summaries are edited
        # in place, so use REST's updated_at for both kinds of comment.
        for endpoint in (
            f"repos/{repo}/issues/{pr_number}/comments",
            f"{pr}/comments",
        ):
            said += lines(
                "api",
                "--paginate",
                f"{endpoint}?per_page=100&since={since:%Y-%m-%dT%H:%M:%SZ}",
                "--jq",
                ".[] | {by: .user.login, body, at: (.updated_at // .created_at)}",
            )
        # The AI reviewer posts under the agent's login, but is inbound work.
        return all(
            row["by"] == author and not is_ai_reviewer_output(row["body"])
            for row in said
            if is_new(row)
        )
    except Exception as e:
        logger.warning(f"Error checking who updated {repo}#{pr_number}: {e}")
        return False
