"""Plain-text excerpts of markdown and text files for the dashboard."""

import re
from collections.abc import Collection

from gptme_agent_utils.frontmatter import split_frontmatter

# Comments and fenced code are not prose. A comment that starts its line is a block
# and ends the paragraph; one inside a line just disappears.
_EXCERPT_DROP_RE = re.compile(
    r"(?P<block>^[ \t]*<!--.*?-->|```.*?```|~~~.*?~~~)|<!--.*?-->",
    re.DOTALL | re.MULTILINE,
)
# A setext heading is a paragraph over a `===`/`---` underline: drop both, as for `#`.
_SETEXT_UNDERLINE_RE = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
_THEMATIC_BREAK_RE = re.compile(r"[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*")
_LIST_MARKER_RE = re.compile(r"(?:[-*+]|(\d{1,9})[.)])[ \t]+")
_NOT_PARAGRAPH = ("#", "|", "<")


def _list_marker(
    line: str, after_text: bool, column: int = 0, columns: Collection[int] = ()
) -> re.Match[str] | None:
    """Match a list marker at the start of *line*.

    Directly after other text, a number is only a marker if it is 1 or lines up with
    a numbered item of the same list (*columns*, give or take one for right-aligned
    numbers). So a sentence wrapped before ``2024.`` keeps its year, also inside a
    list item.
    """
    marker = _LIST_MARKER_RE.match(line)
    if marker and after_text and marker[1] and int(marker[1]) != 1:
        if not any(abs(column - c) <= 1 for c in columns):
            return None
    return marker


def _without_setext_headings(text: str) -> str:
    """Drop heading paragraphs once, without retrying every paragraph suffix.

    Text that continues a list item or blockquote is not a heading: an underline at
    the margin below it is a thematic break.
    """
    lines: list[str] = []
    paragraph_start: int | None = None
    in_container = False  # inside a list item or quote, up to the next blank line
    in_list = False  # indented text still belongs to the list after a blank line
    for line in text.splitlines():
        if paragraph_start is not None and _SETEXT_UNDERLINE_RE.fullmatch(line):
            del lines[paragraph_start:]
            lines.append("")
            paragraph_start = None
            continue
        stripped = line.strip()
        if not stripped:
            paragraph_start = None
            in_container = False
        elif _THEMATIC_BREAK_RE.fullmatch(line) or stripped.startswith(_NOT_PARAGRAPH):
            paragraph_start = None
            in_container = in_list = False
        elif stripped.startswith(">") or _list_marker(stripped, paragraph_start is not None):
            paragraph_start = None
            in_container = True
            in_list = not stripped.startswith(">")
        elif not in_container and paragraph_start is None:
            if in_list and line.startswith(("  ", "\t")):
                in_container = True
            else:
                in_list = False
                paragraph_start = len(lines)
        lines.append(line)
    return "\n".join(lines)


_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
# Only paired emphasis markers are markup; underscores inside identifiers such as
# gptme_hooks_plugin are text (CommonMark: no intraword `_` emphasis).
_MD_CODE_RE = re.compile(r"`+([^`]+?)`+")
_MD_STAR_EMPH_RE = re.compile(r"(\*{1,3})(?=\S)(.+?)(?<=\S)\1")
_MD_UNDERSCORE_EMPH_RE = re.compile(r"(?<!\w)(_{1,3})(?=\S)(.+?)(?<=\S)\1(?!\w)")


def markdown_plain(text: str) -> str:
    """Flatten inline markdown to text: images dropped, links to their label."""
    # Code spans are literal: park their content first so `__init__`, `*args` or
    # `[x](y)` inside backticks is not read as emphasis, a link or an image.
    spans: list[str] = []

    def park(m: re.Match[str]) -> str:
        spans.append(m.group(1))
        return f"\x00{len(spans) - 1}\x00"

    text = _MD_CODE_RE.sub(park, text)
    text = _MD_IMAGE_RE.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_STAR_EMPH_RE.sub(r"\2", text)
    text = _MD_UNDERSCORE_EMPH_RE.sub(r"\2", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], text).strip()


def text_excerpt(
    text: str, limit: int = 220, markdown: bool = True, first_paragraph: bool = False
) -> str:
    """First prose of a file as one plain-text line, at most *limit* characters.

    Markdown: frontmatter, headings, fenced code, HTML comments, images/badges and
    tables are skipped and inline markup is flattened. Other text files: comment
    and blank lines are skipped. With *first_paragraph*, the excerpt ends at the
    first blank line or skipped line after prose has started.
    """
    if markdown:
        try:
            _, text = split_frontmatter(text)
        except ValueError:
            pass
        text = _EXCERPT_DROP_RE.sub(lambda m: "\n" if m["block"] else "", text)
        text = _without_setext_headings(text)
    words: list[str] = []
    size = 0
    after_text = False  # the line above is text of the same block
    after_blank = False
    in_item = False  # that block is a list item
    columns: set[int] = set()  # where the numbered items of this list start
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            after_text = False
            after_blank = True
            if first_paragraph and words:
                break
            continue
        if markdown:
            line = re.sub(r"[ \t]+", " ", line)  # a dropped comment leaves its spaces
            quoted = re.sub(r"^(>\s*)+", "", line)  # blockquote markers
            # An empty bullet cannot interrupt a paragraph: there `*` and `+` are text.
            empty_bullet = quoted == "-" or (quoted in ("*", "+") and (in_item or not after_text))
            if (
                line.startswith(("#", "|", "<", "---", "==="))
                or empty_bullet
                or _THEMATIC_BREAK_RE.fullmatch(quoted)
            ):
                after_text = False
                columns.clear()
                if first_paragraph and words:
                    break
                continue
            line = re.sub(r"^\[!\w+\]\s*", "", quoted)  # GitHub admonition tag
            column = len(raw) - len(raw.lstrip(" \t>"))
            marker = _list_marker(line, after_text, column, columns)
            if after_blank and not marker and not raw.startswith(("  ", "\t")):
                columns.clear()  # a paragraph at the margin ends the list
            after_blank = False
            in_item = bool(marker) or (in_item and after_text)
            if marker:
                line = line[marker.end() :]
                # A new item ends the lists nested in the items before it.
                columns = {c for c in columns if c <= column + 1}
                if marker[1]:
                    columns.add(column)
            after_text = True
            line = markdown_plain(line)
            if not line:
                continue
        elif line.startswith(("#", ";", "//")):
            if first_paragraph and words:
                break
            continue
        words.append(line)
        size += len(line) + 1
        if size > limit:
            break
    out = " ".join(words)
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"
