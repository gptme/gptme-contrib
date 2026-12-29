#!/usr/bin/env python3
"""
Lesson Discovery System - Component 3 of Phase 4.3 Phase 4

Implements intelligent lesson discovery through:
1. Recommendation engine: Suggest relevant lessons based on context
2. Similar lesson detection: Find duplicate/overlapping lessons

Created: 2025-10-29 (Session 370)
"""

import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Set, Tuple

import frontmatter

from gptme_lessons_extras.similarity import NON_LESSON_FILES

logger = logging.getLogger(__name__)

# Try importing sklearn, but provide fallback
try:
    from sklearn.feature_extraction.text import TfidfVectorizer  # type: ignore
    from sklearn.metrics.pairwise import cosine_similarity  # type: ignore

    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False
    logger.debug("scikit-learn not available, using simpler similarity metrics")


def _parse_finite_float(raw: object, default: float) -> float:
    """Convert a raw metric value to a finite float, or return default."""
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if math.isfinite(value) else default


def _parse_non_negative_int(raw: object, default: int = 0) -> int:
    """Convert a raw metric value to a non-negative int, or return default."""
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return default
    if isinstance(raw, float) and not math.isfinite(raw):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, value)


@dataclass
class LessonFeatures:
    """Extracted features from a lesson file."""

    lesson_id: str
    keywords: Set[str]
    category: str
    rule_text: str
    pattern_text: str
    full_text: str
    tools: Set[str]
    concepts: Set[str]


@dataclass
class RecommendationScore:
    """Score breakdown for a recommendation."""

    lesson_id: str
    total_score: float
    keyword_score: float = 0.0
    success_score: float = 0.0
    adoption_score: float = 0.0
    recency_score: float = 0.0


@dataclass
class SimilarityResult:
    """Similarity result between two lessons."""

    lesson_a: str
    lesson_b: str
    similarity_score: float
    keyword_overlap: float
    category_match: bool
    relationship: str  # exact, near-duplicate, complementary, redundant


class LessonDiscovery:
    """Main discovery system for lesson recommendations and similarity detection."""

    def __init__(
        self, lessons_dir: Path | None = None, history_dir: Path | None = None
    ):
        """Initialize discovery system.

        Args:
            lessons_dir: Path to lessons directory (default: lessons/)
            history_dir: Path to lesson history (default: .lessons-history/)
        """
        self.lessons_dir = lessons_dir or Path("lessons")
        self.history_dir = history_dir or Path(".lessons-history")
        self.features_cache: Dict[str, LessonFeatures] = {}

    def extract_features(self, lesson_path: Path) -> LessonFeatures:
        """Extract features from a lesson file."""
        lesson_id = lesson_path.stem
        # Cache by file, not stem: git/commit.md and workflow/commit.md share
        # a stem but are different lessons. Preserve symlink aliases because
        # category is derived from the caller's path, not the resolved target.
        cache_key = str(lesson_path.absolute())

        # Check cache first
        if cache_key in self.features_cache:
            return self.features_cache[cache_key]

        content = lesson_path.read_text(encoding="utf-8")

        # Extract frontmatter keywords. Parse the YAML rather than regex-match
        # it: block lists (the template's format) and quoted items must work.
        try:
            metadata = frontmatter.loads(content).metadata
            match = metadata.get("match", {})
            raw_keywords = match.get("keywords", []) if isinstance(match, dict) else []
        except Exception as e:
            # One bad field anywhere in the frontmatter loses every keyword,
            # so name the file for the author.
            logger.warning(
                "Ignoring keywords, invalid frontmatter in %s: %s", lesson_path, e
            )
            raw_keywords = []
        if isinstance(raw_keywords, str):
            raw_keywords = [raw_keywords]
        keywords: Set[str] = {
            k.strip().lower()
            for k in (raw_keywords if isinstance(raw_keywords, list) else [])
            if isinstance(k, str) and k.strip()
        }

        # Extract category from path
        category = lesson_path.parent.name

        # Extract rule text
        rule_match = re.search(r"## Rule\n(.*?)(?=\n##|$)", content, re.DOTALL)
        rule_text = rule_match.group(1).strip() if rule_match else ""

        # Extract pattern text
        pattern_match = re.search(r"## Pattern\n(.*?)(?=\n##|$)", content, re.DOTALL)
        pattern_text = pattern_match.group(1).strip() if pattern_match else ""

        # Extract tools (common tool names)
        tools = set()
        tool_patterns = ["shell", "git", "python", "tmux", "browser", "patch"]
        for tool in tool_patterns:
            if re.search(rf"\b{tool}\b", content, re.IGNORECASE):
                tools.add(tool)

        # Extract concepts (common concept words)
        concepts = set()
        concept_patterns = [
            "test",
            "debug",
            "commit",
            "pr",
            "issue",
            "ci",
            "autonomous",
        ]
        for concept in concept_patterns:
            if re.search(rf"\b{concept}\b", content, re.IGNORECASE):
                concepts.add(concept)

        features = LessonFeatures(
            lesson_id=lesson_id,
            keywords=keywords,
            category=category,
            rule_text=rule_text,
            pattern_text=pattern_text,
            full_text=content,
            tools=tools,
            concepts=concepts,
        )

        # Cache features
        self.features_cache[cache_key] = features
        return features

    def load_metrics(self) -> Dict[str, Dict]:
        """Load aggregated metrics from Component 2."""
        metrics_file = self.history_dir / "metrics" / "network_metrics.json"
        if not metrics_file.exists():
            return {}

        try:
            with open(metrics_file, encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    return {}
                metrics = data.get("metrics")
                if metrics is None:
                    metrics = data.get("lessons", {})
                return dict(metrics) if isinstance(metrics, dict) else {}
        except (ValueError, RecursionError, OSError):
            # ValueError covers both broken JSON and bytes that are not UTF-8.
            return {}

    def _get_lesson_activity_timestamp(
        self, lesson_path: Path, lesson_metrics: Dict | None
    ) -> datetime:
        """Return the best available freshness timestamp for a lesson.

        Prefer metrics timestamps when present, and fall back to filesystem mtime.
        """
        if isinstance(lesson_metrics, dict):
            for field in ("last_updated", "created"):
                raw_value = lesson_metrics.get(field)
                if not isinstance(raw_value, str) or not raw_value:
                    continue
                try:
                    parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)

        return datetime.fromtimestamp(
            lesson_path.stat().st_mtime, tz=timezone.utc
        ).astimezone(timezone.utc)

    def score_recency(self, lesson_path: Path, lesson_id: str, metrics: Dict) -> float:
        """Score lesson freshness.

        Returns score 0.0-1.0 with a linear decay across one year.
        """
        lesson_metrics = metrics.get(lesson_id)
        activity_time = self._get_lesson_activity_timestamp(lesson_path, lesson_metrics)
        age_days = max(
            0.0,
            (datetime.now(timezone.utc) - activity_time).total_seconds() / 86400,
        )
        return max(0.0, 1.0 - min(age_days, 365.0) / 365.0)

    def score_keyword_match(
        self, features: LessonFeatures, context_keywords: Set[str]
    ) -> float:
        """Score lesson based on keyword match with context.

        Returns score 0.0-1.0 based on Jaccard similarity.
        """
        if not context_keywords or not features.keywords:
            return 0.0

        # Combine lesson keywords with extracted tools and concepts
        lesson_terms = features.keywords | features.tools | features.concepts

        intersection = lesson_terms & context_keywords
        union = lesson_terms | context_keywords

        if not union:
            return 0.0

        return len(intersection) / len(union)

    def score_success_rate(self, lesson_id: str, metrics: Dict) -> float:
        """Score lesson based on success rate from metrics.

        Returns normalized score 0.0-1.0.
        """
        lesson_metrics = metrics.get(lesson_id)
        if not isinstance(lesson_metrics, dict):
            return 0.5  # Neutral score if no data

        success_rate = _parse_finite_float(lesson_metrics.get("success_rate"), 0.5)

        # A value outside 0-1 (a percentage, say) can't be ranked: score it as no data.
        return success_rate if 0.0 <= success_rate <= 1.0 else 0.5

    def score_adoption(self, lesson_id: str, metrics: Dict) -> float:
        """Score lesson based on adoption count.

        Returns normalized score 0.0-1.0.
        """
        lesson_metrics = metrics.get(lesson_id)
        if not isinstance(lesson_metrics, dict):
            return 0.0

        adoption_count = _parse_non_negative_int(
            lesson_metrics.get("adoption_count"), 0
        )

        # Normalize: 0 adoptions=0.0, 5+ adoptions=1.0
        return min(adoption_count, 5) / 5.0

    def recommend(
        self,
        context: str | None = None,
        keywords: List[str] | None = None,
        top_k: int = 5,
    ) -> List[RecommendationScore]:
        """Recommend lessons based on context.

        Args:
            context: Comma-separated context string (e.g., "shell,git,pr")
            keywords: List of keywords (alternative to context)
            top_k: Number of top recommendations to return

        Returns:
            List of RecommendationScore objects, sorted by total_score
        """
        # Parse context into keywords
        if context:
            context_keywords = set(context.lower().split(","))
        elif keywords:
            context_keywords = set(k.lower() for k in keywords)
        else:
            context_keywords = set()

        # Load metrics
        metrics = self.load_metrics()

        # Score all lessons
        scores = []
        for lesson_file in self.lessons_dir.rglob("*.md"):
            if lesson_file.name in NON_LESSON_FILES:
                continue

            features = self.extract_features(lesson_file)
            lesson_id = features.lesson_id

            # Calculate component scores
            keyword_score = self.score_keyword_match(features, context_keywords)
            success_score = self.score_success_rate(lesson_id, metrics)
            adoption_score = self.score_adoption(lesson_id, metrics)
            recency_score = self.score_recency(lesson_file, lesson_id, metrics)

            # Weighted composite score
            total_score = (
                keyword_score * 0.4
                + success_score * 0.3
                + adoption_score * 0.2
                + recency_score * 0.1
            )

            scores.append(
                RecommendationScore(
                    lesson_id=lesson_id,
                    total_score=total_score,
                    keyword_score=keyword_score,
                    success_score=success_score,
                    adoption_score=adoption_score,
                    recency_score=recency_score,
                )
            )

        # Sort by total score and return top k
        scores.sort(key=lambda x: x.total_score, reverse=True)
        return scores[:top_k]

    def compute_text_similarity(self, text_a: str, text_b: str) -> float:
        """Compute text similarity using TF-IDF and cosine similarity.

        Falls back to simple word overlap if sklearn not available.
        """
        if SKLEARN_AVAILABLE:
            try:
                vectorizer = TfidfVectorizer()
                tfidf_matrix = vectorizer.fit_transform([text_a, text_b])
                similarity = cosine_similarity(tfidf_matrix[0:1], tfidf_matrix[1:2])
                return float(similarity[0][0])
            except Exception:
                # Fallback if TF-IDF fails
                pass

        # Simple fallback: word overlap
        words_a = set(text_a.lower().split())
        words_b = set(text_b.lower().split())

        if not words_a or not words_b:
            return 0.0

        intersection = words_a & words_b
        union = words_a | words_b

        return len(intersection) / len(union) if union else 0.0

    def compute_keyword_overlap(
        self, features_a: LessonFeatures, features_b: LessonFeatures
    ) -> float:
        """Compute Jaccard similarity of keywords."""
        keywords_a = features_a.keywords | features_a.tools | features_a.concepts
        keywords_b = features_b.keywords | features_b.tools | features_b.concepts

        if not keywords_a or not keywords_b:
            return 0.0

        intersection = keywords_a & keywords_b
        union = keywords_a | keywords_b

        return len(intersection) / len(union) if union else 0.0

    def classify_relationship(
        self, similarity_score: float, keyword_overlap: float
    ) -> str:
        """Classify relationship between two lessons."""
        if similarity_score > 0.95 and keyword_overlap > 0.9:
            return "exact"
        elif similarity_score > 0.8 and keyword_overlap > 0.7:
            return "near-duplicate"
        elif 0.5 <= similarity_score <= 0.8:
            return "complementary"
        elif similarity_score > 0.6:
            return "redundant"
        else:
            return "unrelated"

    def find_similar(
        self, lesson_id: str, threshold: float = 0.5
    ) -> List[SimilarityResult]:
        """Find lessons similar to the given lesson.

        Args:
            lesson_id: ID of lesson to compare against
            threshold: Minimum similarity score (0.0-1.0)

        Returns:
            List of SimilarityResult objects, sorted by similarity
        """
        # Find target lesson
        target_path = None
        for lesson_file in self.lessons_dir.rglob("*.md"):
            if lesson_file.stem == lesson_id:
                target_path = lesson_file
                break

        if not target_path:
            raise ValueError(f"Lesson not found: {lesson_id}")

        target_features = self.extract_features(target_path)

        # Compare with all other lessons
        results = []
        for lesson_file in self.lessons_dir.rglob("*.md"):
            if lesson_file.name in NON_LESSON_FILES or lesson_file == target_path:
                continue

            compare_features = self.extract_features(lesson_file)

            # Compute similarity metrics
            text_similarity = self.compute_text_similarity(
                target_features.full_text, compare_features.full_text
            )

            keyword_overlap = self.compute_keyword_overlap(
                target_features, compare_features
            )

            # Skip if below threshold
            if text_similarity < threshold:
                continue

            category_match = target_features.category == compare_features.category
            relationship = self.classify_relationship(text_similarity, keyword_overlap)

            results.append(
                SimilarityResult(
                    lesson_a=lesson_id,
                    lesson_b=compare_features.lesson_id,
                    similarity_score=text_similarity,
                    keyword_overlap=keyword_overlap,
                    category_match=category_match,
                    relationship=relationship,
                )
            )

        # Sort by similarity score
        results.sort(key=lambda x: x.similarity_score, reverse=True)
        return results

    def find_all_duplicates(
        self, threshold: float = 0.8
    ) -> List[Tuple[str, str, float]]:
        """Find all potential duplicate lesson pairs.

        Args:
            threshold: Minimum similarity for duplicate detection

        Returns:
            List of (lesson_a, lesson_b, similarity_score) tuples
        """
        duplicates = []

        # Feature extraction preserves alias categories, but duplicate discovery
        # must not compare a symlink target with itself or repeat its matches.
        lesson_files = []
        seen_targets = set()
        # Prefer the real file's name; sort aliases as a stable fallback when
        # their target lies outside the scanned tree.
        candidates = sorted(
            self.lessons_dir.rglob("*.md"), key=lambda path: (path.is_symlink(), path)
        )
        for path in candidates:
            if path.name in NON_LESSON_FILES:
                continue
            target = path.resolve()
            if target in seen_targets:
                continue
            seen_targets.add(target)
            lesson_files.append(path)

        for i, lesson_a in enumerate(lesson_files):
            features_a = self.extract_features(lesson_a)

            for lesson_b in lesson_files[i + 1 :]:
                features_b = self.extract_features(lesson_b)

                # Compute similarity
                text_similarity = self.compute_text_similarity(
                    features_a.full_text, features_b.full_text
                )

                if text_similarity >= threshold:
                    duplicates.append(
                        (features_a.lesson_id, features_b.lesson_id, text_similarity)
                    )

        # Sort by similarity score
        duplicates.sort(key=lambda x: x[2], reverse=True)
        return duplicates


def main():
    """CLI interface for lesson discovery."""
    import click

    @click.group()
    def cli():
        """Lesson Discovery System."""
        pass

    @cli.command()
    @click.option(
        "--context", type=str, default=None, help="Context keywords (comma-separated)"
    )
    @click.option(
        "--keywords", multiple=True, help="Context keywords (space-separated)"
    )
    @click.option("--top-k", type=int, default=5, help="Number of recommendations")
    def recommend(context, keywords, top_k):
        """Recommend lessons."""
        discovery = LessonDiscovery()
        keywords_list = list(keywords) if keywords else None
        recommendations = discovery.recommend(
            context=context, keywords=keywords_list, top_k=top_k
        )

        print(f"\nTop {len(recommendations)} Recommended Lessons:\n")
        for i, rec in enumerate(recommendations, 1):
            print(f"{i}. {rec.lesson_id} (score: {rec.total_score:.2f})")
            print(f"   - Keyword match: {rec.keyword_score:.2f}")
            print(f"   - Success rate: {rec.success_score:.2f}")
            print(f"   - Adoption: {rec.adoption_score:.2f}")
            print()

    @cli.command()
    @click.argument("lesson_id", type=str)
    @click.option("--threshold", type=float, default=0.5, help="Similarity threshold")
    def similar(lesson_id, threshold):
        """Find similar lessons."""
        discovery = LessonDiscovery()
        results = discovery.find_similar(lesson_id, threshold)

        print(f"\nLessons similar to {lesson_id}:\n")
        for result in results:
            print(f"- {result.lesson_b} (similarity: {result.similarity_score:.2f})")
            print(f"  Keyword overlap: {result.keyword_overlap:.2f}")
            print(f"  Category match: {result.category_match}")
            print(f"  Relationship: {result.relationship}")
            print()

    @cli.command()
    @click.option("--threshold", type=float, default=0.8, help="Duplicate threshold")
    def duplicates(threshold):
        """Find duplicate lessons."""
        discovery = LessonDiscovery()
        dupes = discovery.find_all_duplicates(threshold)

        print(f"\nFound {len(dupes)} potential duplicate pairs:\n")
        for lesson_a, lesson_b, similarity in dupes:
            print(f"- {lesson_a} ≈ {lesson_b} (similarity: {similarity:.2f})")

    cli()


if __name__ == "__main__":
    main()
