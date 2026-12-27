"""Tests for hybrid lesson retrieval recency scoring and timezone handling."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from gptme_ace import hybrid_retriever
from gptme_ace.hybrid_retriever import HybridLessonMatcher, recency_score


def test_recency_score_naive_datetime():
    """Naive datetimes continue to work as before."""
    now = datetime.now()
    assert recency_score(now) == pytest.approx(1.0)

    thirty_days_ago = now - timedelta(days=30)
    assert recency_score(thirty_days_ago, decay_days=30.0) == pytest.approx(
        math.exp(-1.0)
    )


def test_recency_score_utc_aware_datetime():
    """UTC-aware datetimes (including ISO-8601 'Z') do not raise TypeError."""
    now_utc = datetime.now(timezone.utc)
    assert recency_score(now_utc) == pytest.approx(1.0)

    thirty_days_ago_utc = now_utc - timedelta(days=30)
    assert recency_score(thirty_days_ago_utc, decay_days=30.0) == pytest.approx(
        math.exp(-1.0)
    )

    parsed_z = datetime.fromisoformat(
        thirty_days_ago_utc.isoformat().replace("+00:00", "Z")
    )
    assert recency_score(parsed_z, decay_days=30.0) == pytest.approx(math.exp(-1.0))


def test_recency_score_non_utc_offset_aware_datetime():
    """Timezone-aware datetimes with non-UTC offsets are handled accurately."""
    tz_plus_2 = timezone(timedelta(hours=2))
    ten_days_ago = datetime.now(tz_plus_2) - timedelta(days=10)
    assert recency_score(ten_days_ago, decay_days=30.0) == pytest.approx(
        math.exp(-10.0 / 30.0)
    )


def test_score_candidates_with_iso_z_updated_metadata(monkeypatch):
    """HybridLessonMatcher.score_candidates handles UTC 'Z' strings and None in metadata['updated']."""
    monkeypatch.setattr(hybrid_retriever, "semantic_score", lambda q, l: 0.9)

    class FakeIndex:
        def reconstruct(self, idx: int) -> list[float]:
            return [1.0, 0.0]

    class FakeEmbedder:
        def __init__(self) -> None:
            self.index = FakeIndex()
            self.metadata = {
                "lesson-1": {
                    "index": 0,
                    "helpful_count": 2,
                    "harmful_count": 0,
                    "updated": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
                "lesson-2": {
                    "index": 1,
                    "helpful_count": 1,
                    "harmful_count": 0,
                    "updated": None,
                },
            }

        def generate_embedding(self, query: str) -> list[float]:
            return [1.0, 0.0]

        def _lesson_to_id(self, path: Path) -> str:
            return path.stem

    lessons = [
        SimpleNamespace(
            path=Path("lesson-1.md"),
            metadata=SimpleNamespace(keywords=["python"], tools=["shell"]),
        ),
        SimpleNamespace(
            path=Path("lesson-2.md"),
            metadata=SimpleNamespace(keywords=["python"], tools=[]),
        ),
    ]

    matcher = HybridLessonMatcher(FakeEmbedder())
    scored = matcher.score_candidates(
        lessons, query="python", keywords=["python"], tools=["shell"]
    )
    assert len(scored) == 2
    assert all(0.0 <= score <= 1.2 for score, _ in scored)
