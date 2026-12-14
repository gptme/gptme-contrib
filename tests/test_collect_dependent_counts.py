"""Tests for scripts/collect-dependent-counts.py.

The counter must match the ``--dependent-repo`` semantics in
``gptme_dashboard.codesize_section``: each workspace contributes at most one
dependent per package, no matter how many of its manifests declare it.
"""

from __future__ import annotations

import importlib.util
import json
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


def test_a_workspace_counts_a_self_declaration_like_the_collector(
    tmp_path: Path,
) -> None:
    """A manifest depending on its own name still counts, as in --dependent-repo.

    ``collect_codesize_section`` unions the manifests' dependencies without
    discarding self-declarations, so the scanner must not discard them either —
    otherwise the two modes disagree on the ``Upstream`` threshold.
    """
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "packages/a/pyproject.toml",
        '[project]\nname = "a"\ndependencies = ["a", "gptodo"]\n',
    )

    counts = module.count_workspace(workspace)

    assert counts["a"] == 1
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


def test_refuses_to_publish_when_the_filter_resolves_to_nothing(
    tmp_path: Path, capsys
) -> None:
    """An unusable --filter-to must not fall back to unfiltered counts."""
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "pyproject.toml",
        '[project]\nname = "root"\ndependencies = ["gptodo", "third-party-thing"]\n',
    )
    not_a_checkout = tmp_path / "empty"
    not_a_checkout.mkdir()

    exit_code = module.main(
        [
            "--workspace",
            str(workspace),
            "--filter-to",
            str(not_a_checkout),
            "--output",
            str(tmp_path / "out.json"),
        ]
    )

    assert exit_code == 1
    assert "refusing to publish unfiltered counts" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_refuses_to_publish_when_nothing_was_scanned(tmp_path: Path, capsys) -> None:
    """A mistyped --workspace must not publish an authoritative empty scan."""
    module = _load_script()
    checkout = tmp_path / "checkout"
    _write(checkout / "pyproject.toml", '[project]\nname = "gptodo"\n')
    missing = tmp_path / "does-not-exist"

    exit_code = module.main(
        [
            "--workspace",
            str(missing),
            "--filter-to",
            str(checkout),
            "--output",
            str(tmp_path / "out.json"),
        ]
    )

    assert exit_code == 1
    assert "no workspace was scanned" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_keeps_only_packages_declared_in_the_filter_checkout(tmp_path: Path) -> None:
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "pyproject.toml",
        '[project]\nname = "root"\ndependencies = ["gptodo", "third-party-thing"]\n',
    )
    checkout = tmp_path / "checkout"
    _write(checkout / "pyproject.toml", '[project]\nname = "gptodo"\n')

    exit_code = module.main(
        [
            "--workspace",
            str(workspace),
            "--filter-to",
            str(checkout),
            "--output",
            str(tmp_path / "out.json"),
        ]
    )

    assert exit_code == 0
    assert json.loads((tmp_path / "out.json").read_text())["counts"] == {"gptodo": 1}


def test_refuses_to_publish_when_the_filter_has_only_nameless_manifests(
    tmp_path: Path, capsys
) -> None:
    """A uv workspace root with no [project].name must not make an empty allow-list."""
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "pyproject.toml",
        '[project]\nname = "root"\ndependencies = ["gptodo"]\n',
    )
    checkout = tmp_path / "checkout"
    _write(checkout / "pyproject.toml", "[tool.uv.workspace]\nmembers = []\n")

    exit_code = module.main(
        [
            "--workspace",
            str(workspace),
            "--filter-to",
            str(checkout),
            "--output",
            str(tmp_path / "out.json"),
        ]
    )

    assert exit_code == 1
    assert "refusing to publish unfiltered counts" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_a_repeated_workspace_is_counted_once(tmp_path: Path) -> None:
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "pyproject.toml",
        '[project]\nname = "root"\ndependencies = ["gptodo"]\n',
    )
    checkout = tmp_path / "checkout"
    _write(checkout / "pyproject.toml", '[project]\nname = "gptodo"\n')

    exit_code = module.main(
        [
            "--workspace",
            str(workspace),
            "--workspace",
            str(workspace),
            "--filter-to",
            str(checkout),
            "--output",
            str(tmp_path / "out.json"),
        ]
    )

    assert exit_code == 0
    out = json.loads((tmp_path / "out.json").read_text())
    assert out["repos_scanned"] == 1
    assert out["counts"] == {"gptodo": 1}


def test_publishes_dev_only_dependents_from_whole_manifests(tmp_path: Path) -> None:
    """The publishing script uses the same manifest contract as the dashboard."""
    module = _load_script()
    workspace = tmp_path / "workspace"
    _write(
        workspace / "pyproject.toml",
        "[dependency-groups]\n"
        'dev = ["gptodo", "third-party-thing", {include-group = "lint"}]\n'
        'lint = ["gptme_rag>=1"]\n'
        '[tool.uv]\ndev-dependencies = ["gptme-dashboard"]\n',
    )
    _write(
        workspace / "packages/a/pyproject.toml",
        '[project]\nname = "a"\ndependencies = ["gptodo"]\n',
    )
    checkout = tmp_path / "checkout"
    for name in ("gptodo", "gptme-rag", "gptme-dashboard"):
        _write(
            checkout / f"packages/{name}/pyproject.toml",
            f'[project]\nname = "{name}"\n',
        )
    output = tmp_path / "out.json"

    assert (
        module.main(
            [
                "--workspace",
                str(workspace),
                "--filter-to",
                str(checkout),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(output.read_text()) == {
        "repos_scanned": 1,
        "counts": {"gptodo": 1, "gptme-rag": 1, "gptme-dashboard": 1},
    }
