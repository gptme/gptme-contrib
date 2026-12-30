"""Regression tests for lesson_matcher keyword fast path and regex LRU cache."""

from __future__ import annotations

import re

try:
    import re._parser as re_parser
except ImportError:  # Python 3.10: re is a module, not a package
    import sre_parse as re_parser

import pytest

from gptme_rag import lesson_matcher as lm


def _reference_match_keyword(keyword: str, text: str) -> bool:
    stripped = keyword.strip()
    if not stripped or not stripped.strip("*"):
        return False
    escaped = r"\w*".join(re.escape(p) for p in stripped.split("*"))
    return bool(re.compile(escaped, re.IGNORECASE).search(text))


def test_ascii_literal_keywords_skip_regex_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Literal ASCII keywords must not invoke re.compile on ASCII or Unicode text."""
    compiles = 0
    real_parse = re_parser.parse

    def counting_parse(*args: object, **kwargs: object) -> object:
        nonlocal compiles
        compiles += 1
        return real_parse(*args, **kwargs)

    re.purge()
    if hasattr(lm, "_keyword_to_regex_cached"):
        lm._keyword_to_regex_cached.cache_clear()
    monkeypatch.setattr(re_parser, "parse", counting_parse)

    keywords = [f"literal_kw_{i:04d}" for i in range(600)]
    for text in (
        "plain ascii literal_kw_0042 text",
        "unicode \u2014 \u00e5\u00e4\u00f6 literal_kw_0042",
    ):
        hits = [kw for kw in keywords if lm.match_keyword(kw, text)]
        assert hits == ["literal_kw_0042"]

    assert compiles == 0
    assert lm._keyword_to_regex_cached.cache_info().currsize == 0


def test_wildcard_keywords_do_not_thrash_re_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cyclic scans over >512 wildcard keywords must hit the dedicated LRU cache."""
    compiles = 0
    real_parse = re_parser.parse

    def counting_parse(*args: object, **kwargs: object) -> object:
        nonlocal compiles
        compiles += 1
        return real_parse(*args, **kwargs)

    re.purge()
    if hasattr(lm, "_keyword_to_regex_cached"):
        lm._keyword_to_regex_cached.cache_clear()
    monkeypatch.setattr(re_parser, "parse", counting_parse)

    keywords = [f"wild_{i:04d}*term" for i in range(600)]
    text = "running wild_0042_extra_term now"

    # First pass compiles all 600 unique wildcard patterns.
    hits_first = [kw for kw in keywords if lm.match_keyword(kw, text)]
    assert hits_first == ["wild_0042*term"]
    assert compiles == 600

    # Second pass must reuse the dedicated LRU (0 recompiles, unlike stdlib re._cache=512).
    hits_second = [kw for kw in keywords if lm.match_keyword(kw, text)]
    assert hits_second == ["wild_0042*term"]
    assert compiles == 600


def test_keyword_to_regex_caches_case_variants() -> None:
    if hasattr(lm, "_keyword_to_regex_cached"):
        lm._keyword_to_regex_cached.cache_clear()
    p1 = lm.keyword_to_regex("Git*")
    p2 = lm.keyword_to_regex("  git*  ")
    p3 = lm.keyword_to_regex("GIT*")
    assert p1 is not None
    assert p1 is p2 is p3


@pytest.mark.parametrize(
    ("keyword", "text"),
    [
        # Special Unicode IGNORECASE pairs with ASCII letters
        ("i", "\u0130"),  # Latin capital I with dot above
        ("i", "\u0131"),  # Latin small dotless i
        ("s", "\u017f"),  # Latin small long s
        ("k", "\u212a"),  # Kelvin sign
        ("I", "\u0130"),
        ("K", "\u212a"),
        ("kelvin", "\u212aelvin"),
        ("ss", "\u00df"),  # German sharp s must NOT match "ss" under re.IGNORECASE
        ("fi", "\ufb01"),  # ligature fi must NOT match "fi" under re.IGNORECASE
        # Mixed-case un-lowercased text
        ("Git", "GitHub"),
        ("merge conflict", "MERGE CONFLICT \u2014 \u00e5\u00e4\u00f6"),
        # Non-ASCII keywords preserve re.IGNORECASE semantics
        ("\u0130", "i"),
        ("\u0130", "I"),
        ("caf\u00e9", "CAF\u00c9"),
        ("stra\u00dfe", "STRASSE"),
        ("\u03c3", "\u03c2"),  # Greek sigma / final sigma
        # Wildcards and degenerate inputs
        ("git*", "GitHub"),
        ("caf\u00e9*", "CAF\u00c9_latte"),
        ("*", "anything"),
        ("**", "anything"),
        ("   ", "anything"),
        ("", "anything"),
    ],
)
def test_match_keyword_parity_with_regex(keyword: str, text: str) -> None:
    assert lm.match_keyword(keyword, text) == _reference_match_keyword(keyword, text)


@pytest.mark.parametrize(
    ("keyword", "text", "expected"),
    [
        ("kill", "use the skill", False),
        ("kill", "use the skill to kill it", True),
        ("kill*", "use the skill", False),
        ("*kill", "use the skill", True),
        ("script", "two scripts", True),
        ("error", "my_error", True),
        ("2 files", "12 files", False),
        ("a*c", "xabc", False),
        ("*a*c", "xabc", True),
        (".py", "main.py", True),
        ("tat", "\u00e9tat", False),
        # Scripts without spaces between words match anywhere
        ("\u9519\u8bef", "\u51fa\u73b0\u9519\u8bef", True),
        ("gptme", "\u4f7f\u7528gptme", True),
    ],
)
def test_keyword_matches_at_word_start(keyword: str, text: str, expected: bool) -> None:
    assert lm.match_keyword(keyword, text) is expected


def test_word_start_agrees_for_every_preceding_character() -> None:
    """The substring path and the regex path see the same word starts."""
    pattern = lm.keyword_to_regex("err")
    assert pattern is not None
    differing = [
        hex(code)
        for code in range(0x110000)
        if lm._find_word_start("err", lm._ascii_folded(chr(code) + "err"))
        is not bool(pattern.search(chr(code) + "err"))
    ]
    assert differing == []
