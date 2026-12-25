"""Task files that are in the workspace but not on the dashboard, and why."""

from pathlib import Path

import yaml
from gptme_agent_utils.frontmatter import split_frontmatter


def _problem(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "cannot be read"
    try:
        frontmatter, _ = split_frontmatter(text)
    except ValueError:
        if text.lstrip("\ufeff").startswith("---"):
            return "frontmatter is not closed with ---"
        return "no frontmatter"
    try:
        parsed = yaml.safe_load(frontmatter)
    except yaml.MarkedYAMLError as e:
        # +2: marks count from 0, and the opening fence is line 1 of the file.
        line = f", line {e.problem_mark.line + 2}" if e.problem_mark else ""
        return f"frontmatter is not valid YAML{line}"
    except yaml.YAMLError:
        return "frontmatter is not valid YAML"
    except ValueError as e:  # well-formed YAML, such as ``created: 2026-02-30``
        return f"frontmatter has an impossible value ({e})"
    if not parsed:
        return "empty frontmatter"
    if not isinstance(parsed, dict):
        return "frontmatter is not key: value fields"
    return "could not be loaded"  # readable here, but not for gptodo


def scan_skipped_tasks(store_dirs: list[tuple[str, Path]], tasks: list[dict]) -> list[dict]:
    """List the task files in *store_dirs* that *tasks* does not contain.

    Only those are read again, so a workspace without broken files pays nothing.
    Returns dicts with ``name`` (``tasks/file.md``, or ``store:file.md`` for a named store) and ``reason``.
    """
    shown = {(t["store"], t["id"]) for t in tasks}
    return [
        {
            "name": f"{store}:{path.name}" if store else f"tasks/{path.name}",
            "reason": _problem(path),
        }
        for store, tasks_dir in store_dirs
        for path in sorted(tasks_dir.glob("*.md"))
        if path.name.lower() not in ("readme.md", "index.md") and (store, path.stem) not in shown
    ]
