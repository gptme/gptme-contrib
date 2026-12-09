"""
Network metadata schema for collaborative learning between agents.

Part of Phase 4.3 Phase 1: Local Infrastructure
Design: knowledge/technical-designs/agent-network-protocol.md
"""

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path


def local_path_from_network_file(
    network_file: str | Path,
    lessons_dir: Path,
) -> Path:
    """Map a network-relative lesson file to a local lessons path.

    Network layout is ``{agent}/{category...}/{slug}.md``. The local path is
    ``{lessons_dir}/{category...}/{slug}.md``. Agent names and categories may
    contain hyphens, so callers must not split ``lesson_id`` on ``-``.

    Raises:
        ValueError: if ``network_file`` is absolute or has fewer than three
            components (agent, category, filename).
    """
    rel = Path(network_file)
    if rel.is_absolute():
        raise ValueError(f"Network file path must be relative: {network_file}")
    parts = rel.parts
    if len(parts) < 3:
        raise ValueError(
            f"Network file path must be agent/category/file.md, got: {network_file}"
        )
    if ".." in parts:
        raise ValueError(f"Unsafe network file path: {network_file}")
    return lessons_dir.joinpath(*parts[1:])


def local_path_from_lesson_file(
    lesson_path: Path, lessons_dir: Path, network_metadata: dict
) -> Path:
    """Map an import using metadata, independent of its download directory.

    Strip the known agent prefix and filename suffix rather than splitting
    on dashes: both agent and category may contain them. The filename must
    retain its exported slug; ambiguous/renamed imports are refused instead
    of silently inventing a category. Decode only the exporter's escapes.
    """
    lesson_id = network_metadata.get("lesson_id", "")
    agent = network_metadata.get("agent_origin", "")
    prefix = f"{agent}-"
    suffix = f"-{lesson_path.stem}"
    if not agent or not lesson_id.startswith(prefix) or not lesson_id.endswith(suffix):
        raise ValueError(
            "Cannot determine category: lesson_id must match agent_origin and filename"
        )
    category = lesson_id[len(prefix) : -len(suffix)]
    category = category.replace("%2F", "/").replace("%2f", "/").replace("%25", "%")
    category_path = Path(category)
    if (
        not category
        or category_path.is_absolute()
        or ".." in category_path.parts
        or category_path == Path(".")
    ):
        raise ValueError(f"Unsafe lesson category: {category}")
    return lessons_dir / category_path / f"{lesson_path.stem}.md"


def parse_timestamp(value: object) -> datetime:
    """Parse a network timestamp.

    Accepts an ISO 8601 string, or the ``datetime``/``date`` that YAML loads
    for an unquoted timestamp. Raises TypeError or ValueError otherwise.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    raise TypeError(f"expected ISO 8601 timestamp, got {type(value).__name__}")


def encode_lesson_category(category: str) -> str:
    """Percent-encode category separators, ID delimiters and literal percents.

    Nested ``tools/shell`` becomes ``tools%2Fshell`` so it cannot collide
    with a single-level ``tools-shell`` or ``tools%2Fshell`` directory.
    ``%`` is encoded first so a literal ``%2F`` in a directory name stays
    distinct from a nested separator.
    """
    return category.replace("%", "%25").replace("/", "%2F").replace("-", "%2D")


def decode_lesson_category(category: str) -> str:
    """Inverse of :func:`encode_lesson_category`.

    Separators (``%2F``) and dashes (``%2D``) are decoded before ``%25``
    so literal escapes in directory names are not decoded twice. Lowercase
    hex is accepted because untrusted network ids may use either case.
    """
    return (
        category.replace("%2F", "/")
        .replace("%2f", "/")
        .replace("%2D", "-")
        .replace("%2d", "-")
        .replace("%25", "%")
    )


def split_lesson_id(lesson_id: str) -> tuple[str, str, str] | None:
    """Split ``{agent}-{category}-{slug}`` and decode the category.

    Nested categories are percent-encoded in the id (``tools%2Fshell``).
    Returns None if the id does not have three dash-separated parts.
    """
    parts = lesson_id.split("-", 2)
    if len(parts) < 3:
        return None
    agent, category, slug = parts
    return agent, decode_lesson_category(category), slug


def local_path_from_lesson_id(lesson_id: str, lessons_dir: Path) -> Path | None:
    """Local lesson path implied by a network lesson_id, or None if malformed."""
    parsed = split_lesson_id(lesson_id)
    if parsed is None:
        return None
    _, category, slug = parsed
    return lessons_dir / category / f"{slug}.md"


@dataclass
class NetworkMetadata:
    """Network metadata for shared lessons across agent network.

    This metadata enables:
    - Unique identification across agent network
    - Attribution to originating agent
    - Quality metrics for adoption decisions
    - Usage tracking across the network
    """

    # Identification
    lesson_id: str  # Format: "{agent}-{sequence}-{slug}"
    agent_origin: str  # Which agent created this (e.g., "agent1", "agent2")

    # Timestamps
    created: datetime
    updated: datetime

    # Quality Metrics
    confidence: float  # 0.0-1.0: How confident is this lesson?
    success_rate: float | None = None  # 0.0-1.0: Empirical effectiveness

    # Network Metrics
    adoption_count: int = 0  # How many agents use this?

    # Version & Compatibility
    schema_version: str = "1.0"  # Protocol version

    def to_dict(self) -> dict:
        """Convert to dictionary for YAML serialization."""
        return {
            "lesson_id": self.lesson_id,
            "agent_origin": self.agent_origin,
            "created": self.created.isoformat(),
            "updated": self.updated.isoformat(),
            "confidence": self.confidence,
            "success_rate": self.success_rate,
            "adoption_count": self.adoption_count,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "NetworkMetadata":
        """Create from dictionary (YAML deserialization)."""
        return cls(
            lesson_id=data["lesson_id"],
            agent_origin=data["agent_origin"],
            created=parse_timestamp(data["created"]),
            updated=parse_timestamp(data["updated"]),
            confidence=data["confidence"],
            success_rate=data.get("success_rate"),
            adoption_count=data.get("adoption_count", 0),
            schema_version=data.get("schema_version", "1.0"),
        )

    @classmethod
    def generate_default(
        cls,
        lesson_path: str,
        agent_origin: str = "agent",
        confidence: float = 0.8,
    ) -> "NetworkMetadata":
        """Generate default network metadata for a lesson.

        Args:
            lesson_path: Path to lesson file (e.g., "lessons/workflow/autonomous-run.md")
            agent_origin: Which agent created this (default: "agent")
            confidence: Initial confidence score (default: 0.8)

        Returns:
            NetworkMetadata with generated lesson_id and timestamps
        """
        # Extract lesson slug from path
        # e.g., "lessons/workflow/autonomous-run.md" -> "autonomous-run"
        path_obj = Path(lesson_path)
        slug = path_obj.stem

        # Generate lesson_id: {agent}-{category}-{slug}
        category = path_obj.parent.name if path_obj.parent != Path(".") else "general"
        lesson_id = f"{agent_origin}-{category}-{slug}"

        now = datetime.now()

        return cls(
            lesson_id=lesson_id,
            agent_origin=agent_origin,
            created=now,
            updated=now,
            confidence=confidence,
            success_rate=None,  # Unknown until empirical data collected
            adoption_count=0,  # Local lesson, not yet shared
            schema_version="1.0",
        )


def validate_network_metadata(metadata: dict) -> tuple[bool, list[str]]:
    """Validate network metadata dictionary.

    Args:
        metadata: Dictionary with network metadata fields

    Returns:
        Tuple of (is_valid, error_messages)
    """
    errors = []

    # Required fields
    required = ["lesson_id", "agent_origin", "created", "updated", "confidence"]
    for field in required:
        if field not in metadata:
            errors.append(f"Missing required field: {field}")

    # Validate types and ranges
    if "confidence" in metadata:
        try:
            conf = float(metadata["confidence"])
            if not 0.0 <= conf <= 1.0:
                errors.append(f"Confidence must be 0.0-1.0, got {conf}")
        except (TypeError, ValueError):
            errors.append(f"Confidence must be numeric, got {metadata['confidence']}")

    if "success_rate" in metadata and metadata["success_rate"] is not None:
        try:
            rate = float(metadata["success_rate"])
            if not 0.0 <= rate <= 1.0:
                errors.append(f"Success rate must be 0.0-1.0, got {rate}")
        except (TypeError, ValueError):
            errors.append(
                f"Success rate must be numeric, got {metadata['success_rate']}"
            )

    if "adoption_count" in metadata:
        try:
            count = int(metadata["adoption_count"])
            if count < 0:
                errors.append(f"Adoption count must be >= 0, got {count}")
        except (TypeError, ValueError):
            errors.append(
                f"Adoption count must be integer, got {metadata['adoption_count']}"
            )

    # Validate timestamps
    for field in ["created", "updated"]:
        if field in metadata:
            try:
                parse_timestamp(metadata[field])
            except (TypeError, ValueError):
                errors.append(
                    f"{field} must be ISO 8601 timestamp, got {metadata[field]}"
                )

    return (len(errors) == 0, errors)
