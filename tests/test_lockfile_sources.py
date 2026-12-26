"""Regenerating test extras must not move general packages to the torch index."""

from pathlib import Path

import pytest
import tomllib

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["filelock", "jinja2", "markupsafe", "numpy"])
def test_general_packages_stay_on_pypi(name: str) -> None:
    # Inspect the real input to locked workspace installs, not a synthetic
    # fixture: re-locking test extras previously moved filelock's registry.
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages = [package for package in lock["package"] if package["name"] == name]
    assert packages
    assert all(
        package["source"] == {"registry": "https://pypi.org/simple"}
        for package in packages
    )


def test_torch_keeps_its_cpu_index() -> None:
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert manifest["tool"]["uv"]["sources"]["torch"] == {"index": "pytorch-cpu"}


def test_every_registry_file_has_a_hash() -> None:
    # The PyTorch index lists some general packages without hashes. uv locks
    # those as they are, and then installs whatever the index serves.
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    unhashed = {
        f"{package['name']} {package['version']} ({package['source']['registry']})"
        for package in lock["package"]
        if "registry" in package["source"]
        for file in [*package.get("wheels", []), package.get("sdist")]
        if file is not None and "hash" not in file
    }
    assert not unhashed, (
        "locked without a hash; pin to PyPI in [tool.uv.sources] and list in the "
        f"dev group: {sorted(unhashed)}"
    )
