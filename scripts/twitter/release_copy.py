"""The editor's text for one release: what gets posted, and the summary on the release page.

An editor (a person or an agent) writes one markdown file per release into a shared
repository that the announcer can read with ``gh``:

    <dir>/<owner>-<repo>-<tag>.md

    ## Post
    The announcement, up to 270 weighted characters. The release link is a reply.

    ## Summary
     - What changed for users since the last stable release.

    ## Picture
    ![What it shows, for people who can't see it](name-of-a-file-beside-this-one.png)

All sections are optional. ``## No post`` followed by a reason, instead of ``## Post``,
means the editor decided that this release needs no post. Everything before the first
of these headings is a note to readers of the file and is never published, and neither
are HTML comments. Any other ``##`` heading makes the file unusable: its text would
otherwise go out as a part of the section above it.

The picture goes with the post on X. Whatever is wrong with it, the post goes out
without it.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SECTIONS = ("Post", "No post", "Summary", "Picture")
_SECTION_RE = re.compile(r"^ {0,3}##(?!#)(.*)$", re.MULTILINE)
# One file name, no folders: the picture lies beside the text.
# Brackets are fine in the description, "](" is not: that would be a second picture.
_PICTURE_RE = re.compile(r"!\[((?:(?!\]\().)+)\]\((\w[\w.-]*)\)")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# Not "### Summary": that is a part of some package's changelog, not of the page.
_SUMMARY_RE = re.compile(r"^#{1,2} Summary[^\S\n]*\r?$", re.MULTILINE)
_HEADING_RE = re.compile(r"^#{1,2} \S", re.MULTILINE)
# A code block, up to the end of the text if it is never closed, as GitHub renders it.
_FENCE_RE = re.compile(
    r"^ {0,3}(`{3,}|~{3,})[^`\n]*\n.*?(?:^ {0,3}\1[`~]*[^\S\n]*$|(?P<open>\Z))",
    re.MULTILINE | re.DOTALL,
)

_RAW = "Accept: application/vnd.github.raw"


class CopyUnavailable(Exception):
    """The editor's folder or file could not be read, or the file is not usable."""


class _NotFound(CopyUnavailable):
    """GitHub answered 404."""


class RateLimited(CopyUnavailable):
    """GitHub refused the read for now, which says nothing about the file."""


class SummaryRefused(Exception):
    """This account may not edit the release page. Trying again won't change that."""


@dataclass(frozen=True)
class ReleaseCopy:
    post: str | None = None
    summary: str | None = None
    no_post: str | None = None
    picture: str | None = None  # the section as written; see fetch_picture

    @property
    def decided(self) -> bool:
        """True once the editor said what to do about the post."""
        return self.post is not None or self.no_post is not None


def copy_filename(repo: str, tag: str) -> str:
    return f"{repo.replace('/', '-')}-{tag}.md"


def parse_copy(text: str) -> ReleaseCopy:
    """Read the sections. An empty section counts as missing.

    Raises ValueError for anything that could publish text nobody meant to publish.
    """
    text = _COMMENT_RE.sub("", text.replace("\r\n", "\n"))
    if "<!--" in text:
        raise ValueError("an HTML comment is not closed")
    if any(block["open"] is not None for block in _FENCE_RE.finditer(text)):
        # It would swallow the sections below it.
        raise ValueError("a code block is not closed")
    known = {name.lower(): name for name in _SECTIONS}
    heads = list(_SECTION_RE.finditer(_without_code(text)))
    ends = [head.start() for head in heads[1:]] + [len(text)]
    sections: dict[str, str] = {}
    for head, end in zip(heads, ends):
        heading, content = head[1], text[head.end() : end]
        name = known.get(heading.strip().lower())
        if name is None:
            raise ValueError(f"unknown section '##{heading.rstrip()}'")
        if name in sections:
            raise ValueError(f"section '## {name}' appears twice")
        if content.strip():
            sections[name] = content.strip()
    if "Post" in sections and "No post" in sections:
        raise ValueError("'## Post' and '## No post' contradict each other")
    return ReleaseCopy(
        post=sections.get("Post"),
        summary=sections.get("Summary"),
        no_post=sections.get("No post"),
        picture=sections.get("Picture"),
    )


def _gh_api(path: str, *extra: str, text: bool = True):
    """What GitHub answers, as text or (``text=False``) as bytes."""
    try:
        result = subprocess.run(
            ["gh", "api", path, *extra], capture_output=True, text=text, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CopyUnavailable(f"gh api {path}: {exc}") from exc
    if result.returncode != 0:
        stderr = result.stderr if text else result.stderr.decode(errors="replace")
        error = CopyUnavailable
        if "HTTP 404" in stderr:
            error = _NotFound
        elif "rate limit" in stderr.lower():
            error = RateLimited
        raise error(f"gh api {path}: {stderr.strip()}")
    return result.stdout


def _contents_path(source: str) -> str:
    owner_repo, _, folder = source.partition(":")
    return f"repos/{owner_repo}/contents/{folder.strip('/')}"


def fetch_picture(source: str, section: str, target: Path) -> tuple[Path, str]:
    """Save the picture of a ``## Picture`` section in ``target``: (file, description)."""
    match = _PICTURE_RE.fullmatch(section)
    if match is None:
        raise CopyUnavailable(
            "'## Picture' must be one line, ![what it shows](file-beside-the-text.png)"
        )
    alt, name = match.groups()
    content = _gh_api(f"{_contents_path(source)}/{name}", "-H", _RAW, text=False)
    path = target / name
    try:
        path.write_bytes(content)
    except OSError as exc:
        raise CopyUnavailable(f"{name}: {exc}") from exc
    return path, alt


def fetch_copy(source: str, repo: str, tag: str) -> ReleaseCopy | None:
    """The editor's copy for this release, or None if there is no file yet.

    ``source`` is ``owner/repo:folder``. GitHub answers 404 both for a missing file and
    for a repository the caller may not read. Only when the folder can be read does a
    404 for the file mean "not written yet".
    """
    base = _contents_path(source)
    name = copy_filename(repo, tag)
    try:
        text = _gh_api(f"{base}/{name}", "-H", _RAW)
    except _NotFound:
        _gh_api(base)
        return None
    try:
        return parse_copy(text)
    except ValueError as exc:
        raise CopyUnavailable(f"{name}: {exc}") from exc


def _without_code(body: str) -> str:
    """The body with code blocks blanked out, every other character where it was."""
    return _FENCE_RE.sub(lambda block: " " * len(block[0]), body)


def has_summary(body: str) -> bool:
    return bool(_SUMMARY_RE.search(_without_code(body)))


def insert_summary(body: str, summary: str) -> str:
    """Put the summary above the first heading, below the notes' opening lines."""
    section = f"## Summary\n\n{summary}\n\n"
    first = _HEADING_RE.search(_without_code(body))
    if first is None:
        return f"{body.rstrip()}\n\n{section}" if body.strip() else section
    return body[: first.start()] + section + body[first.start() :]


def publish_summary(repo: str, tag: str, summary: str) -> tuple[bool, str]:
    """Add the summary to the release page. Returns (success, message).

    The edit replaces the whole text, so read it right before: somebody may have changed
    the page since the caller looked at it.

    Raises SummaryRefused when the page can be read but not edited.
    """

    def gh_release(*args: str, stdin: str | None = None) -> str:
        return subprocess.run(
            ["gh", "release", *args, "--repo", repo],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout

    try:
        body = json.loads(gh_release("view", tag, "--json", "body"))["body"]
        if has_summary(body):
            return True, "there already"
        try:
            gh_release(
                "edit", tag, "--notes-file", "-", stdin=insert_summary(body, summary)
            )
        except subprocess.CalledProcessError as exc:
            # GitHub answers 404 as well as 403 for an edit without write access.
            stderr = str(exc.stderr or "").strip()
            if (
                re.search(r"HTTP 40[34]\b", stderr)
                and "rate limit" not in stderr.lower()
            ):
                raise SummaryRefused(stderr) from exc
            raise
    except subprocess.CalledProcessError as exc:
        return False, str(exc.stderr or exc).strip()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        return False, str(exc)
    return True, ""
