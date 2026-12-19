"""BM25 long-prompt fast path: equivalence with the per-occurrence reference loop."""

from __future__ import annotations

import math
import random
import re
from collections import Counter

from gptme_rag.lesson_matcher import (
    BM25_B,
    BM25_K1,
    _bm25_score,
    _build_bm25_index,
    score_lessons,
)


def _reference_bm25(query_terms: list[str], doc_terms: list[str], index: dict) -> float:
    """Pre-optimisation implementation: one contribution per query occurrence."""
    k1, b = BM25_K1, BM25_B
    N, avg_dl, df = index["N"], index["avg_dl"], index["df"]
    dl = len(doc_terms)
    if not dl or not query_terms:
        return 0.0
    tf: dict[str, int] = {}
    for term in doc_terms:
        tf[term] = tf.get(term, 0) + 1
    score = 0.0
    for term in query_terms:
        if term not in tf:
            continue
        df_t = df.get(term, 0)
        idf = math.log((N - df_t + 0.5) / (df_t + 0.5) + 1)
        score += idf * (tf[term] * (k1 + 1)) / (tf[term] + k1 * (1 - b + b * dl / max(avg_dl, 1)))
    return score


def _lessons(rng: random.Random, vocab: list[str], n: int) -> list[dict]:
    return [
        {
            "path": f"/l/{i}.md",
            "title": " ".join(rng.choices(vocab, k=3)),
            "description": " ".join(rng.choices(vocab, k=rng.randint(0, 20))),
            "keywords": [],
            "patterns": [],
        }
        for i in range(n)
    ]


def test_counter_query_equals_token_list() -> None:
    idx = _build_bm25_index([{"description": "git git push rebase", "title": "", "keywords": []}])
    q = ["git", "push", "git", "zzz"]
    assert _bm25_score(Counter(q), idx["corpus"][0], idx) == _bm25_score(q, idx["corpus"][0], idx)


def test_bm25_matches_reference_on_repetitive_long_prompts() -> None:
    rng = random.Random(0)
    vocab = [f"w{i}" for i in range(300)]
    for _ in range(200):
        lessons = _lessons(rng, vocab, rng.randint(1, 40))
        idx = _build_bm25_index(lessons)
        prompt = " ".join(rng.choices(vocab[:60], k=rng.randint(0, 3000)))
        q = re.findall(r"[a-z0-9]+", prompt)
        for doc in idx["corpus"]:
            ref = _reference_bm25(q, doc, idx)
            assert math.isclose(_bm25_score(q, doc, idx), ref, rel_tol=1e-12, abs_tol=1e-12)


def test_heavy_duplicates_and_oov() -> None:
    idx = _build_bm25_index([{"description": "alpha beta", "title": "", "keywords": []}] * 3)
    doc = idx["corpus"][0]
    assert _bm25_score(["zzz"] * 1000, doc, idx) == 0.0
    assert _bm25_score([], doc, idx) == 0.0
    one = _bm25_score(["alpha"], doc, idx)
    assert math.isclose(_bm25_score(["alpha"] * 500, doc, idx), 500 * one, rel_tol=1e-12)


def test_score_lessons_unchanged_ranking_long_prompt() -> None:
    rng = random.Random(1)
    vocab = [f"t{i}" for i in range(500)]
    lessons = _lessons(rng, vocab, 200)
    prompt = " ".join(rng.choices(vocab[:80], k=4000))  # ~20k chars
    idx = _build_bm25_index(lessons)
    q = re.findall(r"[a-z0-9]+", prompt)
    ref = [_reference_bm25(q, d, idx) for d in idx["corpus"]]
    order_ref = sorted(range(len(ref)), key=lambda j: (-ref[j], j))
    qc = Counter(q)
    fast = [_bm25_score(qc, d, idx) for d in idx["corpus"]]
    assert sorted(range(len(fast)), key=lambda j: (-fast[j], j)) == order_ref
    score_lessons(lessons, prompt)  # smoke: fast path in score_lessons runs
