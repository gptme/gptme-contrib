"""Tests for lesson discovery recommendation scoring."""

import json
import os
import time
from pathlib import Path

import pytest
from gptme_lessons_extras.discovery import LessonDiscovery

LESSON_TEMPLATE = """---
match:
  keywords: [shell]
---
# {title}

## Rule
Use the shell.

## Pattern
Run the command.
"""


def _write_lesson(path: Path, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(LESSON_TEMPLATE.format(title=title), encoding="utf-8")


def test_load_metrics_supports_current_network_format(tmp_path: Path) -> None:
    """Discovery should load the metrics key written by the aggregator."""
    history_dir = tmp_path / ".lessons-history"
    metrics_dir = history_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    expected = {
        "demo": {
            "success_rate": 0.9,
            "adoption_count": 3,
            "last_updated": "2026-05-17T00:00:00+00:00",
        }
    }
    (metrics_dir / "network_metrics.json").write_text(
        json.dumps(
            {
                "timestamp": "2026-05-17T00:00:00+00:00",
                "lesson_count": 1,
                "metrics": expected,
            }
        )
    )

    discovery = LessonDiscovery(history_dir=history_dir)

    assert discovery.load_metrics() == expected


def test_recommend_uses_loaded_metrics_scores(tmp_path: Path) -> None:
    """Success and adoption scores should reflect the current metrics format."""
    lessons_dir = tmp_path / "lessons" / "tools"
    strong = lessons_dir / "strong.md"
    weak = lessons_dir / "weak.md"
    _write_lesson(strong, "Strong")
    _write_lesson(weak, "Weak")

    shared_time = time.time() - 30 * 24 * 3600
    os.utime(strong, (shared_time, shared_time))
    os.utime(weak, (shared_time, shared_time))

    history_dir = tmp_path / ".lessons-history"
    metrics_dir = history_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    (metrics_dir / "network_metrics.json").write_text(
        json.dumps(
            {
                "timestamp": "2026-05-17T00:00:00+00:00",
                "lesson_count": 2,
                "metrics": {
                    "strong": {
                        "success_rate": 1.0,
                        "adoption_count": 5,
                        "last_updated": "2026-05-01T00:00:00+00:00",
                    },
                    "weak": {
                        "success_rate": 0.0,
                        "adoption_count": 0,
                        "last_updated": "2026-05-01T00:00:00+00:00",
                    },
                },
            }
        )
    )

    discovery = LessonDiscovery(
        lessons_dir=tmp_path / "lessons", history_dir=history_dir
    )

    recommendations = discovery.recommend(keywords=["shell"], top_k=2)

    assert [rec.lesson_id for rec in recommendations] == ["strong", "weak"]
    assert recommendations[0].success_score == 1.0
    assert recommendations[0].adoption_score == 1.0
    assert recommendations[1].success_score == 0.0
    assert recommendations[1].adoption_score == 0.0


def test_recommend_excludes_non_lesson_files(tmp_path: Path) -> None:
    """README, TODO, and lesson-template must not be scored as real lessons."""
    lessons_dir = tmp_path / "lessons"
    _write_lesson(lessons_dir / "tools" / "real.md", "Real")
    # Non-lesson files that share the lesson keyword shape and would otherwise
    # be picked up by rglob("*.md") and scored as lessons.
    _write_lesson(lessons_dir / "templates" / "lesson-template.md", "Template")
    _write_lesson(lessons_dir / "TODO.md", "Todo")
    _write_lesson(lessons_dir / "README.md", "Readme")

    discovery = LessonDiscovery(
        lessons_dir=lessons_dir, history_dir=tmp_path / ".lessons-history"
    )

    ids = [rec.lesson_id for rec in discovery.recommend(keywords=["shell"], top_k=10)]

    assert "real" in ids
    assert "lesson-template" not in ids
    assert "TODO" not in ids
    assert "README" not in ids


def test_find_similar_excludes_non_lesson_files(tmp_path: Path) -> None:
    """Non-lesson files must not appear in find_similar results."""
    lessons_dir = tmp_path / "lessons"
    # Target lesson
    _write_lesson(lessons_dir / "tools" / "reference.md", "Reference")
    # A similar real lesson (same template → high text similarity)
    _write_lesson(lessons_dir / "tools" / "similar.md", "Similar")
    # Non-lesson files sharing the lesson directory
    _write_lesson(lessons_dir / "templates" / "lesson-template.md", "Template")
    _write_lesson(lessons_dir / "TODO.md", "Todo")
    _write_lesson(lessons_dir / "README.md", "Readme")

    discovery = LessonDiscovery(
        lessons_dir=lessons_dir, history_dir=tmp_path / ".lessons-history"
    )

    results = discovery.find_similar("reference", threshold=0.0)

    result_ids = [r.lesson_b for r in results]
    assert "similar" in result_ids
    assert "lesson-template" not in result_ids
    assert "TODO" not in result_ids
    assert "README" not in result_ids


def test_find_all_duplicates_excludes_non_lesson_files(tmp_path: Path) -> None:
    """Non-lesson files must not appear in find_all_duplicates results."""
    lessons_dir = tmp_path / "lessons"
    # Two lessons with identical template → high text similarity → duplicate
    _write_lesson(lessons_dir / "tools" / "dup-a.md", "DupA")
    _write_lesson(lessons_dir / "tools" / "dup-b.md", "DupB")
    # Non-lesson files
    _write_lesson(lessons_dir / "templates" / "lesson-template.md", "Template")
    _write_lesson(lessons_dir / "TODO.md", "Todo")
    _write_lesson(lessons_dir / "README.md", "Readme")

    discovery = LessonDiscovery(
        lessons_dir=lessons_dir, history_dir=tmp_path / ".lessons-history"
    )

    results = discovery.find_all_duplicates(threshold=0.0)

    # At least one real-lesson pair should be found
    assert len(results) >= 1
    result_ids = set()
    for a, b, _ in results:
        result_ids.add(a)
        result_ids.add(b)
    assert "dup-a" in result_ids
    assert "dup-b" in result_ids
    assert "lesson-template" not in result_ids
    assert "TODO" not in result_ids
    assert "README" not in result_ids


def test_recommend_uses_file_recency_when_metrics_are_missing(tmp_path: Path) -> None:
    """Recent files should get a freshness boost even without metrics data."""
    lessons_dir = tmp_path / "lessons" / "tools"
    recent = lessons_dir / "recent.md"
    old = lessons_dir / "old.md"
    _write_lesson(recent, "Recent")
    _write_lesson(old, "Old")

    now = time.time()
    recent_time = now - 5 * 24 * 3600
    old_time = now - 400 * 24 * 3600
    os.utime(recent, (recent_time, recent_time))
    os.utime(old, (old_time, old_time))

    discovery = LessonDiscovery(
        lessons_dir=tmp_path / "lessons", history_dir=tmp_path / ".lessons-history"
    )

    recommendations = discovery.recommend(keywords=["shell"], top_k=2)

    assert [rec.lesson_id for rec in recommendations] == ["recent", "old"]
    assert recommendations[0].recency_score > recommendations[1].recency_score
    assert recommendations[0].recency_score > 0.0
    assert recommendations[1].recency_score == 0.0


_KEYWORD_BODY = "\n# Title\n\n## Rule\nUse rebase.\n"


def test_extract_features_reads_block_and_quoted_keyword_lists(tmp_path: Path) -> None:
    # #2362 LX6: the regex only read inline lists and kept their quotes, so
    # the template's block lists gave no keywords at all.
    lessons = tmp_path / "lessons" / "git"
    lessons.mkdir(parents=True)
    frontmatters = {
        "block": 'match:\n  keywords:\n    - "Rebase conflict"\n    - force push\n',
        "quoted": 'match:\n  keywords: ["Rebase conflict", "force push"]\n',
        "plain": "match:\n  keywords: [Rebase conflict, force push]\n",
    }
    discovery = LessonDiscovery(lessons_dir=tmp_path / "lessons")
    for name, fm in frontmatters.items():
        lesson = lessons / f"{name}.md"
        lesson.write_text("---\n" + fm + "---\n" + _KEYWORD_BODY)
        assert discovery.extract_features(lesson).keywords == {
            "rebase conflict",
            "force push",
        }, name


def test_discovery_ignores_non_string_yaml_keywords(tmp_path: Path) -> None:
    lessons_dir = tmp_path / "lessons"
    lesson = lessons_dir / "git" / "rebase.md"
    lesson.parent.mkdir(parents=True)
    lesson.write_text(
        '---\nmatch:\n  keywords: [404, true, null, "Rebase", "  "]\n---\n'
        + _KEYWORD_BODY
    )
    discovery = LessonDiscovery(
        lessons_dir=lessons_dir, history_dir=tmp_path / "history"
    )

    assert discovery.extract_features(lesson).keywords == {"rebase"}
    [rec] = discovery.recommend(keywords=["rebase"], top_k=1)
    assert rec.keyword_score > 0.0


def test_discovery_normalizes_scalar_keyword_without_character_matches(
    tmp_path: Path,
) -> None:
    lessons_dir = tmp_path / "lessons"
    lesson = lessons_dir / "git" / "scalar.md"
    lesson.parent.mkdir(parents=True)
    lesson.write_text(
        '---\nmatch:\n  keywords: " Rebase conflict "\n---\n' + _KEYWORD_BODY
    )
    discovery = LessonDiscovery(
        lessons_dir=lessons_dir, history_dir=tmp_path / "history"
    )

    assert discovery.extract_features(lesson).keywords == {"rebase conflict"}
    [match] = discovery.recommend(keywords=["rebase conflict"], top_k=1)
    [letter] = discovery.recommend(keywords=["r"], top_k=1)
    assert match.keyword_score > 0.0
    assert letter.keyword_score == 0.0


@pytest.mark.parametrize(
    "metadata",
    [
        "match: null",
        "match: rebase",
        "match:\n  keywords: null",
        "match:\n  keywords: 404",
        "match:\n  keywords: {rebase: conflict}",
        "match: [",
        "keywords: [rebase]",
    ],
)
def test_discovery_ignores_invalid_or_unsupported_keyword_fields(
    tmp_path: Path, metadata: str
) -> None:
    lesson = tmp_path / "invalid.md"
    lesson.write_text("---\n" + metadata + "\n---\n" + _KEYWORD_BODY)
    discovery = LessonDiscovery(lessons_dir=tmp_path)

    assert discovery.extract_features(lesson).keywords == set()


def test_recommend_scores_block_list_keyword_match(tmp_path: Path) -> None:
    lesson = tmp_path / "lessons" / "git" / "rebase.md"
    lesson.parent.mkdir(parents=True)
    lesson.write_text('---\nmatch:\n  keywords:\n    - "rebase"\n---\n' + _KEYWORD_BODY)
    discovery = LessonDiscovery(
        lessons_dir=tmp_path / "lessons", history_dir=tmp_path / "history"
    )
    [rec] = discovery.recommend(keywords=["rebase"], top_k=1)
    assert rec.keyword_score > 0.0


def test_discovery_warns_when_unrelated_field_breaks_frontmatter(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Losing keywords to a YAML error elsewhere must name the lesson file."""
    lesson = tmp_path / "broken.md"
    lesson.write_text(
        "---\nnote: see: docs\nmatch:\n  keywords: [shell]\n---\n# Broken\n"
    )

    assert LessonDiscovery().extract_features(lesson).keywords == set()
    assert str(lesson) in caplog.text
    assert "mapping values are not allowed" in caplog.text


@pytest.mark.parametrize("raw_json", ["null", "[]", '"bad"', "42"])
def test_load_metrics_handles_non_dict_json_root(tmp_path: Path, raw_json: str) -> None:
    """Non-object JSON roots in network_metrics.json should return empty metrics."""
    history_dir = tmp_path / ".lessons-history"
    metrics_dir = history_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    (metrics_dir / "network_metrics.json").write_text(raw_json, encoding="utf-8")

    discovery = LessonDiscovery(history_dir=history_dir)

    assert discovery.load_metrics() == {}


@pytest.mark.parametrize(
    "entry",
    [
        None,
        [],
        "bad",
        {"success_rate": None},
        {"success_rate": True},
        {"success_rate": False},
        {"success_rate": "high"},
        {"success_rate": ""},
        {"success_rate": []},
        {"success_rate": {}},
        {"success_rate": "nan"},
        {"success_rate": "inf"},
        {"success_rate": "-inf"},
        {"success_rate": 10**400},
    ],
)
def test_score_success_rate_handles_malformed_metrics(entry: object) -> None:
    """Malformed lesson metrics or success_rate values should fall back to 0.5."""
    discovery = LessonDiscovery()

    assert discovery.score_success_rate("demo", {"demo": entry}) == 0.5


@pytest.mark.parametrize(
    ("rate", "score"), [(85, 0.5), (5, 0.5), (-3, 0.5), (0, 0.0), (1, 1.0)]
)
def test_score_success_rate_out_of_range_is_neutral(rate: float, score: float) -> None:
    """A percentage or a negative rate counts as no data, not as a top score."""
    discovery = LessonDiscovery()

    assert discovery.score_success_rate("a", {"a": {"success_rate": rate}}) == score


@pytest.mark.parametrize(
    "content",
    [b'{"metrics": "\xff\xfe"}', b'{"metrics": ' + b"[" * 200_000],
    ids=["not-utf8", "deeply-nested"],
)
def test_load_metrics_ignores_unreadable_file(tmp_path: Path, content: bytes) -> None:
    """Bytes that are not UTF-8, or endless nesting, read as no metrics."""
    discovery = LessonDiscovery()
    discovery.history_dir = tmp_path
    (tmp_path / "metrics").mkdir()
    (tmp_path / "metrics" / "network_metrics.json").write_bytes(content)

    assert discovery.load_metrics() == {}


def test_score_success_rate_preserves_valid_values() -> None:
    """Valid numeric success_rate values including 0.0 should be preserved."""
    discovery = LessonDiscovery()

    assert discovery.score_success_rate("zero", {"zero": {"success_rate": 0.0}}) == 0.0
    assert (
        discovery.score_success_rate("str", {"str": {"success_rate": "0.75"}}) == 0.75
    )


@pytest.mark.parametrize(
    "entry",
    [
        None,
        [],
        "bad",
        {"adoption_count": None},
        {"adoption_count": True},
        {"adoption_count": False},
        {"adoption_count": "many"},
        {"adoption_count": ""},
        {"adoption_count": []},
        {"adoption_count": {}},
        {"adoption_count": float("nan")},
        {"adoption_count": float("inf")},
    ],
)
def test_score_adoption_handles_malformed_metrics(entry: object) -> None:
    """Malformed lesson metrics or adoption_count values should fall back to 0.0."""
    discovery = LessonDiscovery()

    assert discovery.score_adoption("demo", {"demo": entry}) == 0.0


def test_score_adoption_saturates_huge_integer() -> None:
    """Huge integer adoption_count should clamp before float division and saturate to 1.0."""
    discovery = LessonDiscovery()

    assert (
        discovery.score_adoption("demo", {"demo": {"adoption_count": 10**400}}) == 1.0
    )


def test_recommend_survives_malformed_metrics_json(tmp_path: Path) -> None:
    """recommend() should not crash when network_metrics.json has null/malformed fields."""
    lessons_dir = tmp_path / "lessons" / "tools"
    _write_lesson(lessons_dir / "alpha.md", "Alpha")
    _write_lesson(lessons_dir / "beta.md", "Beta")

    history_dir = tmp_path / ".lessons-history"
    metrics_dir = history_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    (metrics_dir / "network_metrics.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "alpha": {
                        "success_rate": None,
                        "adoption_count": None,
                    },
                    "beta": None,
                }
            }
        ),
        encoding="utf-8",
    )

    discovery = LessonDiscovery(
        lessons_dir=tmp_path / "lessons", history_dir=history_dir
    )

    recs = discovery.recommend(keywords=["shell"], top_k=2)

    assert len(recs) == 2
    for rec in recs:
        assert rec.success_score == 0.5
        assert rec.adoption_score == 0.0
