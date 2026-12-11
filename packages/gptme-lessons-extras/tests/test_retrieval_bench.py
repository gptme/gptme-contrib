"""Tests for the $0 offline lesson retrieval benchmark."""

from __future__ import annotations

from pathlib import Path

from gptme_lessons_extras.retrieval_bench import (
    BENCHMARK_QUERIES,
    BenchQuery,
    evaluate_matcher,
)


def test_benchmark_queries_balanced_and_public() -> None:
    train = [q for q in BENCHMARK_QUERIES if q.split == "train"]
    val = [q for q in BENCHMARK_QUERIES if q.split == "val"]
    assert len(train) == 30
    assert len(val) == 30
    for split_rows in (train, val):
        assert sum(1 for q in split_rows if q.kind == "semantic") == 10
        assert sum(1 for q in split_rows if q.kind == "mixed") == 10
        assert sum(1 for q in split_rows if q.kind == "negative") == 10

    lessons_dir = Path(__file__).resolve().parents[3] / "lessons"
    stems = {p.stem for p in lessons_dir.rglob("*.md") if p.name != "README.md"}
    for q in BENCHMARK_QUERIES:
        if q.kind == "negative":
            assert q.expected == ()
        else:
            assert q.expected, f"{q.qid} missing expected lessons"
            for stem in q.expected:
                assert stem in stems, f"{q.qid} references unknown lesson {stem!r}"


def test_evaluate_matcher_perfect_and_false_injection() -> None:
    qs = (
        BenchQuery("p1", "train", "semantic", "q1", ("a",)),
        BenchQuery("n1", "train", "negative", "q2", ()),
    )
    m_perf, _ = evaluate_matcher(
        lambda p: ["a"] if p == "q1" else [], qs, split="train", k=3
    )
    assert m_perf.precision_at_k == 1.0
    assert m_perf.recall_at_k == 1.0
    assert m_perf.mrr == 1.0
    assert m_perf.false_injection_rate == 0.0
    assert m_perf.composite == 1.0

    m_fp, _ = evaluate_matcher(lambda _p: ["x"], qs, split="train", k=3)
    assert m_fp.precision_at_k == 0.0
    assert m_fp.recall_at_k == 0.0
    assert m_fp.false_injection_rate == 1.0
    assert m_fp.composite == 0.0
