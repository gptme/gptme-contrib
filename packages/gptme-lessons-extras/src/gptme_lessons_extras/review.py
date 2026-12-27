#!/usr/bin/env python3
"""
Lesson review interface for agent network protocol.

Provides tools to:
- List available lessons from network
- Show lesson metadata and preview
- Compare with local lessons
- Recommend lessons for adoption
"""

import sys
from pathlib import Path
from typing import Any

try:
    from gptme_lessons_extras.network_schema import local_path_from_network_file
except ImportError:
    from network_schema import (  # type: ignore[import-not-found, no-redef]
        local_path_from_network_file,
    )


def list_network_lessons(network_dir: Path, agent: str) -> list[dict[str, Any]]:
    """
    List all available lessons from other agents in the network.

    Args:
        network_dir: Path to network repository
        agent: Current agent name (to exclude own lessons)

    Returns:
        List of lesson metadata dicts
    """
    lessons = []

    # Scan all agent directories except current agent
    for agent_dir in network_dir.iterdir():
        if (
            not agent_dir.is_dir()
            or agent_dir.name == agent
            or agent_dir.name.startswith(".")
        ):
            continue

        # Scan all category directories
        for category_dir in agent_dir.iterdir():
            if not category_dir.is_dir():
                continue

            # Find all lesson files
            for lesson_file in category_dir.rglob("*.md"):
                try:
                    # Parse lesson to extract metadata
                    with open(lesson_file, encoding="utf-8") as f:
                        content = f.read()

                    # Simple frontmatter extraction
                    if content.startswith("---\n"):
                        end_idx = content.find("\n---\n", 4)
                        if end_idx != -1:
                            import yaml

                            frontmatter_str = content[4:end_idx]
                            metadata = yaml.safe_load(frontmatter_str)

                            # Add file info
                            metadata["_file"] = str(
                                lesson_file.relative_to(network_dir)
                            )
                            metadata["_agent"] = agent_dir.name
                            metadata["_category"] = lesson_file.parent.relative_to(
                                agent_dir
                            ).as_posix()

                            lessons.append(metadata)
                except Exception as e:
                    print(
                        f"Warning: Failed to parse {lesson_file}: {e}", file=sys.stderr
                    )
                    continue

    return lessons


def show_lesson_preview(lesson_file: Path, lines: int = 20) -> str:
    """
    Show preview of lesson content.

    Args:
        lesson_file: Path to lesson file
        lines: Number of lines to show

    Returns:
        Preview string
    """
    try:
        with open(lesson_file, encoding="utf-8") as f:
            content_lines = f.readlines()

        # Skip frontmatter
        start = 0
        if content_lines[0].strip() == "---":
            for i, line in enumerate(content_lines[1:], 1):
                if line.strip() == "---":
                    start = i + 1
                    break

        preview_lines = content_lines[start : start + lines]
        preview = "".join(preview_lines)

        if len(content_lines) > start + lines:
            preview += f"\n... ({len(content_lines) - start - lines} more lines)"

        return preview
    except Exception as e:
        return f"Error reading file: {e}"


def compare_with_local(
    network_metadata: dict[str, Any], lessons_dir: Path
) -> dict[str, Any]:
    """
    Compare network lesson with local lessons.

    Args:
        network_metadata: Network lesson metadata
        lessons_dir: Local lessons directory

    Returns:
        Comparison result dict
    """
    result = {
        "exists_locally": False,
        "local_path": None,
        "conflict": False,
        "recommendation": "adopt",
    }

    # Extract lesson_id from network metadata
    network_id = network_metadata.get("network", {}).get("lesson_id")
    if not network_id:
        result["recommendation"] = "skip"
        result["reason"] = "Missing lesson_id"
        return result

    # Local path comes from the network file walk, not lesson_id.
    # "{agent}-{category}-{slug}" cannot be split on "-" when the agent or
    # category is hyphenated (gptme-contrib#2992).
    network_file = network_metadata.get("_file")
    if not network_file:
        result["recommendation"] = "skip"
        result["reason"] = "Missing network file path"
        return result
    try:
        local_path = local_path_from_network_file(network_file, lessons_dir)
    except ValueError as e:
        result["recommendation"] = "skip"
        result["reason"] = str(e)
        return result

    if local_path.exists():
        result["exists_locally"] = True
        result["local_path"] = str(local_path)

        # Check for conflicts (same slug, different content)
        # For now, mark as conflict if exists
        result["conflict"] = True
        result["recommendation"] = "review"
        result["reason"] = "Local lesson with same ID exists"

    return result


def recommend_lessons(
    lessons: list[dict[str, Any]],
    lessons_dir: Path,
    min_confidence: float = 0.7,
    min_adoption: int = 0,
) -> list[dict[str, Any]]:
    """
    Recommend lessons for adoption based on criteria.

    Args:
        lessons: List of network lesson metadata
        lessons_dir: Local lessons directory
        min_confidence: Minimum confidence threshold
        min_adoption: Minimum adoption count

    Returns:
        List of recommended lessons with rationale
    """
    recommendations = []

    for lesson in lessons:
        network_meta = lesson.get("network", {})
        confidence = network_meta.get("confidence", 0.0)
        adoption_count = network_meta.get("adoption_count", 0)

        # Check automatic adoption criteria
        if confidence < min_confidence:
            continue
        if adoption_count < min_adoption:
            continue

        # Compare with local lessons
        comparison = compare_with_local(lesson, lessons_dir)

        if comparison["recommendation"] == "adopt":
            recommendations.append(
                {
                    "lesson": lesson,
                    "comparison": comparison,
                    "rationale": f"High quality (conf={confidence:.2f}), no conflicts",
                }
            )
        elif comparison["recommendation"] == "review":
            recommendations.append(
                {
                    "lesson": lesson,
                    "comparison": comparison,
                    "rationale": comparison.get("reason", "Manual review needed"),
                }
            )

    return recommendations


def print_lesson_summary(lesson: dict[str, Any]):
    """Print formatted lesson summary."""
    network_meta = lesson.get("network", {})

    print(f"Lesson: {network_meta.get('lesson_id', 'unknown')}")
    print(f"  Agent: {lesson.get('_agent', 'unknown')}")
    print(f"  Category: {lesson.get('_category', 'unknown')}")
    print(f"  Confidence: {network_meta.get('confidence', 0.0):.2f}")
    print(f"  Adoptions: {network_meta.get('adoption_count', 0)}")
    print(f"  Success Rate: {network_meta.get('success_rate', 'N/A')}")
    print(f"  Created: {network_meta.get('created', 'unknown')}")
    print(f"  File: {lesson.get('_file', 'unknown')}")


def main():
    import click

    @click.group()
    @click.option("--agent", default="agent", help="Current agent name")
    @click.option(
        "--network-dir",
        type=click.Path(),
        default=str(Path.home() / ".gptme" / "network"),
        help="Network repository directory",
    )
    @click.option(
        "--lessons-dir",
        type=click.Path(),
        default=str(Path(__file__).parent.parent.parent / "lessons"),
        help="Local lessons directory",
    )
    @click.pass_context
    def cli(ctx, agent, network_dir, lessons_dir):
        """Review network lessons."""
        ctx.ensure_object(dict)
        ctx.obj["agent"] = agent
        ctx.obj["network_dir"] = Path(network_dir)
        ctx.obj["lessons_dir"] = Path(lessons_dir)

    @cli.command("list")
    @click.option("--verbose", "-v", is_flag=True, help="Show detailed information")
    @click.pass_context
    def list_cmd(ctx, verbose):
        """List network lessons."""
        network_dir = ctx.obj["network_dir"]
        agent = ctx.obj["agent"]

        lessons = list_network_lessons(network_dir, agent)

        if not lessons:
            print("No lessons available from other agents")
            return

        print(f"Found {len(lessons)} lessons from network:\n")

        for lesson in lessons:
            print_lesson_summary(lesson)
            print()

    @cli.command()
    @click.argument("lesson_id")
    @click.option(
        "--preview-lines", type=int, default=20, help="Number of preview lines"
    )
    @click.pass_context
    def show(ctx, lesson_id, preview_lines):
        """Show lesson details."""
        network_dir = ctx.obj["network_dir"]
        lessons_dir = ctx.obj["lessons_dir"]
        agent = ctx.obj["agent"]

        lessons = list_network_lessons(network_dir, agent)

        # Find lesson by ID
        target_lesson = None
        for lesson in lessons:
            network_meta = lesson.get("network", {})
            if network_meta.get("lesson_id") == lesson_id:
                target_lesson = lesson
                break

        if not target_lesson:
            print(f"Lesson not found: {lesson_id}")
            sys.exit(1)

        # Show metadata
        print_lesson_summary(target_lesson)
        print()

        # Show comparison with local
        comparison = compare_with_local(target_lesson, lessons_dir)
        print("Comparison:")
        print(f"  Exists locally: {comparison['exists_locally']}")
        if comparison["exists_locally"]:
            print(f"  Local path: {comparison['local_path']}")
        print(f"  Conflict: {comparison['conflict']}")
        print(f"  Recommendation: {comparison['recommendation']}")
        if "reason" in comparison:
            print(f"  Reason: {comparison['reason']}")
        print()

        # Show preview
        lesson_file = network_dir / target_lesson["_file"]
        print("Preview:")
        print("-" * 40)
        print(show_lesson_preview(lesson_file, preview_lines))

    @cli.command()
    @click.option(
        "--min-confidence", type=float, default=0.7, help="Minimum confidence threshold"
    )
    @click.option("--min-adoption", type=int, default=0, help="Minimum adoption count")
    @click.pass_context
    def recommend(ctx, min_confidence, min_adoption):
        """Recommend lessons."""
        network_dir = ctx.obj["network_dir"]
        lessons_dir = ctx.obj["lessons_dir"]
        agent = ctx.obj["agent"]

        lessons = list_network_lessons(network_dir, agent)
        recommendations = recommend_lessons(
            lessons, lessons_dir, min_confidence, min_adoption
        )

        if not recommendations:
            print("No lessons recommended for adoption")
            return

        print(f"Found {len(recommendations)} recommended lessons:\n")

        for rec in recommendations:
            print_lesson_summary(rec["lesson"])
            print(f"  Recommendation: {rec['comparison']['recommendation']}")
            print(f"  Rationale: {rec['rationale']}")
            print()

    cli()


if __name__ == "__main__":
    main()
