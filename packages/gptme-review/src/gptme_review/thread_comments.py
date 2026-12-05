"""Complete paginated GitHub review-thread comment connections."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any


def fetch_remaining_thread_comments(
    thread: dict[str, Any], run_gh: Callable[..., str | None]
) -> bool:
    """Complete a thread's comments so later replies cannot hide dispositions."""
    comments = thread.get("comments") or {}
    page = comments.get("pageInfo") or {}
    seen: set[str] = set()
    while page.get("hasNextPage") is True:
        cursor = page.get("endCursor")
        if not cursor or cursor in seen or not thread.get("id"):
            return False
        seen.add(cursor)
        query = """
        query($id: ID!, $after: String!) {
          node(id: $id) {
            ... on PullRequestReviewThread {
              comments(first:100, after:$after) {
                pageInfo { hasNextPage endCursor }
                nodes { author { login } createdAt body }
              }
            }
          }
        }
        """
        raw = run_gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"id={thread['id']}",
                "-f",
                f"after={cursor}",
            ],
            timeout=15,
        )
        try:
            connection = json.loads(raw or "{}")["data"]["node"]["comments"]
            next_nodes = connection["nodes"]
            page = connection["pageInfo"]
            if (
                not isinstance(next_nodes, list)
                or type(page["hasNextPage"]) is not bool
            ):
                return False
        except (json.JSONDecodeError, KeyError, TypeError):
            return False
        comments.setdefault("nodes", []).extend(next_nodes)
    return True
