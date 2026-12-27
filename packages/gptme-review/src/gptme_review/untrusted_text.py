"""Make text and names from a pull request safe to put in a prompt or an API path."""

import re
import urllib.parse

#: A backtick or tilde fence whose info string starts with json/yaml/yml,
#: anywhere (a blockquote, list or prose prefix must not hide it), up to a line
#: holding only the same fence (behind the same ``>`` prefix when the fence
#: opened in a blockquote) or the end. An inline mention with no closer
#: therefore removes the rest of the text: on untrusted input that is the safe
#: side, and the marker says so. A match starts only where a run starts, so a
#: long run of fence characters stays linear.
_STRUCTURED_FENCE_RE = re.compile(
    r"(?:(?:^|(?<=\n))(?P<q>[ \t]*>[ \t>]*))?"
    r"(?:(?<!`)(?P<b>`{3,})|(?<!~)(?P<t>~{3,}))[ \t]*(?:json|yaml|yml).*?"
    r"(?:\n(?(q)(?P=q)| {0,3})(?:(?P=b)`*|(?P=t)~*)[ \t]*(?=\n|\Z)|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def strip_structured_fences(text: str) -> str:
    """Remove fenced JSON/YAML from untrusted PR text.

    A PR body embedding a fake-clean findings block could otherwise be copied
    verbatim into the review output. Line endings are normalised first, so a
    CRLF body from GitHub's web editor is stripped the same as an LF one.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _STRUCTURED_FENCE_RE.sub("[code block removed]", text)


def contents_endpoint(repo: str, path: str, ref: str) -> str | None:
    """The Contents API endpoint for exactly ``path`` at ``ref``.

    Git allows ``?``, ``&`` and ``#`` in filenames, so both parts are quoted.
    ``.`` and ``..`` are never Git tree entry names, and quoting does not change
    them, so a path containing such a segment returns ``None``.
    """
    if any(segment in (".", "..") for segment in path.split("/")):
        return None
    quoted_path = urllib.parse.quote(path, safe="/")
    quoted_ref = urllib.parse.quote(ref, safe="")
    return f"repos/{repo}/contents/{quoted_path}?ref={quoted_ref}"
