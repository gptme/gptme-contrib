#!/usr/bin/env python3
"""Fast $0 offline benchmark for lesson/memory retrieval (P@k, R@k, MRR, F1, FIR).

Evaluates ``HybridLessonMatcher`` in BM25-only (``--mode bm25``) or semantic
hybrid (``--mode hybrid`` / ``--mode both``) mode on a real public lesson
corpus (``lessons/``) using 60 single-sentence train/val-split queries:
  - semantic positives: paraphrased prompts without exact keyword-trigger phrases
  - mixed positives: developer prompts combining task context with domain terms
  - hard negatives: off-topic prompts where injecting a lesson is a false positive

Supports full-corpus and ``--small-corpus N`` (e.g., 5–15 lessons) evaluation,
and reports both standard IR ``precision_at_k`` (``unique_hits / k``) and
``returned_precision`` (``unique_hits / len(preds)``) so over-injection on
positive prompts stays visible alongside negative ``false_injection_rate``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class BenchQuery:
    qid: str
    split: str  # "train" | "val"
    kind: str  # "semantic" | "mixed" | "negative"
    prompt: str
    expected: tuple[str, ...]  # lesson stems (empty for negatives)


# 60 public-safe benchmark queries grounded in gptme-contrib/lessons/
# Split evenly: 30 train (10 semantic, 10 mixed, 10 negative) +
# 30 val (10 semantic, 10 mixed, 10 negative).
BENCHMARK_QUERIES: tuple[BenchQuery, ...] = (
    # --- TRAIN: semantic positives (paraphrased, no literal keyword copying) ---
    BenchQuery(
        "tr-sem-01",
        "train",
        "semantic",
        "Should we profile and benchmark this endpoint before adding an LRU cache?",
        ("measure-before-optimize", "simplify-before-optimize"),
    ),
    BenchQuery(
        "tr-sem-02",
        "train",
        "semantic",
        "Another session is editing files in this checkout; how do I pull safely without losing their work?",
        ("shared-checkout-git-safety",),
    ),
    BenchQuery(
        "tr-sem-03",
        "train",
        "semantic",
        "We just created a brand new package inside the uv workspace and mypy cannot find it.",
        ("add-new-package-paths-to-mypy-", "uv-sync-all-packages-after-changes"),
    ),
    BenchQuery(
        "tr-sem-04",
        "train",
        "semantic",
        "How do I visually check my frontend CSS changes in Chrome before pushing the PR?",
        ("browser-verification",),
    ),
    BenchQuery(
        "tr-sem-05",
        "train",
        "semantic",
        "Our build takes ten minutes and gets killed by the shell command timeout.",
        ("tmux-long-running-processes",),
    ),
    BenchQuery(
        "tr-sem-06",
        "train",
        "semantic",
        "Can I prune old conversation logs and session trajectory jsonl files to save disk space?",
        ("trajectory-persistence",),
    ),
    BenchQuery(
        "tr-sem-07",
        "train",
        "semantic",
        "How should I structure conventional commit subject lines and scopes?",
        ("git-commit-format",),
    ),
    BenchQuery(
        "tr-sem-08",
        "train",
        "semantic",
        "Why did my fork pull request fail in GitHub Actions with missing API credentials?",
        ("fork-pr-secrets",),
    ),
    BenchQuery(
        "tr-sem-09",
        "train",
        "semantic",
        "I want to refactor a repetitive code pattern structurally across twenty python files using sg.",
        ("ast-grep-refactoring",),
    ),
    BenchQuery(
        "tr-sem-10",
        "train",
        "semantic",
        "My function has five levels of nested if/for blocks — how should I clean it up?",
        ("avoid-deep-nesting",),
    ),
    # --- TRAIN: mixed positives (realistic multi-sentence task prompts) ---
    BenchQuery(
        "tr-mix-01",
        "train",
        "mixed",
        "I added a new worktree from origin/master and now git push -u origin might push to master by mistake.",
        ("worktree-push-trap", "git-worktree-workflow"),
    ),
    BenchQuery(
        "tr-mix-02",
        "train",
        "mixed",
        "Let's address the reviewer comments on PR #42 and resolve review threads via gh-pr-review.",
        (
            "gh-pr-review-extension",
            "responding-to-code-review-feedback",
            "read-pr-reviews-comprehensively",
        ),
    ),
    BenchQuery(
        "tr-mix-03",
        "train",
        "mixed",
        "Before opening a new GitHub issue for this bug, let's check for duplicate issues first.",
        ("pre-issue-creation-checklist", "github-issue-engagement"),
    ),
    BenchQuery(
        "tr-mix-04",
        "train",
        "mixed",
        "I finished implementing the feature — let's run the session wrap up checklist and land the plane.",
        ("session-ending-protocol",),
    ),
    BenchQuery(
        "tr-mix-05",
        "train",
        "mixed",
        "We just pushed two new commits to fix review findings; let's trigger a fresh greptile review.",
        ("greptile-pr-reviews",),
    ),
    BenchQuery(
        "tr-mix-06",
        "train",
        "mixed",
        "I hit pytest ModuleNotFoundError when running tests for our new workspace package.",
        ("configure-pytest-pythonpath-fo", "uv-sync-all-packages-after-changes"),
    ),
    BenchQuery(
        "tr-mix-07",
        "train",
        "mixed",
        "My pull request shows merge conflicts and is commits behind master; should I rebase it?",
        ("when-to-rebase-prs",),
    ),
    BenchQuery(
        "tr-mix-08",
        "train",
        "mixed",
        "Wait, let's verify what we decided in a past session by checking the verbatim session log.",
        ("check-claims-against-session-log",),
    ),
    BenchQuery(
        "tr-mix-09",
        "train",
        "mixed",
        "Don't use bare except Exception over a 50-line block — keep try blocks short and focused.",
        ("avoid-long-try-blocks",),
    ),
    BenchQuery(
        "tr-mix-10",
        "train",
        "mixed",
        "I want to use Thompson sampling over work categories like code, triage, and infrastructure.",
        ("thompson-sampling-work-categories",),
    ),
    # --- TRAIN: hard negatives (off-topic coding prompts sharing common words) ---
    BenchQuery(
        "tr-neg-01",
        "train",
        "negative",
        "Write a Python function that computes the Fibonacci sequence using memoization.",
        (),
    ),
    BenchQuery(
        "tr-neg-02",
        "train",
        "negative",
        "Explain the difference between TCP and UDP socket buffering in Linux.",
        (),
    ),
    BenchQuery(
        "tr-neg-03",
        "train",
        "negative",
        "Convert this CSV file of monthly temperatures into a sorted JSON array.",
        (),
    ),
    BenchQuery(
        "tr-neg-04",
        "train",
        "negative",
        "How does SQLite WAL mode handle concurrent readers and a single writer?",
        (),
    ),
    BenchQuery(
        "tr-neg-05",
        "train",
        "negative",
        "Parse an ISO-8601 timestamp with timezone offset in Python 3.12 datetime.",
        (),
    ),
    BenchQuery(
        "tr-neg-06",
        "train",
        "negative",
        "What is the time complexity of heapsort compared to timsort on nearly sorted lists?",
        (),
    ),
    BenchQuery(
        "tr-neg-07",
        "train",
        "negative",
        "Write a regex to extract IPv4 addresses from an nginx access log line.",
        (),
    ),
    BenchQuery(
        "tr-neg-08",
        "train",
        "negative",
        "Center a div vertically and horizontally inside a CSS flexbox container.",
        (),
    ),
    BenchQuery(
        "tr-neg-09",
        "train",
        "negative",
        "Calculate the compound annual growth rate given start value, end value, and years.",
        (),
    ),
    BenchQuery(
        "tr-neg-10",
        "train",
        "negative",
        "Check if a binary tree is height-balanced in O(n) time without extra passes.",
        (),
    ),
    # --- VAL (HELD-OUT): semantic positives ---
    BenchQuery(
        "va-sem-01",
        "val",
        "semantic",
        "This markdown guide is 900 lines long and burns thousands of context tokens every session.",
        ("progressive-disclosure", "hierarchical-context-management"),
    ),
    BenchQuery(
        "va-sem-02",
        "val",
        "semantic",
        "Before modifying production DNS or force-pushing, what risks could go wrong?",
        ("pre-mortem-for-risky-actions",),
    ),
    BenchQuery(
        "va-sem-03",
        "val",
        "semantic",
        "Don't just say 'good to know, I'll remember that' — actually write it down to a file.",
        ("persist-before-noting",),
    ),
    BenchQuery(
        "va-sem-04",
        "val",
        "semantic",
        "How should I link file paths and line numbers nicely inside a GitHub comment?",
        ("github-comment-formatting",),
    ),
    BenchQuery(
        "va-sem-05",
        "val",
        "semantic",
        "Before reading the whole CLI source tree, check the command's --help flags first.",
        ("check-cli---help-before-readin",),
    ),
    BenchQuery(
        "va-sem-06",
        "val",
        "semantic",
        "I accidentally closed the pull request and want to recover it cleanly.",
        ("pr-recovery-after-accidental-closure",),
    ),
    BenchQuery(
        "va-sem-07",
        "val",
        "semantic",
        "How should an agent store API keys and secrets securely with GPG pass instead of plaintext?",
        ("agent-credential-management",),
    ),
    BenchQuery(
        "va-sem-08",
        "val",
        "semantic",
        "We should eliminate unnecessary complexity in the architecture before trying to speed it up.",
        ("simplify-before-optimize", "measure-before-optimize"),
    ),
    BenchQuery(
        "va-sem-09",
        "val",
        "semantic",
        "What does it mean when gh pr checks --watch exits with status 8?",
        ("gh-pr-checks-exit-code-8",),
    ),
    BenchQuery(
        "va-sem-10",
        "val",
        "semantic",
        "When sending messages between Bob and Alice, pick a channel the other agent actually reads.",
        ("inter-agent-communication",),
    ),
    # --- VAL (HELD-OUT): mixed positives ---
    BenchQuery(
        "va-mix-01",
        "val",
        "mixed",
        "Make sure we stage files with git add before running prek or git commit so nothing is missed.",
        ("stage-files-before-commit", "git-workflow"),
    ),
    BenchQuery(
        "va-mix-02",
        "val",
        "mixed",
        "Never combine private data access, untrusted content, and external communication in one session.",
        ("autonomous-operation-safety",),
    ),
    BenchQuery(
        "va-mix-03",
        "val",
        "mixed",
        "Always quote shell variables for a path with spaces so bash does not word-split it.",
        ("shell-path-quoting",),
    ),
    BenchQuery(
        "va-mix-04",
        "val",
        "mixed",
        "We sent wrong advice to another agent earlier — let's proactively retract and correct the message.",
        ("proactive-correction-in-agent-messages",),
    ),
    BenchQuery(
        "va-mix-05",
        "val",
        "mixed",
        "Let's create a clean feature branch from origin/master rather than local HEAD for this PR.",
        ("branch-from-master", "clean-pr-creation", "git-worktree-workflow"),
    ),
    BenchQuery(
        "va-mix-06",
        "val",
        "mixed",
        "Always respond in the original issue thread to close the communication loop after finishing.",
        ("github-issue-follow-through", "communication-loop-closure-patterns"),
    ),
    BenchQuery(
        "va-mix-07",
        "val",
        "mixed",
        "Let's manage tasks via Todoist MCP integration using mcp-cli.",
        ("todoist-mcp-integration",),
    ),
    BenchQuery(
        "va-mix-08",
        "val",
        "mixed",
        "Before landing a substantial change, run the pre-landing self-review checklist.",
        ("pre-landing-self-review",),
    ),
    BenchQuery(
        "va-mix-09",
        "val",
        "mixed",
        "We're completely blocked waiting for human review on the main task; let's pivot to unblocked work.",
        ("progress-despite-blockers", "autonomous-session-pivot-strategies"),
    ),
    BenchQuery(
        "va-mix-10",
        "val",
        "mixed",
        "We should use absolute paths when saving files or writing journal entries in the workspace.",
        ("absolute-paths-for-workspace-files",),
    ),
    # --- VAL (HELD-OUT): hard negatives ---
    BenchQuery(
        "va-neg-01",
        "val",
        "negative",
        "Implement an in-memory LRU cache in Python using collections.OrderedDict.",
        (),
    ),
    BenchQuery(
        "va-neg-02",
        "val",
        "negative",
        "Explain how B-tree indexes work in PostgreSQL for range queries.",
        (),
    ),
    BenchQuery(
        "va-neg-03",
        "val",
        "negative",
        "Write a bash one-liner to find the ten largest files in /var/log.",
        (),
    ),
    BenchQuery(
        "va-neg-04",
        "val",
        "negative",
        "How do I transpose a 2D matrix in NumPy without copying memory?",
        (),
    ),
    BenchQuery(
        "va-neg-05",
        "val",
        "negative",
        "Compare gzip, zstd, and lz4 compression ratios and decompression speeds.",
        (),
    ),
    BenchQuery(
        "va-neg-06",
        "val",
        "negative",
        "Write a TypeScript type guard function that narrows unknown to a User object.",
        (),
    ),
    BenchQuery(
        "va-neg-07",
        "val",
        "negative",
        "Explain why floating point 0.1 + 0.2 does not equal 0.3 in IEEE 754.",
        (),
    ),
    BenchQuery(
        "va-neg-08",
        "val",
        "negative",
        "How do systemd socket activation and ListenStream work for HTTP services?",
        (),
    ),
    BenchQuery(
        "va-neg-09",
        "val",
        "negative",
        "Generate a self-signed TLS certificate for localhost with openssl.",
        (),
    ),
    BenchQuery(
        "va-neg-10",
        "val",
        "negative",
        "What is the difference between a mutex, a semaphore, and a rwlock in Rust?",
        (),
    ),
)


@dataclass(frozen=True)
class RetrievalMetrics:
    split: str
    k: int
    n_pos: int
    n_sem: int
    n_mix: int
    n_neg: int
    precision_at_k: float
    returned_precision: float
    recall_at_k: float
    sem_recall_at_k: float
    mix_recall_at_k: float
    f1_at_k: float
    mrr: float
    false_injection_rate: float
    avg_neg_injected: float
    composite: float
    elapsed_ms: float


def evaluate_matcher(
    match_fn: Callable[[str], list[str]],
    queries: tuple[BenchQuery, ...] = BENCHMARK_QUERIES,
    *,
    split: str = "all",
    k: int = 3,
) -> tuple[RetrievalMetrics, list[dict[str, Any]]]:
    """Run ``match_fn(prompt) -> list[lesson_stem]`` on benchmark queries."""
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    selected = [q for q in queries if split == "all" or q.split == split]
    if not selected:
        raise ValueError(f"No queries matched split={split!r}")
    t0 = time.perf_counter()

    precisions: list[float] = []
    returned_precisions: list[float] = []
    recalls: list[float] = []
    sem_recalls: list[float] = []
    mix_recalls: list[float] = []
    rrs: list[float] = []
    neg_fp = 0
    neg_total_injected = 0
    n_neg = 0
    details: list[dict[str, Any]] = []

    for q in selected:
        raw_preds = match_fn(q.prompt)
        preds = raw_preds[:k]
        if q.kind == "negative":
            n_neg += 1
            if preds:
                neg_fp += 1
                neg_total_injected += len(preds)
            details.append(
                {"qid": q.qid, "kind": q.kind, "preds": preds, "fp": bool(preds)}
            )
            continue

        exp = set(q.expected)
        hits = [p for p in dict.fromkeys(preds) if p in exp]
        raw_hits = [p for p in dict.fromkeys(raw_preds) if p in exp]
        prec = len(hits) / k
        ret_prec = len(raw_hits) / len(raw_preds) if raw_preds else 0.0
        rec = len(hits) / len(exp) if exp else 0.0
        rr = 0.0
        for rank, p in enumerate(preds, 1):
            if p in exp:
                rr = 1.0 / rank
                break

        precisions.append(prec)
        returned_precisions.append(ret_prec)
        recalls.append(rec)
        if q.kind == "semantic":
            sem_recalls.append(rec)
        else:
            mix_recalls.append(rec)
        rrs.append(rr)
        details.append(
            {
                "qid": q.qid,
                "kind": q.kind,
                "expected": list(q.expected),
                "preds": preds,
                "p": round(prec, 3),
                "ret_p": round(ret_prec, 3),
                "r": round(rec, 3),
                "rr": round(rr, 3),
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    n_pos = len(recalls)
    p_at_k = sum(precisions) / max(n_pos, 1)
    ret_p = sum(returned_precisions) / max(n_pos, 1)
    r_at_k = sum(recalls) / max(n_pos, 1)
    sem_r = sum(sem_recalls) / max(len(sem_recalls), 1)
    mix_r = sum(mix_recalls) / max(len(mix_recalls), 1)
    f1 = (2 * p_at_k * r_at_k / (p_at_k + r_at_k)) if (p_at_k + r_at_k) > 0 else 0.0
    mrr = sum(rrs) / max(n_pos, 1)
    fir = (neg_fp / n_neg) if n_neg > 0 else 0.0
    avg_neg = (neg_total_injected / n_neg) if n_neg > 0 else 0.0
    if n_neg > 0 and n_pos > 0:
        composite = 0.40 * f1 + 0.30 * mrr + 0.30 * (1.0 - fir)
    elif n_pos > 0:
        composite = (0.40 * f1 + 0.30 * mrr) / 0.70
    else:
        composite = 1.0 - fir

    metrics = RetrievalMetrics(
        split=split,
        k=k,
        n_pos=n_pos,
        n_sem=len(sem_recalls),
        n_mix=len(mix_recalls),
        n_neg=n_neg,
        precision_at_k=round(p_at_k, 4),
        returned_precision=round(ret_p, 4),
        recall_at_k=round(r_at_k, 4),
        sem_recall_at_k=round(sem_r, 4),
        mix_recall_at_k=round(mix_r, 4),
        f1_at_k=round(f1, 4),
        mrr=round(mrr, 4),
        false_injection_rate=round(fir, 4),
        avg_neg_injected=round(avg_neg, 3),
        composite=round(composite, 4),
        elapsed_ms=round(elapsed_ms, 1),
    )
    return metrics, details


def load_gptme_lessons(lessons_dir: Path) -> list[Any]:
    if not lessons_dir.exists():
        raise FileNotFoundError(f"Lessons directory does not exist: {lessons_dir}")
    if not lessons_dir.is_dir():
        raise NotADirectoryError(f"Lessons path is not a directory: {lessons_dir}")

    paths = [p for p in sorted(lessons_dir.rglob("*.md")) if p.name != "README.md"]
    if not paths:
        raise ValueError(f"No lesson markdown files found in: {lessons_dir}")

    from gptme.lessons.parser import parse_lesson

    return [parse_lesson(p) for p in paths]


def build_small_corpus(
    lessons: list[Any], query: BenchQuery, corpus_size: int
) -> list[Any]:
    """Build a deterministic ``corpus_size``-lesson slice for ``query``.

    Includes every expected lesson for ``query`` that exists in ``lessons``,
    padded deterministically with non-expected lessons so small 3-15 lesson
    directories can be benchmarked reproducibly.
    """
    if corpus_size < 1:
        raise ValueError(f"corpus_size must be >= 1, got {corpus_size}")
    expected_set = set(query.expected)
    target = [les for les in lessons if les.path.stem in expected_set]
    if corpus_size < len(target):
        raise ValueError(
            f"corpus_size={corpus_size} is smaller than the {len(target)} expected "
            f"lessons for {query.qid}"
        )
    if len(lessons) <= corpus_size:
        return list(lessons)
    distractors = [les for les in lessons if les.path.stem not in expected_set]
    need = max(0, corpus_size - len(target))
    if not need or not distractors:
        return target
    # Rotate start offset deterministically by qid so queries see varied distractors
    offset = sum(ord(ch) for ch in query.qid) % len(distractors)
    rotated = distractors[offset:] + distractors[:offset]
    return target + rotated[:need]


def _build_matcher(mode: str) -> Any:
    from gptme.lessons.hybrid_matcher import HybridConfig, HybridLessonMatcher

    if mode == "bm25":
        matcher = HybridLessonMatcher(HybridConfig(enable_semantic=False))
        matcher.embedder = None  # force deterministic BM25+keyword path
        return matcher
    if mode == "hybrid":
        matcher = HybridLessonMatcher(HybridConfig(enable_semantic=True))
        if matcher.embedder is None:
            raise RuntimeError(
                "Hybrid mode requested but no embedder is available "
                "(install sentence-transformers or use --mode bm25)."
            )
        return matcher
    raise ValueError(f"Unsupported mode: {mode!r}")


def _format_summary(label: str, metrics: RetrievalMetrics) -> str:
    return (
        f"[{label} {metrics.split} k={metrics.k} {metrics.elapsed_ms:.0f}ms] "
        f"Composite={metrics.composite:.4f} | P@{metrics.k}={metrics.precision_at_k:.3f} "
        f"RetP={metrics.returned_precision:.3f} "
        f"R@{metrics.k}={metrics.recall_at_k:.3f} "
        f"(sem={metrics.sem_recall_at_k:.3f}, mix={metrics.mix_recall_at_k:.3f}) "
        f"F1={metrics.f1_at_k:.3f} MRR={metrics.mrr:.3f} FIR={metrics.false_injection_rate:.3f}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Fast $0 offline lesson retrieval benchmark"
    )
    ap.add_argument("--lessons-dir", type=Path, required=True)
    ap.add_argument("--gptme-src", type=Path, default=None)
    ap.add_argument("--split", choices=["train", "val", "all"], default="all")
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument(
        "--mode",
        choices=["bm25", "hybrid", "both"],
        default="bm25",
        help="Matcher path to evaluate (default: bm25)",
    )
    ap.add_argument(
        "--small-corpus",
        type=int,
        default=None,
        help="Optional per-query corpus size (e.g. 5 or 10) to test small lesson directories",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--misses",
        action="store_true",
        help="Print missed positives and false injections",
    )
    args = ap.parse_args(argv)
    if args.k < 1:
        ap.error(f"--k must be >= 1, got {args.k}")
    if args.small_corpus is not None and args.small_corpus < 1:
        ap.error(f"--small-corpus must be >= 1, got {args.small_corpus}")

    if args.gptme_src is not None:
        sys.path.insert(0, str(args.gptme_src))

    try:
        lessons = load_gptme_lessons(args.lessons_dir)
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        ap.error(str(exc))

    from gptme.lessons.matcher import MatchContext

    modes = ["bm25", "hybrid"] if args.mode == "both" else [args.mode]
    selected_queries = tuple(
        q for q in BENCHMARK_QUERIES if args.split == "all" or q.split == args.split
    )
    if args.small_corpus is not None:
        max_expected = max((len(q.expected) for q in selected_queries), default=0)
        if args.small_corpus < max_expected:
            ap.error(
                f"--small-corpus must be >= {max_expected} (max expected lessons in "
                f"split={args.split!r}), got {args.small_corpus}"
            )
    query_by_prompt = {q.prompt: q for q in selected_queries}
    results_by_mode: dict[str, tuple[RetrievalMetrics, list[dict[str, Any]]]] = {}

    for mode in modes:
        try:
            matcher = _build_matcher(mode)
        except RuntimeError as exc:
            ap.error(str(exc))

        def _make_match_fn(active_matcher: Any) -> Callable[[str], list[str]]:
            def match_fn(prompt: str) -> list[str]:
                corpus = (
                    build_small_corpus(
                        lessons, query_by_prompt[prompt], args.small_corpus
                    )
                    if args.small_corpus is not None and prompt in query_by_prompt
                    else lessons
                )
                res = active_matcher.match(corpus, MatchContext(message=prompt))
                return [r.lesson.path.stem for r in res]

            return match_fn

        results_by_mode[mode] = evaluate_matcher(
            _make_match_fn(matcher),
            queries=selected_queries,
            split=args.split,
            k=args.k,
        )

    if args.json:
        if len(modes) == 1:
            print(json.dumps(asdict(results_by_mode[modes[0]][0]), indent=2))
        else:
            print(
                json.dumps(
                    {m: asdict(pair[0]) for m, pair in results_by_mode.items()},
                    indent=2,
                )
            )
    else:
        for mode in modes:
            metrics, details = results_by_mode[mode]
            label = (
                f"{mode} N={args.small_corpus}"
                if args.small_corpus is not None
                else mode
            )
            print(_format_summary(label, metrics))
            if args.misses:
                for d in details:
                    if d["kind"] == "negative" and d["fp"]:
                        print(f"  FP  {d['qid']}: {d['preds']}")
                    elif d["kind"] != "negative" and d["r"] == 0.0:
                        print(
                            f"  MISS {d['qid']} ({d['kind']}): exp={d['expected']} got={d['preds']}"
                        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
