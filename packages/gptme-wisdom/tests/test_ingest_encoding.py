"""Books that are not plain UTF-8: say what was lost, and keep the first heading."""

from click.testing import CliRunner
from gptme_wisdom.cli import main

BOOK = "# Chapter One\n\n" + "The café serves a loop in constant space. " * 30 + "\n"


def _ingest(tmp_path, data: bytes):
    book = tmp_path / "book.md"
    book.write_bytes(data)
    db = tmp_path / "wisdom.db"
    args = ["--db", str(db), "ingest", "--source", "b", "--title", "B", "--file", str(book)]
    return CliRunner().invoke(main, args), db


def test_a_latin1_book_is_ingested_with_a_warning(tmp_path):
    result, _ = _ingest(tmp_path, BOOK.encode("latin-1"))

    assert result.exit_code == 0, result.output
    assert "30 place(s)" in result.output
    assert "iconv" in result.output


def test_a_utf8_book_gives_no_warning(tmp_path):
    result, _ = _ingest(tmp_path, (BOOK + "A real \ufffd sign.\n").encode("utf-8"))

    assert result.exit_code == 0, result.output
    assert "warning" not in result.output


def test_a_byte_order_mark_does_not_hide_the_first_heading(tmp_path):
    result, db = _ingest(tmp_path, BOOK.encode("utf-8-sig"))
    assert result.exit_code == 0, result.output

    found = CliRunner().invoke(main, ["--db", str(db), "search", "constant space"])

    assert "Chapter One" in found.output
    assert "\ufeff" not in found.output
