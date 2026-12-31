"""Searching with a whole prompt (``--prompt-env``) instead of typed keywords."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_wisdom import BookDocument, BookIndex
from gptme_wisdom.cli import main

DEADLOCK = (
    "A deadlock occurs when two threads each hold a lock and wait to acquire the "
    "lock held by the other. The cure is a global ordering on lock acquisition."
)


def _doc(content: str, section: str) -> BookDocument:
    return BookDocument(
        source="book",
        title="Book",
        chapter="",
        section=section,
        content=content,
        url="",
        license="CC0",
    )


@pytest.fixture(params=[0, 120], ids=["one-chunk", "book"])
def db(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    path = tmp_path / "wisdom.db"
    with BookIndex(db_path=path) as idx:
        idx.add(_doc(DEADLOCK, "Deadlock"))
        for i in range(request.param):
            # Everyday words are everywhere; a few chunks mention a stray one.
            stray = "The weather was fine." if i % 40 == 0 else ""
            idx.add(
                _doc(
                    f"In this part {i} we show the reader how to write a file. {stray}", f"Part {i}"
                )
            )
    return path


def _search(db: Path, prompt: str) -> str:
    result = CliRunner().invoke(
        main,
        ["--db", str(db), "search", "--context", "--prompt-env"],
        env={"GPTME_PROMPT_INITIAL": prompt},
    )
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize(
    "prompt",
    [
        "Why does my program deadlock when two threads acquire locks?",
        "Help me fix a deadlock between two threads",
        "explain deadlock",
        "explain deadlock: myLockMgr, load_cfg, src/vmtool.c",
        "Hi! "
        + "I have been looking at this for hours and hope you can help. " * 40
        + "Two threads deadlock: each wants to acquire a lock the other holds.",
    ],
)
def test_prompt_about_a_topic_finds_its_passage(db: Path, prompt: str) -> None:
    out = _search(db, prompt)
    # The first passage; the header repeats the prompt.
    assert "Deadlock**" not in out
    first = next(line for line in out.splitlines() if line.startswith("**["))
    assert first.endswith("Deadlock")


@pytest.mark.parametrize("db", [120], indirect=True)
def test_one_stray_word_does_not_pull_in_a_passage(db: Path) -> None:
    assert _search(db, "what's the weather in Lund tomorrow?").strip() == "(no matches)"


def test_source_and_limit_apply_to_prompts(tmp_path: Path) -> None:
    with BookIndex(db_path=tmp_path / "w.db") as idx:
        idx.add(_doc(DEADLOCK, "Deadlock"))
        idx.add(_doc(DEADLOCK + " Again.", "More"))
        assert len(idx.search_prompt("fix this deadlock", limit=1)) == 1
        assert idx.search_prompt("fix this deadlock", source="other") == []


@pytest.mark.parametrize("prompt", ["", "?!", "AND OR NOT", 'zzz "qqq* NEAR('])
def test_prompt_without_known_words_finds_nothing(tmp_path: Path, prompt: str) -> None:
    with BookIndex(db_path=tmp_path / "w.db") as idx:
        idx.add(_doc(DEADLOCK, "Deadlock"))
        assert idx.search_prompt(prompt) == []


def test_typed_query_still_needs_every_term(tmp_path: Path) -> None:
    with BookIndex(db_path=tmp_path / "w.db") as idx:
        idx.add(_doc(DEADLOCK, "Deadlock"))
        assert idx.search("deadlock threads")
        assert idx.search("deadlock giraffe") == []
