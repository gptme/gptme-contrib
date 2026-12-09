from click.testing import CliRunner

from gptme_wisdom.cli import main
from gptme_wisdom.indexer import BookIndex
from gptme_wisdom.parsers import BookDocument


def _words(prefix: str, n: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(n))


def _doc(source: str, chapter: str, content: str) -> BookDocument:
    return BookDocument(
        source=source, title="t", chapter=chapter, section="", content=content, url=""
    )


def test_replace_source_updates_labels_and_drops_stale_chunks(tmp_path):
    with BookIndex(db_path=tmp_path / "w.db") as idx:
        idx.add_many(iter([_doc("s", "old", _words("a", 60)), _doc("s", "old", _words("b", 60))]))
        idx.add(_doc("other", "keep", _words("c", 60)))

        removed, added = idx.replace_source("s", iter([_doc("s", "new", _words("a", 60))]))

        assert (removed, added) == (2, 1)
        assert idx.count(source="s") == 1
        assert idx.count(source="other") == 1
        hits = idx.search("a1", source="s")
        assert [h["chapter"] for h in hits] == ["new"]
        assert not idx.search("b1", source="s")


def test_cli_reingest_does_not_duplicate(tmp_path):
    db = tmp_path / "w.db"
    book = tmp_path / "book.md"
    args = ["--db", str(db), "ingest", "--file", str(book), "--source", "s", "--title", "t"]
    runner = CliRunner()

    book.write_text("# Chapter One\n" + _words("w", 3000))
    assert runner.invoke(main, args).exit_code == 0

    book.write_text("# Chapter One\n" + _words("w", 3000))
    result = runner.invoke(main, args + ["--target-tokens", "500"])
    assert result.exit_code == 0, result.output
    assert "replacing" in result.output
    with BookIndex(db_path=db) as idx:
        parsed = int(result.output.split(": ")[1].split()[0])
        assert idx.count(source="s") == parsed


def test_cli_append_preserves_earlier_parts_and_skips_duplicates(tmp_path):
    db = tmp_path / "w.db"
    book = tmp_path / "part.md"
    args = ["--db", str(db), "ingest", "--file", str(book), "--source", "s", "--title", "t"]
    runner = CliRunner()

    book.write_text("# Part One\n" + _words("first", 100))
    result = runner.invoke(main, args)
    assert result.exit_code == 0, result.output

    book.write_text("# Part Two\n" + _words("second", 100))
    for _ in range(2):
        result = runner.invoke(main, args + ["--append"])
        assert result.exit_code == 0, result.output
        assert "replacing" not in result.output

    with BookIndex(db_path=db) as idx:
        assert idx.count(source="s") == 2
        assert idx.search("first1", source="s")
        assert idx.search("second1", source="s")
    assert "0 new (2 total for source)" in result.output
