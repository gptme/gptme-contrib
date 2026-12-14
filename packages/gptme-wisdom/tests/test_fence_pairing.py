import random
import time

from gptme_wisdom.parsers import (
    _closed_fences,
    _decorative_tilde,
    _fence_closes,
    _fence_open,
)


def _reference(lines):
    """The previous quadratic pairing, kept as an oracle."""
    runs = [(i, run) for i, raw in enumerate(lines) if (run := _fence_open(raw))]
    fences, pos = {}, 0
    decorative_closes = set()
    while pos < len(runs):
        if pos in decorative_closes:
            pos += 1
            continue
        start, run = runs[pos]
        close = next(
            (p for p in range(pos + 1, len(runs)) if _fence_closes(lines[runs[p][0]], run)),
            None,
        )
        if close is None:
            pos += 1
            continue
        if _decorative_tilde(lines, start, run) and _decorative_tilde(
            lines, runs[close][0], runs[close][1]
        ):
            decorative_closes.add(close)
            pos += 1
            continue
        fences[start] = runs[close][0]
        pos = close + 1
    return fences


def test_blank_first_code_line_keeps_its_original_close():
    lines = ["", "~~~", "", "x = 1", "~~~", "# Chapter 3", "body", "~~~"]
    assert _closed_fences(lines) == {1: 4}


def test_pairing_matches_reference_on_random_input():
    rng = random.Random(0)
    pieces = [
        "```",
        "````",
        "~~~",
        "~~~~~",
        "```py",
        "~~~ x",
        "``` `x`",
        "text",
        "    ```",
        "```  ",
        "",
    ]
    for _ in range(500):
        lines = [rng.choice(pieces) for _ in range(rng.randint(0, 30))]
        assert _closed_fences(lines) == _reference(lines), lines


def test_many_unclosed_openers_parse_quickly():
    lines = ["```py"] * 20000
    start = time.perf_counter()
    assert _closed_fences(lines) == {}
    assert time.perf_counter() - start < 2


def test_one_long_fence_among_many_short_openers_parses_quickly():
    # Tree setup must cost O(size) once per fence character, not once per run.
    lines = ["`" * 1_000_000] + ["```py"] * 20_000
    start = time.perf_counter()
    assert _closed_fences(lines) == {}
    assert time.perf_counter() - start < 2
