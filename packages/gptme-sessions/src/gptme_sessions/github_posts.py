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
    _mask_substitutions,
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


# Programs that never print a line that is nothing but a comment permalink.
# ``fi`` and ``}`` only close a block whose commands are checked on their own.
_SILENT_PROGRAMS = frozenset(
    {
        "cd",
        "export",
        "set",
        "true",
        ":",
        "sleep",
        "exit",
        "mkdir",
        "rm",
        "date",
        "test",
        "[",
        "fi",
        "}",
    }
)
# ``coordination work-claim`` and friends print claim keys, never permalinks.
_CLAIM_VERBS = frozenset({"work-claim", "work-complete", "work-abandon"})
# Stdout redirected to a file: ``>f``, ``>>f``, ``1>f``, ``&>f``; not ``2>f`` or ``>&2``.
_STDOUT_REDIRECT_RE = re.compile(r"(?<![\d<>&])(?:1|&)?>{1,2}\|?(?!&)\s*([^\s>|&]+)")
# ``>&2``, ``1>& 2``, ``>&/dev/stdout``: stdout duplicated elsewhere (``2>&1``
# is not this).
_STDOUT_DUP_RE = re.compile(r"(?<![\d<>&])1?>&")
_QUOTED_RE = re.compile(r'''\\.|'[^']*'|"(?:\\.|[^"\\])*"''', re.DOTALL)
# A jq program that ends in one flat object: gh prints it as one JSON line,
# with any multi-line body escaped, so no output line is a bare URL. No braces
# inside, so nothing can follow the object's closing brace.
_JQ_OBJECT_RE = re.compile(r"(?:[^{}|#]*\|)*\s*\{[^{}]*\}\s*")
# Filters read stdin only while they have no file operand (``tail -3``, not
# ``tail notes.md``).
_FILTER_PROGRAMS = frozenset({"tail", "head", "wc"})
# With stdout in a file only stderr reaches the result, and these put no
# permalink there. Scripts, shells, ``jq`` and ``tee`` can write one on purpose.
_QUIET_STDERR_PROGRAMS = (
    _SILENT_PROGRAMS | _FILTER_PROGRAMS | {"cat", "echo", "printf", "grep", "gh"}
)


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


def _stdout_goes_to_file(segment: str) -> bool:
    """Whether the segment's stdout is redirected away from the tool result."""
    # Redirects apply left to right, so ``>f >&2`` ends on stderr; checked on
    # the raw text because ``bash -c 'cat f >&2'`` hides it inside quotes.
    if _STDOUT_DUP_RE.search(segment):
        return False
    # A quoted ``>`` is text (``grep '>' f``), a quoted target still a path.
    bare = _QUOTED_RE.sub(lambda m: m[0].replace(">", "_"), _mask_substitutions(segment))
    targets = [m[1].strip("\"'") for m in _STDOUT_REDIRECT_RE.finditer(bare)]
    # Every target must be a file, since the last one wins. /dev/fd/1,
    # /proc/self/fd/1 and friends lead back to the result, and an unexpanded
    # ``$OUT`` / backtick target may be /dev/stdout.
    return bool(targets) and all(
        t == "/dev/null" or not (t.startswith(("/dev/", "/proc/")) or "$" in t or "`" in t)
        for t in targets
    )


def _stderr_prints_no_permalink(segment: str) -> bool:
    """Whether a segment whose stdout goes to a file is also safe on stderr."""
    if _mask_substitutions(segment) != segment:
        return False  # the inner command's stderr still reaches the result
    words = _command_words(segment, keep_interpreter=True)
    if not words:
        return True
    program = os.path.basename(words[0])
    if program == "coordination":
        return words[1:2] != [] and words[1] in _CLAIM_VERBS
    return program in _QUIET_STDERR_PROGRAMS


def _is_projected_read(api_args: list[str]) -> bool:
    """Whether a ``gh api`` GET prints only objects without URL fields."""
    parsed = _gh_api_parse(api_args)
    if parsed.invalid or _gh_api_writes(api_args):
        return False
    if any(name == "--template" for name, _ in parsed.options):
        return False
    jq = [value for name, value in parsed.options if name == "--jq" and value]
    return bool(jq) and "url" not in jq[-1].lower() and bool(_JQ_OBJECT_RE.fullmatch(jq[-1]))


def _prints_no_permalink(segment: str, words: list[str]) -> bool:
    """Whether a non-``gh`` segment cannot print a bare permalink line."""
    program = os.path.basename(words[0])
    if program in _SILENT_PROGRAMS:
        return True
    if program in _FILTER_PROGRAMS:
        return all(w.startswith("-") or w.isdigit() for w in words[1:])
    if program in ("echo", "printf"):
        # Literal text only: a variable or substitution could hold a URL.
        rest = segment.replace("$?", "")
        return "http" not in rest and "$" not in rest and "`" not in rest
    return program == "coordination" and words[1:2] != [] and words[1] in _CLAIM_VERBS


def is_single_creating_post(cmd: str) -> bool:
    """Whether ``cmd`` creates one comment/review and can print no other permalink.

    The output's permalinks are only attributable to the session when the
    command cannot have printed anyone else's: one creating segment
    (``gh pr|issue comment``, or a ``gh api`` POST to a comment/review
    endpoint), and every other segment either writes to a file, is known not
    to print a bare URL, or is a ``gh api`` read projected to non-URL fields.
    Sessions post inside compounds (claim, write the body file, post, release),
    so a plain "nothing else in the command" rule credits almost nothing. Edits (``--edit-last``, PATCH/PUT) print an
    old comment's permalink, and a GET carrying ``-f`` lists them, so only an
    explicit or default POST counts. Ambiguous compounds record
    nothing: under-crediting is the safe error.
    """
    posts = 0
    for segment in _split_shell_segments(_strip_heredoc_bodies(cmd)):
        api_args = _gh_api_args(segment)
        words = _command_words(segment) if api_args is None else []
        if _stdout_goes_to_file(segment):
            # A post hidden this way leaves no permalink of its own, so credit
            # nothing at all.
            is_comment = words[:1] == ["gh"] and _gh_verb(words)[1:] == ["comment"]
            if is_comment or (api_args is not None and _gh_api_writes(api_args)):
                return False
            if not _stderr_prints_no_permalink(segment):
                return False
            continue
        if api_args is not None:
            if _is_projected_read(api_args):
                continue
            if any(name == "--silent" for name, _ in _gh_api_parse(api_args).options):
                return False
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
        if not words:
            continue
        if os.path.basename(words[0]) != "gh":
            # Anything that could print a permalink of its own (cat, grep, curl,
            # bash -c ...) makes the output unattributable.
            if not _prints_no_permalink(segment, words):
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
