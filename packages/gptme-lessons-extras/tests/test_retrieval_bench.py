"""Tests for the $0 offline lesson retrieval benchmark."""

from __future__ import annotations

from pathlib import Path

import pytest
from gptme_lessons_extras.retrieval_bench import (
    BENCHMARK_QUERIES,
    BenchQuery,
    build_small_corpus,
    evaluate_matcher,
    load_gptme_lessons,
    main,
)

# Standalone copies (sdist, or the package alone) lack the gptme-contrib files read below.
needs_contrib_checkout = pytest.mark.skipif(
    Path(__file__).resolve().parents[2].name != "packages",
    reason="needs a gptme-contrib checkout",
)


@needs_contrib_checkout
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
    # Standard P@k divides by k (not len(preds)): 1 hit with k=1 is 1.0, with k=3 is 1/3
    m_perf_k1, _ = evaluate_matcher(
        lambda p: ["a"] if p == "q1" else [], qs, split="train", k=1
    )
    assert m_perf_k1.precision_at_k == 1.0
    assert m_perf_k1.recall_at_k == 1.0
    assert m_perf_k1.mrr == 1.0
    assert m_perf_k1.false_injection_rate == 0.0
    assert m_perf_k1.composite == 1.0

    m_single_k3, _ = evaluate_matcher(
        lambda p: ["a"] if p == "q1" else [], qs, split="train", k=3
    )
    assert m_single_k3.precision_at_k == pytest.approx(1 / 3, abs=1e-4)
    assert m_single_k3.returned_precision == 1.0
    assert m_single_k3.recall_at_k == 1.0
    assert m_single_k3.f1_at_k == pytest.approx(0.5, abs=1e-4)
    assert m_single_k3.mrr == 1.0
    assert m_single_k3.false_injection_rate == 0.0

    # Over-injection on a positive query keeps P@3=1/3 but drops returned_precision to 1/3
    m_noisy_k3, _ = evaluate_matcher(
        lambda p: ["a", "x", "y"] if p == "q1" else [], qs, split="train", k=3
    )
    assert m_noisy_k3.precision_at_k == pytest.approx(1 / 3, abs=1e-4)
    assert m_noisy_k3.returned_precision == pytest.approx(1 / 3, abs=1e-4)

    # Duplicate non-relevant predictions must not inflate MRR or returned_precision
    m_dup_k3, _ = evaluate_matcher(
        lambda p: ["x", "x", "a"] if p == "q1" else [], qs, split="train", k=3
    )
    assert m_dup_k3.mrr == pytest.approx(1 / 3, abs=1e-4)
    assert m_dup_k3.returned_precision == pytest.approx(1 / 3, abs=1e-4)

    # Excess injections past k still lower returned_precision even when P@1=1.0
    m_over_k1, _ = evaluate_matcher(
        lambda p: ["a", "x", "y"] if p == "q1" else [], qs, split="train", k=1
    )
    assert m_over_k1.precision_at_k == 1.0
    assert m_over_k1.returned_precision == pytest.approx(1 / 3, abs=1e-4)

    qs_three = (
        BenchQuery("p1", "train", "semantic", "q1", ("a", "b", "c")),
        BenchQuery("n1", "train", "negative", "q2", ()),
    )
    m_full_k3, _ = evaluate_matcher(
        lambda p: ["a", "b", "c"] if p == "q1" else [], qs_three, split="train", k=3
    )
    assert m_full_k3.precision_at_k == 1.0
    assert m_full_k3.recall_at_k == 1.0
    assert m_full_k3.composite == 1.0

    m_fp, _ = evaluate_matcher(lambda _p: ["x"], qs, split="train", k=3)
    assert m_fp.precision_at_k == 0.0
    assert m_fp.recall_at_k == 0.0
    assert m_fp.false_injection_rate == 1.0
    assert m_fp.composite == 0.0


def test_evaluate_matcher_validation_and_no_negatives() -> None:
    pos_only = (BenchQuery("p1", "train", "semantic", "q1", ("a",)),)
    with pytest.raises(ValueError, match="k must be >= 1"):
        evaluate_matcher(lambda _p: ["a"], pos_only, split="train", k=0)
    with pytest.raises(ValueError, match="k must be >= 1"):
        evaluate_matcher(lambda _p: ["a"], pos_only, split="train", k=-1)
    with pytest.raises(ValueError, match="No queries matched"):
        evaluate_matcher(lambda _p: ["a"], pos_only, split="validation", k=3)

    # Without negative queries, zero-match composite must be 0.0 (no free +0.30 from FIR=0)
    m_miss, _ = evaluate_matcher(lambda _p: [], pos_only, split="train", k=3)
    assert m_miss.composite == 0.0
    m_hit, _ = evaluate_matcher(lambda _p: ["a"], pos_only, split="train", k=1)
    assert m_hit.composite == 1.0


def test_load_gptme_lessons_and_cli_reject_invalid_lessons_dir(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError, match="does not exist"):
        load_gptme_lessons(missing)

    not_a_dir = tmp_path / "file.md"
    not_a_dir.write_text("# not a dir\n", encoding="utf-8")
    with pytest.raises(NotADirectoryError, match="not a directory"):
        load_gptme_lessons(not_a_dir)

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    (empty_dir / "README.md").write_text("# readme only\n", encoding="utf-8")
    with pytest.raises(ValueError, match="No lesson markdown files found"):
        load_gptme_lessons(empty_dir)

    with pytest.raises(SystemExit) as exc_info:
        main(["--lessons-dir", str(missing)])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_empty:
        main(["--lessons-dir", str(empty_dir)])
    assert exc_empty.value.code == 2

    with pytest.raises(SystemExit) as exc_sc:
        main(["--lessons-dir", str(empty_dir), "--small-corpus", "0"])
    assert exc_sc.value.code == 2


def test_build_small_corpus_deterministic_and_includes_expected() -> None:
    class _FakeLesson:
        def __init__(self, stem: str) -> None:
            self.path = Path(f"{stem}.md")

    lessons = [_FakeLesson(f"les-{i}") for i in range(20)]
    q = BenchQuery("tr-sem-01", "train", "semantic", "prompt", ("les-2", "les-17"))

    sub1 = build_small_corpus(lessons, q, corpus_size=5)
    sub2 = build_small_corpus(lessons, q, corpus_size=5)
    assert len(sub1) == 5
    assert [les.path.stem for les in sub1] == [les.path.stem for les in sub2]
    assert {"les-2", "les-17"}.issubset({les.path.stem for les in sub1})

    with pytest.raises(ValueError, match="corpus_size must be >= 1"):
        build_small_corpus(lessons, q, corpus_size=0)
    with pytest.raises(ValueError, match="smaller than the 2 expected"):
        build_small_corpus(lessons, q, corpus_size=1)


def test_cli_modes_json_and_missing_embedder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    import gptme_lessons_extras.retrieval_bench as rb

    class _FakeLesson:
        def __init__(self, stem: str) -> None:
            self.path = Path(f"{stem}.md")

    class _FakeResult:
        def __init__(self, stem: str) -> None:
            self.lesson = _FakeLesson(stem)

    class _FakeMatcher:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def match(self, lessons: list[object], _ctx: object) -> list[_FakeResult]:
            # Return first expected-like lesson stem for bm25, empty for hybrid
            if self.mode == "bm25":
                return [_FakeResult("measure-before-optimize")]
            return []

    lessons_dir = tmp_path / "lessons"
    lessons_dir.mkdir()
    (lessons_dir / "measure-before-optimize.md").write_text(
        "# dummy\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        rb,
        "load_gptme_lessons",
        lambda _d: [
            _FakeLesson("measure-before-optimize"),
            _FakeLesson("other-1"),
            _FakeLesson("other-2"),
        ],
    )
    monkeypatch.setattr(rb, "_build_matcher", lambda mode: _FakeMatcher(mode))

    # --mode bm25 single JSON object
    rc = main(
        [
            "--lessons-dir",
            str(lessons_dir),
            "--split",
            "train",
            "--mode",
            "bm25",
            "--json",
        ]
    )
    assert rc == 0
    single_out = json.loads(capsys.readouterr().out)
    assert single_out["split"] == "train"
    assert "returned_precision" in single_out

    # --mode both returns keyed JSON dict with both modes
    rc_both = main(
        [
            "--lessons-dir",
            str(lessons_dir),
            "--split",
            "train",
            "--mode",
            "both",
            "--json",
        ]
    )
    assert rc_both == 0
    both_out = json.loads(capsys.readouterr().out)
    assert set(both_out.keys()) == {"bm25", "hybrid"}
    assert both_out["bm25"]["mrr"] >= both_out["hybrid"]["mrr"]

    # --small-corpus smaller than max expected in split exits 2
    with pytest.raises(SystemExit) as exc_small:
        main(
            [
                "--lessons-dir",
                str(lessons_dir),
                "--split",
                "train",
                "--small-corpus",
                "2",
            ]
        )
    assert exc_small.value.code == 2

    # Missing embedder in hybrid mode exits 2 cleanly
    def _no_embedder(mode: str) -> object:
        if mode == "hybrid":
            raise RuntimeError("no embedder available")
        return _FakeMatcher(mode)

    monkeypatch.setattr(rb, "_build_matcher", _no_embedder)
    with pytest.raises(SystemExit) as exc_emb:
        main(
            ["--lessons-dir", str(lessons_dir), "--split", "train", "--mode", "hybrid"]
        )
    assert exc_emb.value.code == 2
