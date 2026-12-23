"""Path resolution for ``gptodo lint``.

An explicit lint path may name a task in a different repo than the configured
one (``GPTODO_TASKS_DIR`` / ``TASKS_REPO_ROOT``), and one run may mix files from
several repos. Resolving each argument to the file it really names, and the
schema and sibling-id lookup to the repo that holds that file, lives here rather
than in ``cli.py``: the CLI module is at its size limit, and this resolution is
self-contained enough to test on its own.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gptodo.utils import resolve_known_frontmatter_fields


class LintPathResolver:
    """Resolve ``gptodo lint`` arguments to files and their holding repo."""

    def __init__(self, repo_root: Path, tasks_dir: Path, explicit: bool) -> None:
        self.repo_root = repo_root
        self.tasks_dir = tasks_dir
        self.explicit = explicit
        self._contexts: dict[tuple[Path, Path], tuple[set[str], Any]] = {}

    @property
    def display_base(self) -> Path:
        """Base explicit paths are reported against; a sweep uses the repo root."""
        return Path.cwd() if self.explicit else self.repo_root

    def resolve(self, file: str) -> Path:
        """Return the file an argument names, without leaving the cwd tree."""
        path = Path(file)
        if path.is_absolute():
            return path
        if len(path.parts) > 1 and path.is_file():
            # An existing relative path wins: GPTODO_TASKS_DIR may name another
            # repo holding a same-named task. A bare name still means the task,
            # not a same-named file in cwd.
            return path.absolute()
        if str(path).startswith("tasks/"):
            return self.repo_root / path
        return self.tasks_dir / path

    def resolve_all(self, files: tuple[str, ...]) -> list[Path]:
        return [self.resolve(file) for file in files]

    def repo_context(self, path: Path) -> tuple[set[str], Any]:
        """Return (known_fields, task_exists) for the repo holding ``path``.

        Cached per repo: reading the pyproject and scanning the task tree are
        expensive and a normal run has one repo.
        """
        from gptodo.gate_watch import task_exists_lookup  # noqa: PLC0415

        tasks_dir, repo_root = self.tasks_dir, self.repo_root
        if self.explicit:
            holder = path.absolute().parent
            for candidate in (holder, *holder.parents):
                if candidate.name != "tasks":
                    continue
                # Only trust a "tasks" ancestor whose parent looks like a repo
                # root: a checkout that is itself named "tasks" would otherwise
                # rebind to the directory above it and lose its pyproject.
                root = candidate.parent
                if (root / ".git").exists() or (root / "pyproject.toml").is_file():
                    tasks_dir, repo_root = candidate, root
                    break
        key = (tasks_dir, repo_root)
        if key not in self._contexts:
            self._contexts[key] = (
                resolve_known_frontmatter_fields(repo_root),
                # The same lookup ``gate sweep`` uses for a bare ``waiting_for``
                # id, with the tree scanned once per repo instead of once per
                # waiting task.
                task_exists_lookup(tasks_dir),
            )
        return self._contexts[key]
