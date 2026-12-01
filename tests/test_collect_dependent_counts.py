"""Tests for scripts/collect-dependent-counts.py.

The counter must match the ``--dependent-repo`` semantics in
``gptme_dashboard.codesize_section``: each workspace contributes at most one
dependent per package, no matter how many of its manifests declare it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "collect-dependent-counts.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location("collect_dependent_counts", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_workspace_counts_each_package_once(tmp_path: Path) -> None:
    """Two manifests in one workspace depending on the same package add one."""
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "pyproject.toml",
        '[project]\nname = "root"\ndependencies = ["gptme-rag", "gptodo"]\n',
    )
    _write(
        workspace / "packages/a/pyproject.toml",
        '[project]\nname = "a"\ndependencies = ["gptme-rag"]\n',
    )
    _write(
        workspace / "packages/b/pyproject.toml",
        '[project]\nname = "b"\ndependencies = ["gptme_rag", "gptodo>=1"]\n',
    )

    counts = module.count_workspace(workspace)

    assert counts["gptme-rag"] == 1
    assert counts["gptodo"] == 1


def test_a_workspace_does_not_count_its_own_packages(tmp_path: Path) -> None:
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "packages/a/pyproject.toml",
        '[project]\nname = "a"\ndependencies = ["a", "gptodo"]\n',
    )

    counts = module.count_workspace(workspace)

    assert counts["a"] == 0
    assert counts["gptodo"] == 1


def test_separate_workspaces_each_add_one(tmp_path: Path) -> None:
    module = _load_script()
    first = tmp_path / "first"
    second = tmp_path / "second"
    for workspace in (first, second):
        _write(
            workspace / "pyproject.toml",
            '[project]\nname = "root"\ndependencies = ["gptodo"]\n',
        )

    assert module.count_workspace(first)["gptodo"] == 1
    assert module.count_workspace(second)["gptodo"] == 1
