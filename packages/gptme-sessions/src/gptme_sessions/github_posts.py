"""Permalinks of GitHub comments/reviews a session posted (``github_post``)."""

from __future__ import annotations

import json
import os.path
import re

from .shell_parse import (
    _command_words,
    _gh_api_args,
    _gh_api_endpoint,
    _gh_api_parse,
    _gh_api_writes,
    _split_shell_segments,
    _strip_heredoc_bodies,
)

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
    if len(urls) > 1:
        # A creating post prints exactly one permalink; several means the
        # output also carries someone else's (a file, a listing), so none is
        # attributable.
        return []
    if not urls:
        try:
            body = json.loads(output)
        except ValueError:
            body = None
        html_url = body.get("html_url") if isinstance(body, dict) else None
        if isinstance(html_url, str) and GITHUB_POST_URL_RE.fullmatch(html_url):
            urls.append(html_url)
    return list(dict.fromkeys(urls))


# Endpoints that create a comment or review-thread reply, publish a review
# (POST .../reviews/N/events), or create a review (POST .../reviews).
_POST_ENDPOINT_RE = re.compile(
    r"repos/[^/\s]+/[^/\s]+/(?:pulls|issues)/\d+/"
    r"(?:comments(?:/\d+/replies)?|reviews(?:/\d+/events)?)$"
)
_REVIEW_CREATE_RE = re.compile(r"/pulls/\d+/reviews$")
_REVIEW_EVENTS = frozenset({"APPROVE", "COMMENT", "REQUEST_CHANGES"})


def _publishes_review(api_args: list[str]) -> bool:
    """Whether a POST to ``pulls/N/reviews`` carries an ``event`` field.

    Without ``event`` GitHub creates a PENDING review that only its author
    sees; it is published by a later POST to ``reviews/N/events``. ``--input``
    bodies are not inspected, so they are not credited.
    """
    for name, value in _gh_api_parse(api_args).options:
        if name in ("--raw-field", "--field") and value:
            key, _, val = value.partition("=")
            if key == "event" and val.upper() in _REVIEW_EVENTS:
                return True
    return False


_SETUP_PROGRAMS = frozenset({"cd", "export", "set", "true", ":", "sleep"})
# Filters read stdin only while they have no file operand (``tail -3``, not
# ``tail notes.md``).
_FILTER_PROGRAMS = frozenset({"tail", "head", "wc"})


def _gh_verb(words: list[str]) -> list[str]:
    """First two non-flag words after ``gh``, skipping ``-R/--repo`` and its value.

    ``-R/--repo`` is a persistent flag on the ``pr`` and ``issue`` groups, so
    ``gh pr -R o/r view 7`` is a valid reader and must not hide behind the flag.
    """
    out: list[str] = []
    skip = False
    for w in words[1:]:
        if skip:
            skip = False
        elif w in ("-R", "--repo"):
            skip = True
        elif not w.startswith("-"):
            out.append(w)
            if len(out) == 2:
                break
    return out


def is_single_creating_post(cmd: str) -> bool:
    """Whether ``cmd`` creates exactly one comment/review and reads nothing else.

    The output's permalinks are only attributable to the session when the
    command cannot have printed anyone else's: one creating segment
    (``gh pr|issue comment``, or a ``gh api`` POST to a comment/review
    endpoint) and no other ``gh api`` call or ``gh ... view``/``list`` that
    could list existing comments. Edits (``--edit-last``, PATCH/PUT) print an
    old comment's permalink, and a GET carrying ``-f`` lists them, so only an
    explicit or default POST counts. Ambiguous compounds record
    nothing: under-crediting is the safe error.
    """
    if "gh" not in cmd:
        return False
    posts = 0
    for segment in _split_shell_segments(_strip_heredoc_bodies(cmd)):
        api_args = _gh_api_args(segment)
        if api_args is not None:
            methods = [v for n, v in _gh_api_parse(api_args).options if n == "--method" and v]
            method = (methods[-1] if methods else "POST").upper()
            endpoint = _gh_api_endpoint(api_args) or ""
            # Only POST creates; GET with -f is a query (listing), PATCH/PUT edit.
            if (
                not _gh_api_writes(api_args)
                or method != "POST"
                or not _POST_ENDPOINT_RE.search(endpoint)
            ):
                return False
            if _REVIEW_CREATE_RE.search(endpoint) and not _publishes_review(api_args):
                return False
            posts += 1
            continue
        words = _command_words(segment)
        if not words:
            continue
        if os.path.basename(words[0]) != "gh":
            # Anything that could print a permalink of its own (cat, grep, curl,
            # bash -c ...) makes the output unattributable; only setup and
            # stdin-only output trimming are allowed beside the post.
            program = os.path.basename(words[0])
            if program in _FILTER_PROGRAMS and all(
                w.startswith("-") or w.isdigit() for w in words[1:]
            ):
                continue
            if program not in _SETUP_PROGRAMS:
                return False
            continue
        verb = _gh_verb(words)
        if verb in (["pr", "comment"], ["issue", "comment"]):
            if "--edit-last" in words:
                return False
            posts += 1
        elif verb[1:] in (["view"], ["list"]):
            return False
    return posts == 1
