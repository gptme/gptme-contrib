"""Regression tests for empty lesson frontmatter (gptme/gptme-contrib#3472)."""

from gptme_rag.lesson_matcher import extract_frontmatter


def test_empty_frontmatter_block():
    # `---` immediately followed by `---` is a valid empty block: the body
    # must be returned without either fence (gptme/gptme-contrib#3472).
    content = "---\n---\n# Body\n"
    fm, body = extract_frontmatter(content)
    assert fm == {}
    assert body == "# Body"


def test_empty_frontmatter_does_not_run_to_later_rule():
    # A later `---` rule in the body must not be mistaken for the closer,
    # which would turn body text into metadata.
    content = "---\n---\nkeywords: foo\n---\nrest\n"
    fm, body = extract_frontmatter(content)
    assert fm == {}
    assert body.startswith("keywords: foo")


def test_empty_frontmatter_crlf():
    content = "---\r\n---\r\n# Body\r\n"
    fm, body = extract_frontmatter(content)
    assert fm == {}
    assert body == "# Body"
