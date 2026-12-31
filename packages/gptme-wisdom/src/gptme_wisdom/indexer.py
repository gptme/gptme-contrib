"""SQLite FTS5 BM25 index for the reference-book wisdom layer."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Iterator

from .parsers import BookDocument

__all__ = ["BookIndex", "DEFAULT_DB_PATH"]

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "gptme" / "wisdom.db"


# FTS5 keyword operators; SQLite only treats them as syntax in uppercase.
_FTS_OPERATORS = frozenset({"AND", "OR", "NOT", "NEAR"})


# snake_case, camelCase, file.py, a/path: names from the user's code, which no
# book can be expected to contain.
_IDENTIFIER_RE = re.compile(r"[^\W_]_+[^\W_]|[a-z][A-Z]|[^\W_][./:][^\W_]")
# How much of a prompt's weight a chunk must hold to be about its topic. Set by
# comparing prompts on and off the topic of the curated books.
_MIN_PROMPT_SHARE = 0.4
# A long prompt holds more than one chunk can cover. This much, in units of the
# weight of a term found in a single chunk, is always enough.
_ENOUGH_WEIGHT = 1.5
# With fewer chunks than this, how rare a term is says little: accept any match.
_MIN_CHUNKS_TO_WEIGH = 50
_MAX_PROMPT_TERMS = 32


def _normalize_fts_query(query: str) -> str:
    """Turn free text into an FTS5 query of quoted terms, ANDed implicitly.

    Split the way the ``unicode61`` tokenizer splits (on anything that is not
    a letter or digit), so ``copy-on-write`` queries ``copy``/``on``/``write``
    like the indexed text, and punctuation such as ``,`` ``?`` ``'`` can never
    make the query a syntax error. Each term is double-quoted, so prompt text
    is never read as FTS5 syntax; uppercase keyword operators are dropped.
    """
    return " ".join(f'"{t}"' for t in _query_terms(query))


def _query_terms(query: str) -> list[str]:
    """Split like the ``unicode61`` tokenizer, without FTS5 keyword operators."""
    return [t for t in re.findall(r"[^\W_]+", query) if t not in _FTS_OPERATORS]


class BookIndex:
    """SQLite FTS5-based index for the reference-book wisdom layer.

    Uses a separate DB from session indexes so book relevance never
    contaminates session-memory scores. Ranking is pure BM25 — books are
    timeless, so recency decay does not apply.

    Can be used as a context manager (``with BookIndex() as idx:``).
    """

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def __enter__(self) -> "BookIndex":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                chapter TEXT NOT NULL DEFAULT '',
                section TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                license TEXT NOT NULL DEFAULT 'unknown',
                page INTEGER,
                content_hash TEXT NOT NULL UNIQUE
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
                title,
                chapter,
                section,
                content,
                content='',
                tokenize='porter unicode61'
            );
            """
        )
        self.conn.commit()

    def add(self, doc: BookDocument, *, commit: bool = True) -> bool:
        """Add one book chunk. Returns True if new, False if duplicate.

        Args:
            doc: The book document chunk to index.
            commit: If True, commit after insert. Set False for batch
                    insertion via add_many() to avoid per-chunk commits.
        """
        content_hash = hashlib.sha256(f"{doc.source}\x00{doc.content}".encode("utf-8")).hexdigest()
        try:
            cursor = self.conn.execute(
                """
                INSERT INTO books
                    (source, title, chapter, section, content, url, license, page,
                     content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.source,
                    doc.title,
                    doc.chapter,
                    doc.section,
                    doc.content,
                    doc.url,
                    doc.license,
                    doc.page,
                    content_hash,
                ),
            )
            row_id = cursor.lastrowid
            self.conn.execute(
                """
                INSERT INTO books_fts (rowid, title, chapter, section, content)
                VALUES (?, ?, ?, ?, ?)
                """,
                (row_id, doc.title, doc.chapter, doc.section, doc.content),
            )
            if commit:
                self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            if commit:
                self.conn.commit()
            return False

    def add_many(self, docs: Iterator[BookDocument]) -> int:
        """Add many book chunks. Returns count of newly-inserted chunks.

        Batches all inserts into a single commit for performance —
        avoids per-chunk WAL sync overhead for bulk ingestion.
        """
        count = 0
        for doc in docs:
            if self.add(doc, commit=False):
                count += 1
        self.conn.commit()
        return count

    def search(
        self,
        query: str,
        *,
        source: str | None = None,
        limit: int = 5,
    ) -> list[dict]:
        """Search book chunks via FTS5 BM25. Returns dicts ordered by relevance.

        Every term must occur in a chunk. For free-form text use
        :meth:`search_prompt`.
        """
        return self._match(_normalize_fts_query(query), source=source, limit=limit)

    def search_prompt(
        self,
        prompt: str,
        *,
        source: str | None = None,
        limit: int = 5,
    ) -> list[dict]:
        """Find chunks about the topic of a free-form prompt.

        A prompt is mostly words that say nothing about its topic, and no chunk
        holds all of them. So any term can match and BM25 ranks the result. To
        keep a stray word in an unrelated prompt from pulling in a passage, a
        chunk must hold a good part of the prompt's weight, where a term weighs
        more the rarer it is in this index. An unknown word ("Lund") counts too,
        as a sign of another topic. The user's own identifiers do not.
        """
        identifiers = {
            t.lower()
            for word in prompt.split()
            if _IDENTIFIER_RE.search(word)
            for t in _query_terms(word)
        }
        total = self.count()
        weights: dict[str, float] = {}
        chunks_with: dict[str, list[int]] = {}
        for term in dict.fromkeys(t.lower() for t in _query_terms(prompt)):
            chunks = [
                row[0]
                for row in self.conn.execute(
                    "SELECT rowid FROM books_fts WHERE books_fts MATCH ?", (f'"{term}"',)
                )
            ]
            if not chunks and term in identifiers:
                continue
            weights[term] = (
                math.log(1 + total / (len(chunks) + 0.5)) if len(chunks) < total / 2 else 0.0
            )
            if chunks:
                chunks_with[term] = chunks
        if not chunks_with:
            return []

        # The rarest terms decide; the cap bounds the query for long prompts.
        terms = sorted(chunks_with, key=lambda t: -weights[t])[:_MAX_PROMPT_TERMS]
        match = " OR ".join(f'"{t}"' for t in terms)
        if total < _MIN_CHUNKS_TO_WEIGH:
            return self._match(match, source=source, limit=limit)

        needed = min(
            _MIN_PROMPT_SHARE * sum(weights.values()),
            _ENOUGH_WEIGHT * math.log(total),
        )
        covered: defaultdict[int, float] = defaultdict(float)
        for term in terms:
            for chunk in chunks_with[term]:
                covered[chunk] += weights[term]
        ranked = self._match(match, source=source, limit=len(covered))
        return [r for r in ranked if covered[r["id"]] >= needed > 0][:limit]

    def _match(self, match: str, *, source: str | None, limit: int) -> list[dict]:
        """Run an FTS5 expression. An empty one matches nothing."""
        if not match:
            return []
        conditions = []
        params: list = []
        if source:
            conditions.append("b.source = ?")
            params.append(source)
        where_clause = ("AND " + " AND ".join(conditions)) if conditions else ""

        sql = f"""
            SELECT b.id, b.source, b.title, b.chapter, b.section, b.content,
                   b.url, b.license, b.page, rank
            FROM books_fts fts
            JOIN books b ON b.id = fts.rowid
            WHERE books_fts MATCH ?
            {where_clause}
            ORDER BY rank
            LIMIT ?
        """
        rows = self.conn.execute(sql, [match, *params, limit]).fetchall()

        results = []
        for row in rows:
            fts_rank = row["rank"]
            relevance = min(1.0, -fts_rank / 15.0) if fts_rank < 0 else 0.0
            results.append(
                {
                    "id": row["id"],
                    "source": row["source"],
                    "title": row["title"],
                    "chapter": row["chapter"],
                    "section": row["section"],
                    "content": row["content"],
                    "url": row["url"],
                    "license": row["license"],
                    "page": row["page"],
                    "score": relevance,
                }
            )
        return results

    def count(self, source: str | None = None) -> int:
        """Return total chunk count, optionally filtered by source slug."""
        if source:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM books WHERE source = ?", (source,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM books").fetchone()
        return row[0] if row else 0

    def sources(self) -> list[dict]:
        """Return indexed sources with chunk counts."""
        rows = self.conn.execute(
            """
            SELECT source, title, url, license, COUNT(*) as chunks
            FROM books
            GROUP BY source
            ORDER BY source
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def replace_source(self, source: str, docs: Iterator[BookDocument]) -> tuple[int, int]:
        """Replace all chunks for ``source`` with ``docs`` in one transaction.

        Re-ingesting after a parser change must not keep stale chapter/section
        labels (dedup hashes only source and content) or leave old chunks next
        to re-chunked ones. Returns (removed, added). Pending batch writes on
        this connection share the replacement's commit or rollback.
        """
        # Lock before reading old rows so competing replacements serialize.
        # Pending batch DML already holds the writer lock; reuse its transaction.
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:  # roll back deletion and partial inserts on failure
            removed = self.remove_source(source, commit=False)
            added = self.add_many(docs)
        return removed, added

    def remove_source(self, source: str, *, commit: bool = True) -> int:
        """Remove all chunks for a source slug. Returns count removed."""
        rows = self.conn.execute(
            "SELECT id, title, chapter, section, content FROM books WHERE source = ?",
            (source,),
        ).fetchall()
        if not rows:
            return 0
        # FTS5 contentless tables require the special 'delete' command (can't DELETE directly).
        for row in rows:
            self.conn.execute(
                "INSERT INTO books_fts(books_fts, rowid, title, chapter, section, content) "
                "VALUES ('delete', ?, ?, ?, ?, ?)",
                (row["id"], row["title"], row["chapter"], row["section"], row["content"]),
            )
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" * len(ids))
        self.conn.execute(f"DELETE FROM books WHERE id IN ({placeholders})", ids)
        if commit:
            self.conn.commit()
        return len(rows)
