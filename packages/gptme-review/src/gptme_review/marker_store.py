"""Where the reviewer's marker comment lives on GitHub.

Normally that is a PR conversation comment (``issues/{n}/comments``). A GHSA
temporary private fork is created with issues disabled, and there GitHub answers
404 to that endpoint for reads and writes and refuses GraphQL ``addComment``.
Pull request reviews still work, so on such a repository the marker is the body
of a ``COMMENT`` review instead: created with ``POST pulls/{n}/reviews`` and
edited in place with ``PUT pulls/{n}/reviews/{id}``.

A marker dict read from a review carries ``STORE_KEY: REVIEW_STORE`` so a later
write goes back to where it was read. Every other marker is a comment.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping

STORE_KEY = "marker_store"
REVIEW_STORE = "review"

#: A submitted review cannot be deleted, only edited, and its body cannot be
#: emptied. This text carries no marker, so the reader no longer sees it.
RETIRED_REVIEW_BODY = "_Superseded duplicate of the AI review summary._"

Run = Callable[..., subprocess.CompletedProcess]
GhJson = Callable[[list[str]], object]


# PR comments are missing, rather than unreadable right now, only when issues are
# disabled AND the comment endpoint answers 404. A 404 alone can be a wrong PR
# number or a lost permission; ``has_issues`` alone does not explain a timeout or
# a 403. Anything short of both stays an error.
def _issues_disabled(gh_json: GhJson, repo: str) -> bool:
    info = gh_json(["api", f"repos/{repo}"])
    return isinstance(info, dict) and info.get("has_issues") is False


def _is_404(proc: subprocess.CompletedProcess) -> bool:
    return proc.returncode != 0 and "HTTP 404" in (proc.stderr or "")


def _flatten(parsed: list) -> list[object]:
    """Items of a ``--slurp`` response, which is a list of pages."""
    if all(isinstance(page, list) for page in parsed):
        return [item for page in parsed for item in page]
    return list(parsed)


_REVIEW_TIMES_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$endCursor:String){"
    "repository(owner:$owner,name:$name){pullRequest(number:$number){"
    "reviews(first:100,after:$endCursor){pageInfo{hasNextPage endCursor} "
    "nodes{databaseId updatedAt}}}}}"
)


def _review_update_times(
    gh_json: GhJson, repo: str, number: int
) -> dict[object, object] | None:
    """Review id to last edit time, which only GraphQL reports.

    REST gives ``submitted_at``, which an edit does not move. Ordering duplicates
    by it would retire a finished verdict in favour of a newer unfinished one.
    """
    owner, _, name = repo.partition("/")
    pages = gh_json(
        ["api", "graphql", "--paginate", "--slurp"]
        + ["-f", f"query={_REVIEW_TIMES_QUERY}", "-f", f"owner={owner}"]
        + ["-f", f"name={name}", "-F", f"number={number}"]
    )
    try:
        return {
            node["databaseId"]: node["updatedAt"]
            for page in pages  # type: ignore[attr-defined]
            for node in page["data"]["repository"]["pullRequest"]["reviews"]["nodes"]
        }
    except (KeyError, TypeError):
        return None


def read_candidates(
    gh_json: GhJson, run: Run, repo: str, number: int
) -> list[object] | None:
    """Everything that could hold a marker, or ``None`` when it cannot be read.

    Review-stored candidates carry ``updated_at`` when GraphQL reports it.
    """
    comments = f"repos/{repo}/issues/{number}/comments"
    parsed = gh_json(["api", comments, "--paginate", "--slurp"])
    if isinstance(parsed, list):
        return _flatten(parsed)
    # ``gh_json`` drops the error text, so ask again to learn why it failed.
    if not _issues_disabled(gh_json, repo) or not _is_404(
        run(["gh", "api", f"{comments}?per_page=1"])
    ):
        return None
    reviews = gh_json(
        ["api", f"repos/{repo}/pulls/{number}/reviews", "--paginate", "--slurp"]
    )
    if not isinstance(reviews, list):
        return None
    found = [r for r in _flatten(reviews) if isinstance(r, dict)]
    # An edit time is only needed to pick a keeper among duplicate markers, and
    # only the caller knows which reviews are markers. A review GraphQL has not
    # indexed yet (a human's, or one just created) simply carries no
    # ``updated_at``; the caller refuses to choose among duplicates without it.
    updated = (_review_update_times(gh_json, repo, number) if found else {}) or {}
    return [
        {
            **r,
            STORE_KEY: REVIEW_STORE,
            **({"updated_at": updated[r.get("id")]} if r.get("id") in updated else {}),
        }
        for r in found
    ]


def create_marker(
    gh_json: GhJson, run: Run, repo: str, number: int, body: str
) -> tuple[subprocess.CompletedProcess, dict[str, object]]:
    """Post a new marker; the dict says where, for :func:`update_marker`.

    ``id`` is absent from the dict when GitHub returned no usable id.
    """
    tail = ["-f", f"body={body}", "--jq", ".id"]
    marker: dict[str, object] = {}
    proc = run(["gh", "api", f"repos/{repo}/issues/{number}/comments", *tail])
    # A 404 created nothing, so posting elsewhere cannot leave two markers.
    if _is_404(proc) and _issues_disabled(gh_json, repo):
        marker[STORE_KEY] = REVIEW_STORE
        reviews = f"repos/{repo}/pulls/{number}/reviews"
        proc = run(["gh", "api", reviews, "-f", "event=COMMENT", *tail])
    if proc.returncode == 0:
        try:
            marker["id"] = int(proc.stdout.strip())
        except ValueError:
            pass
    return proc, marker


def update_marker(
    run: Run,
    repo: str,
    number: int,
    marker: Mapping[str, object],
    body: str,
    *jq: str,
) -> subprocess.CompletedProcess:
    """Rewrite *marker* in place, wherever it was read from or created."""
    if marker.get(STORE_KEY) == REVIEW_STORE:
        method, path = "PUT", f"pulls/{number}/reviews/{marker['id']}"
    else:
        method, path = "PATCH", f"issues/comments/{marker['id']}"
    return run(
        ["gh", "api", "--method", method, f"repos/{repo}/{path}", "-f", f"body={body}"]
        + list(jq)
    )
