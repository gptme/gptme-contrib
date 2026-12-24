"""A PR typechecks the packages it changed plus the packages that import them."""

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from typecheck_dependents import with_dependents  # noqa: E402


def _package(root: Path, name: str, code: str = "") -> None:
    src = root / name / "src" / name.replace("-", "_")
    src.mkdir(parents=True)
    (src / "__init__.py").write_text(code)


def test_includes_direct_and_indirect_importers(tmp_path):
    _package(tmp_path, "pkg-base")
    _package(tmp_path, "pkg-mid", "def f():\n    from pkg_base.x import y\n")
    _package(tmp_path, "pkg-top", "import pkg_mid\n")
    _package(tmp_path, "pkg-other", "import json\n")

    assert with_dependents(["pkg-base"], tmp_path) == ["pkg-base", "pkg-mid", "pkg-top"]
    assert with_dependents(["pkg-top"], tmp_path) == ["pkg-top"]


def test_import_cycle_ends(tmp_path):
    _package(tmp_path, "pkg-a", "import pkg_b\n")
    _package(tmp_path, "pkg-b", "import pkg_a\n")

    assert with_dependents(["pkg-a"], tmp_path) == ["pkg-a", "pkg-b"]


def test_real_importer_is_found():
    assert "gptme-forum" in with_dependents(["gptme-agent-utils"], ROOT / "packages")


def test_workflow_typechecks_dependents():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/test-packages.yml").read_text()
    )
    steps = workflow["jobs"]["typecheck"]["steps"]
    run = next(s["run"] for s in steps if s.get("name") == "Run typecheck")
    assert "scripts/typecheck_dependents.py" in run
