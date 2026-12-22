"""Permalinks of GitHub comments/reviews a session posted (``github_post``)."""

from __future__ import annotations

import json
import re

# A posted comment or review has a permalink with a fragment that only the post
# itself carries; a plain PR/issue URL (create, view) never has one.
GITHUB_POST_URL_RE = re.compile(
    r"https://github\.com/[^/\s]+/[^/\s]+/(?:pull|issues)/\d+"
    r"#(?:issuecomment-|pullrequestreview-|discussion_r)\d+"
)


def github_post_urls(output: str) -> list[str]:
    """Permalinks of comments/reviews a successful post command printed.

    ``gh pr|issue comment`` prints the comment URL on its own line; ``gh api``
    prints the created object as JSON with an ``html_url``. Anything else in
    the output (a quoted URL, a listing of other people's comments) is not
    evidence this session posted it.
    """
    urls = [
        line.strip() for line in output.splitlines() if GITHUB_POST_URL_RE.fullmatch(line.strip())
    ]
    if not urls:
        try:
            body = json.loads(output)
        except ValueError:
            body = None
        html_url = body.get("html_url") if isinstance(body, dict) else None
        if isinstance(html_url, str) and GITHUB_POST_URL_RE.fullmatch(html_url):
            urls.append(html_url)
    return list(dict.fromkeys(urls))
