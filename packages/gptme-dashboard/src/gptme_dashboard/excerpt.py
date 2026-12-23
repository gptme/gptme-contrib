"""Plain-text excerpts of markdown and text files for the dashboard."""

import re

from gptme_agent_utils.frontmatter import split_frontmatter

_EXCERPT_DROP_RE = re.compile(
    r"<!--.*?-->|```.*?```|~~~.*?~~~",  # comments and fenced code are not prose
    re.DOTALL,
)
# A setext heading is a paragraph over a `===`/`---` underline: drop both, as for `#`.
_SETEXT_UNDERLINE_RE = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
_SETEXT_TEXT_RE = re.compile(r"^(?![ \t]*(?:[#|<>]|[-*+][ \t]|\d+\.[ \t]))(?=[^\n]*\S)")


def _without_setext_headings(text: str) -> str:
    """Drop heading paragraphs once, without retrying every paragraph suffix."""
    lines: list[str] = []
    paragraph_start: int | None = None
    for line in text.splitlines():
        if paragraph_start is not None and _SETEXT_UNDERLINE_RE.fullmatch(line):
            del lines[paragraph_start:]
            lines.append("")
            paragraph_start = None
            continue
        if _SETEXT_TEXT_RE.match(line):
            if paragraph_start is None:
                paragraph_start = len(lines)
        else:
            paragraph_start = None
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
        text = _EXCERPT_DROP_RE.sub("\n", text)
        text = _without_setext_headings(text)
    words: list[str] = []
    size = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if first_paragraph and words:
                break
            continue
        if markdown:
            if line.startswith(("#", "|", "<", "---", "===")):
                if first_paragraph and words:
                    break
                continue
            line = re.sub(r"^(>\s*)+", "", line)  # blockquote markers
            line = re.sub(r"^\[!\w+\]\s*", "", line)  # GitHub admonition tag
            line = re.sub(r"^([-*+]|\d+\.)\s+", "", line)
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
