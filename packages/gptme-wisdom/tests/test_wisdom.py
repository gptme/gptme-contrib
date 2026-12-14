"""Tests for gptme-wisdom: parsers, indexer, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_wisdom import BookDocument, BookIndex, parse_book_text
from gptme_wisdom.cli import main
from gptme_wisdom.indexer import _normalize_fts_query


SAMPLE_TEXT = """
# Chapter 1: Introduction

This is the introduction to the book. It covers the basics of the subject
and provides an overview of the topics that will be covered in subsequent
chapters. The introduction is designed to help readers understand the
scope of the material.

## 1.1 Background

The background section provides historical context and explains why this
topic is important. Understanding the history helps readers appreciate
the current state of the art and the problems that need to be solved.

## 1.2 Overview

This section gives a brief overview of each chapter's content to help
readers navigate the material and understand how the pieces fit together.

# Chapter 2: Core Concepts

This chapter introduces the core concepts that underpin the entire subject.
These concepts are fundamental and will be referenced throughout the book.
Readers who master these concepts will find the rest of the material much
easier to understand.

## 2.1 Key Definitions

Definitions are essential for precise communication in technical fields.
We provide careful definitions for each term before using it so that
readers can build an accurate mental model.

## 2.2 Fundamental Theorems

The fundamental theorems form the theoretical foundation. Each theorem
is stated precisely and accompanied by an intuitive explanation to help
readers understand why it is true, not just that it is true.

# Exercises

Solve the following exercises to test your understanding.
1. Derive the key formula.
2. Prove the main theorem.
"""


def make_docs(source: str = "testbook") -> list[BookDocument]:
    return parse_book_text(
        SAMPLE_TEXT,
        source=source,
        title="Test Book",
        url="https://example.org",
        license="CC BY 4.0",
        target_tokens=100,
        overlap_tokens=10,
        min_chunk_tokens=10,
    )


def test_parse_produces_chunks() -> None:
    docs = make_docs()
    assert len(docs) > 0


def test_parse_chapter_tracking() -> None:
    docs = make_docs()
    chapters = {d.chapter for d in docs}
    # Chapter 1 and Chapter 2 should appear
    assert any("Chapter 1" in c or "Introduction" in c for c in chapters)
    assert any("Chapter 2" in c or "Core Concepts" in c for c in chapters)


def test_parse_section_tracking() -> None:
    docs = make_docs()
    # h2-level headers (##) are treated as chapter boundaries (depth ≤ 2),
    # so numbered subsections like "## 1.1 Background" appear in chapters.
    chapters = {d.chapter for d in docs}
    assert any("1.1" in c or "Background" in c for c in chapters)


def test_parse_skips_exercises() -> None:
    docs = make_docs()
    # Exercises section should be skipped
    assert not any("Solve the following" in d.content for d in docs)
    assert not any("Derive the key formula" in d.content for d in docs)


def test_parse_provenance_fields() -> None:
    docs = make_docs()
    for doc in docs:
        assert doc.source == "testbook"
        assert doc.title == "Test Book"
        assert doc.url == "https://example.org"
        assert doc.license == "CC BY 4.0"


def test_parse_empty_text() -> None:
    docs = parse_book_text(
        "   \n\n   ",
        source="empty",
        title="Empty",
        url="",
    )
    assert docs == []


def test_book_index_add_and_search(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    docs = make_docs()
    with BookIndex(db_path=db) as idx:
        added = idx.add_many(iter(docs))
        assert added == len(docs)
        results = idx.search("core concepts fundamental")
        assert len(results) > 0
        assert all("score" in r for r in results)


def test_book_index_dedup(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    docs = make_docs()
    with BookIndex(db_path=db) as idx:
        first = idx.add_many(iter(docs))
        second = idx.add_many(iter(docs))
    assert first == len(docs)
    assert second == 0  # all duplicates


def test_book_index_count(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    docs = make_docs()
    with BookIndex(db_path=db) as idx:
        idx.add_many(iter(docs))
        total = idx.count()
        by_source = idx.count(source="testbook")
        missing = idx.count(source="nonexistent")
    assert total == len(docs)
    assert by_source == len(docs)
    assert missing == 0


def test_book_index_sources(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    docs_a = make_docs("booka")
    docs_b = make_docs("bookb")
    with BookIndex(db_path=db) as idx:
        idx.add_many(iter(docs_a))
        idx.add_many(iter(docs_b))
        sources = idx.sources()
    slugs = {s["source"] for s in sources}
    assert "booka" in slugs
    assert "bookb" in slugs


def test_book_index_remove(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    docs = make_docs()
    with BookIndex(db_path=db) as idx:
        idx.add_many(iter(docs))
        removed = idx.remove_source("testbook")
        remaining = idx.count()
    assert removed == len(docs)
    assert remaining == 0


def test_book_index_source_filter_in_search(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    docs_a = make_docs("booka")
    docs_b = make_docs("bookb")
    with BookIndex(db_path=db) as idx:
        idx.add_many(iter(docs_a))
        idx.add_many(iter(docs_b))
        results = idx.search("core concepts", source="booka")
    assert all(r["source"] == "booka" for r in results)


# CLI tests
def _make_db(tmp_path: Path) -> Path:
    """Helper: create a populated DB and return its path."""
    db = tmp_path / "test.db"
    docs = make_docs("sicp")
    with BookIndex(db_path=db) as idx:
        idx.add_many(iter(docs))
    return db


def test_cli_list_empty(tmp_path: Path) -> None:
    runner = CliRunner()
    db = tmp_path / "nonexistent.db"
    result = runner.invoke(main, ["--db", str(db), "list"])
    assert result.exit_code == 0
    assert "no wisdom index" in result.output.lower() or "ingest" in result.output.lower()


def test_cli_list(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(main, ["--db", str(db), "list"])
    assert result.exit_code == 0
    assert "sicp" in result.output


def test_cli_list_json(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(main, ["--db", str(db), "list", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert isinstance(data, list)
    assert any(s["source"] == "sicp" for s in data)


def test_cli_search(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(main, ["--db", str(db), "search", "core concepts"])
    assert result.exit_code == 0


def test_cli_search_json(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(main, ["--db", str(db), "search", "--json", "chapter"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert isinstance(data, list)


def test_cli_search_context(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(main, ["--db", str(db), "search", "--context", "definitions"])
    assert result.exit_code == 0
    assert "## Wisdom:" in result.output


def test_cli_search_prompt_env(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["--db", str(db), "search", "--context", "--prompt-env"],
        env={"GPTME_PROMPT_INITIAL": "definitions"},
    )
    assert result.exit_code == 0
    assert "## Wisdom: definitions" in result.output


def test_cli_search_prompt_env_empty_is_noop(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["--db", str(db), "search", "--prompt-env"],
        env={"GPTME_PROMPT_INITIAL": ""},
    )
    assert result.exit_code == 0
    assert result.output == ""


def test_cli_context_cmd_toml(tmp_path: Path) -> None:
    db = tmp_path / "a path" / "wisdom.db"
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "--db",
            str(db),
            "context-cmd",
            "--limit",
            "2",
            "--source",
            "sicp",
            "--toml",
        ],
    )
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "[prompt]"
    command = json.loads(lines[1].removeprefix("context_cmd = "))
    assert "gptme wisdom" in command
    assert "--prompt-env" in command
    assert "--limit 2" in command
    assert "--source sicp" in command
    assert f"'{db}'" in command


def test_cli_search_no_index(tmp_path: Path) -> None:
    runner = CliRunner()
    db = tmp_path / "missing.db"
    result = runner.invoke(main, ["--db", str(db), "search", "anything"])
    assert result.exit_code != 0


def test_cli_ingest(tmp_path: Path) -> None:
    db = tmp_path / "new.db"
    book_file = tmp_path / "book.txt"
    book_file.write_text(SAMPLE_TEXT)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "--db",
            str(db),
            "ingest",
            "--source",
            "sicp",
            "--file",
            str(book_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "ingested" in result.output


def test_cli_ingest_custom_metadata(tmp_path: Path) -> None:
    db = tmp_path / "new.db"
    book_file = tmp_path / "book.txt"
    book_file.write_text(SAMPLE_TEXT)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "--db",
            str(db),
            "ingest",
            "--source",
            "custom",
            "--title",
            "Custom Book",
            "--file",
            str(book_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "custom" in result.output


def test_cli_ingest_missing_title(tmp_path: Path) -> None:
    db = tmp_path / "new.db"
    book_file = tmp_path / "book.txt"
    book_file.write_text(SAMPLE_TEXT)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "--db",
            str(db),
            "ingest",
            "--source",
            "unknownslug",
            "--file",
            str(book_file),
        ],
    )
    assert result.exit_code != 0
    assert "title" in result.output.lower() or "error" in result.output.lower()


def test_cli_remove(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    runner = CliRunner()
    result = runner.invoke(main, ["--db", str(db), "remove", "--yes", "sicp"])
    assert result.exit_code == 0
    assert "removed" in result.output


def test_normalize_fts_query_strips_keyword_operators() -> None:
    # FTS5 keyword operators in prompt text must not be interpreted as syntax
    assert "AND" not in _normalize_fts_query("Compare paging AND segmentation")
    assert "OR" not in _normalize_fts_query("caching OR buffering strategies")
    assert "NOT" not in _normalize_fts_query("networking NOT TCP")
    assert "NEAR" not in _normalize_fts_query("terms NEAR other")
    # Partial matches inside words must NOT be stripped (e.g. "android" contains "and")
    result = _normalize_fts_query("android memory management")
    assert "android" in result
    # Special chars still stripped (including FTS5 column-filter colon)
    assert "(" not in _normalize_fts_query("search (term)")
    assert ":" not in _normalize_fts_query("Explain: virtual memory")


def test_hyphenated_query_matches_hyphenated_text(tmp_path: Path) -> None:
    # unicode61 indexes "Copy-on-write" as copy/on/write; the query must too (#2362 W1).
    with BookIndex(tmp_path / "w.db") as idx:
        idx.add(
            BookDocument(
                source="ostep",
                title="OSTEP",
                chapter="VM",
                section="",
                content="Copy-on-write lets fork share pages until a write happens.",
                url="",
            )
        )
        assert idx.search("copy on write")
        assert idx.search("copy-on-write")


@pytest.mark.parametrize(
    "query",
    ["virtual memory, page tables", "virtual memory page tables?", "'memory tables'"],
)
def test_punctuation_does_not_turn_query_into_a_phrase(tmp_path: Path, query: str) -> None:
    # , ? ' used to fail the bare MATCH and fall back to one exact phrase (#2362 W2).
    with BookIndex(tmp_path / "w.db") as idx:
        idx.add(
            BookDocument(
                source="ostep",
                title="OSTEP",
                chapter="VM",
                section="",
                content="Virtual memory is implemented with page tables.",
                url="",
            )
        )
        assert idx.search(query)


def test_query_without_terms_returns_nothing(tmp_path: Path) -> None:
    with BookIndex(tmp_path / "w.db") as idx:
        assert idx.search("?!, -") == []


def test_indented_code_comments_and_prose_are_not_chapters():
    """An indented ``# comment`` in a code listing and prose starting with
    "Part of" must not become chapter labels; real headers still do."""
    body = " ".join(["word"] * 80)
    text = "\n".join(
        [
            "# Chapter 1 Variables",
            body,
            "    # compute the percentage of the hour that has elapsed",
            body,
            "Part of the problem with lists is aliasing.",
            body,
            "Part II Advanced",
            body,
        ]
    )
    docs = parse_book_text(
        text, source="t", title="T", url="u", target_tokens=5000, min_chunk_tokens=10
    )
    chapters = {d.chapter for d in docs}
    assert chapters == {"Chapter 1 Variables", "Part II Advanced"}


def test_spelled_out_chapter_numbers_and_indented_headings():
    """ "Chapter One" is a chapter (word numerals count), and headings indented
    by up to three spaces are ATX headings, not body text."""
    body = " ".join(["word"] * 80)
    text = "\n".join(
        [
            "Chapter One Getting Started",
            body,
            "   ### Section Inside",
            body,
            "    # not a heading: four spaces is an indented code comment",
            body,
            "Part Two Advanced",
            body,
        ]
    )
    docs = parse_book_text(
        text, source="t", title="T", url="u", target_tokens=5000, min_chunk_tokens=10
    )
    chapters = {d.chapter for d in docs}
    assert chapters == {"Chapter One Getting Started", "Part Two Advanced"}
    sections = {d.section for d in docs}
    assert "Section Inside" in sections
    # The indented comment stays body text, not a section boundary.
    assert not any("not a heading" in s for s in sections)


def test_wrapped_prose_chapter_references_are_not_chapters():
    """A hard-wrapped prose line starting with "Chapter 3"/"Part one" is body
    text, not a chapter heading: a heading's title is capitalised or follows a
    separator, while prose continues in lower case."""
    body = " ".join(["word"] * 80)
    text = "\n".join(
        [
            "# Chapter 1 Variables",
            body,
            "Chapter 3 showed how lists are mutable, so",
            body,
            "Part one of the solution is to copy the list.",
            body,
            "Chapter 4, the interpreter evaluates the expression.",
            body,
            "Chapter 3 - the interpreter walks the AST",
            body,
            "Chapter 2.5 covers the design",
            body,
            "Chapter 2: Core Concepts",
            body,
            "Part Two Advanced Topics",
            body,
        ]
    )
    docs = parse_book_text(
        text, source="t", title="T", url="u", target_tokens=5000, min_chunk_tokens=10
    )
    chapters = {d.chapter for d in docs}
    assert chapters == {
        "Chapter 1 Variables",
        "Chapter 2: Core Concepts",
        "Part Two Advanced Topics",
    }
    # The prose lines stay in the body instead of being dropped as headings.
    contents = " ".join(d.content for d in docs)
    assert "showed how lists are mutable" in contents
    assert "solution is to copy the list" in contents
    assert "walks the AST" in contents
    assert "covers the design" in contents


def test_fenced_code_comment_is_not_a_chapter():
    """A column-0 "# comment" inside a fenced code block is code, not an H1
    chapter; headings resume after the fence closes."""
    body = " ".join(["word"] * 80)
    text = "\n".join(
        [
            "# Chapter 1 Variables",
            body,
            "```python",
            "# compute the percentage of the hour that has elapsed",
            "minutes = 100",
            "~~~",
            "# a tilde line does not close a backtick fence",
            "```",
            body,
            "~~~",
            "# not a heading either",
            "~~~",
            body,
            "    ```",
            "# Chapter 2 Core Concepts",
            body,
        ]
    )
    docs = parse_book_text(
        text, source="t", title="T", url="u", target_tokens=5000, min_chunk_tokens=10
    )
    chapters = {d.chapter for d in docs}
    # The four-space-indented fence is an indented code block, not a fence, so
    # the heading that follows it is still recognised.
    assert chapters == {"Chapter 1 Variables", "Chapter 2 Core Concepts"}
    contents = " ".join(d.content for d in docs)
    assert "compute the percentage of the hour" in contents
    assert "a tilde line does not close" in contents
    assert "not a heading either" in contents
    # Fence markers are syntax, not prose (an indented one is code, so kept).
    assert "```python" not in contents
    assert "~~~" in contents  # A mismatched fence inside code is literal content.


@pytest.mark.parametrize(
    ("opening", "literal", "closing"),
    [
        ("````python", "```", "````"),
        ("~~~~python", "~~~", "~~~~"),
        ("```python", "```not a closing fence", "```"),
        ("~~~python", "~~~not a closing fence", "~~~"),
        ("```python", "~~~", "````` \t"),
        ("~~~python", "```", "~~~~~ \t"),
    ],
)
def test_fences_require_matching_length_and_whitespace_close(opening, literal, closing):
    text = "\n".join(
        [
            "# Chapter 1",
            opening,
            literal,
            "# literal code comment",
            closing,
            "# Chapter 2",
            "Body after the real closing fence.",
            "# Exercises",
            "This exercise must be skipped.",
        ]
    )
    docs = parse_book_text(text, source="t", title="T", url="u", min_chunk_tokens=1)
    assert [d.chapter for d in docs] == ["Chapter 1", "Chapter 2"]
    assert literal in docs[0].content
    assert "# literal code comment" in docs[0].content
    assert not any("exercise must" in d.content for d in docs)


def test_backtick_info_string_cannot_contain_backticks():
    text = "\n".join(
        [
            "# Chapter 1",
            "```x``` is inline code",
            "# Chapter 2",
            "Body after inline code, not inside a fence.",
        ]
    )
    docs = parse_book_text(text, source="t", title="T", url="u", min_chunk_tokens=1)
    assert [d.chapter for d in docs] == ["Chapter 1", "Chapter 2"]
    assert "```x``` is inline code" in docs[0].content


@pytest.mark.parametrize("separator", ["~~~~~~~~", "~~~ * ~~~", "```"])
def test_unclosed_fence_is_literal_text(separator):
    """A fence run that never closes is a decorative separator, not a code
    block to the end of the book: later headings are still recognised, and
    a stray run after a noise heading must not drop every later chapter."""
    text = "\n".join(
        [
            "# Chapter 1",
            "Body of chapter one.",
            "## Exercises",
            separator,
            "This exercise must be skipped.",
            "# Chapter 2",
            "Body of chapter two.",
            "~~~ Part II ~~~",
            "# Chapter 3",
            "Body of chapter three.",
        ]
    )
    docs = parse_book_text(text, source="t", title="T", url="u", min_chunk_tokens=1)
    assert [d.chapter for d in docs] == ["Chapter 1", "Chapter 2", "Chapter 3"]
    assert "Body of chapter three." in docs[2].content
    assert not any("exercise must" in d.content for d in docs)


def test_paired_decorative_tilde_breaks_do_not_hide_headings():
    """gptme/gptme-contrib#2984: two blank-separated ``~~~`` scene breaks are
    separators, not a code fence, so the heading between them is found and the
    Exercises skip ends there."""
    w = lambda t, n: " ".join(f"{t}{i}" for i in range(n))  # noqa: E731
    text = (
        f"# Chapter One\n{w('one', 100)}\n\n# Exercises\n{w('ex', 50)}\n\n"
        f"~~~\n\n# Chapter Two\n{w('two', 100)}\n\n~~~\n\n{w('more', 100)}\n"
    )
    docs = parse_book_text(text, source="s", title="t", url="")
    assert {d.chapter for d in docs} == {"Chapter One", "Chapter Two"}
    contents = " ".join(d.content for d in docs)
    assert "two0" in contents and "more0" in contents
    assert "ex0" not in contents


def test_decorative_pair_does_not_reopen_at_second_break():
    text = "\n".join(
        [
            "",
            "~~~",
            "",
            "# Chapter 2",
            "Body two.",
            "```python",
            "# comment in code",
            "```",
            "",
            "~~~",
            "",
            "# Chapter 3",
            "Body three.",
            "~~~python",
            "x = 1",
            "~~~",
        ]
    )
    docs = parse_book_text(text, source="t", title="T", url="u", min_chunk_tokens=1)
    assert {d.chapter for d in docs if d.chapter} == {"Chapter 2", "Chapter 3"}
    assert any("x = 1" in d.content for d in docs if d.chapter == "Chapter 3")


@pytest.mark.parametrize("later_break", ["", "~~~"])
def test_blank_first_code_line_does_not_orphan_tilde_close(later_break):
    text = "\n".join(
        [
            "# Chapter 1",
            "Body of chapter one.",
            "# Exercises",
            "",
            "~~~",
            "",
            "# comment in code",
            "x = 1",
            "~~~",
            "# Chapter 3",
            "Body of chapter three.",
            later_break,
        ]
    )
    docs = parse_book_text(text, source="t", title="T", url="u", min_chunk_tokens=1)
    assert [d.chapter for d in docs] == ["Chapter 1", "Chapter 3"]
    assert docs[1].content.startswith("Body of chapter three.")


def test_tilde_fence_with_code_on_next_line_still_hides_comments():
    body = " ".join(["word"] * 80)
    text = "\n".join(
        ["# Chapter 1", body, "", "~~~", "# comment in code", "x = 1", "~~~", "", body]
    )
    docs = parse_book_text(
        text, source="t", title="T", url="u", target_tokens=5000, min_chunk_tokens=10
    )
    assert {d.chapter for d in docs} == {"Chapter 1"}
