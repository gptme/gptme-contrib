import sqlite3

import pytest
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


def test_failed_replacement_is_rolled_back_before_later_commit(tmp_path):
    db = tmp_path / "w.db"

    def broken_docs():
        yield _doc("s", "partial", _words("partial", 60))
        raise OSError("input failed")

    with BookIndex(db_path=db) as idx:
        idx.add(_doc("s", "original", _words("original", 60)))
        with pytest.raises(OSError, match="input failed"):
            idx.replace_source("s", broken_docs())
        idx.add(_doc("other", "keep", _words("other", 60)))

    with BookIndex(db_path=db) as idx:
        assert idx.count(source="s") == 1
        assert idx.search("original1", source="s")
        assert not idx.search("partial1", source="s")
        assert idx.count(source="other") == 1


def test_replacement_locks_before_reading_existing_chunks(tmp_path, monkeypatch):
    db = tmp_path / "w.db"
    with BookIndex(db_path=db) as first, BookIndex(db_path=db) as second:
        first.add(_doc("s", "original", _words("original", 60)))
        second.conn.execute("PRAGMA busy_timeout=1")
        remove_source = first.remove_source

        def competing_replacement(source, *, commit=True):
            # Called before remove_source's SELECT: a competing writer must
            # already be excluded, rather than both reading the same old IDs.
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                second.replace_source("s", iter([_doc("s", "second", _words("second", 60))]))
            return remove_source(source, commit=commit)

        monkeypatch.setattr(first, "remove_source", competing_replacement)
        first.replace_source("s", iter([_doc("s", "first", _words("first", 60))]))
        assert second.replace_source("s", iter([_doc("s", "second", _words("second", 60))])) == (
            1,
            1,
        )
        assert first.count(source="s") == 1
        assert first.search("second1", source="s")
        assert not first.search("first1", source="s")


def test_replace_source_after_duplicate_add(tmp_path):
    with BookIndex(db_path=tmp_path / "w.db") as idx:
        original = _doc("s", "old", _words("original", 60))
        assert idx.add(original)
        assert not idx.add(original)
        assert idx.replace_source("s", iter([_doc("s", "new", original.content)])) == (1, 1)
        assert [hit["chapter"] for hit in idx.search("original1", source="s")] == ["new"]


@pytest.mark.parametrize("pending", ["add", "duplicate", "failed_batch"])
@pytest.mark.parametrize("fails", [False, True])
def test_replace_source_with_pending_batch(tmp_path, pending, fails):
    db = tmp_path / "w.db"

    def broken_docs(doc):
        yield doc
        raise OSError("input failed")

    with BookIndex(db_path=db) as idx:
        original = _doc("s", "old", _words("original", 60))
        other = _doc("other", "keep", _words("other", 60))
        idx.add(original)
        if pending == "failed_batch":
            with pytest.raises(OSError, match="input failed"):
                idx.add_many(broken_docs(other))
        else:
            idx.add(other, commit=False)
            if pending == "duplicate":
                assert not idx.add(original, commit=False)
        assert idx.conn.in_transaction

        replacement = _doc("s", "new", _words("replacement", 60))
        if fails:
            with pytest.raises(OSError, match="input failed"):
                idx.replace_source("s", broken_docs(replacement))
        else:
            assert idx.replace_source("s", iter([replacement])) == (1, 1)
        assert not idx.conn.in_transaction

    with BookIndex(db_path=db) as idx:
        assert idx.count(source="s") == 1
        assert bool(idx.search("original1", source="s")) == fails
        assert bool(idx.search("replacement1", source="s")) == (not fails)
        # Replacement shares the pending transaction: commit it on success,
        # roll it back with the replacement if the input iterator fails.
        assert idx.count(source="other") == (0 if fails else 1)
        assert bool(idx.search("other1", source="other")) == (not fails)
