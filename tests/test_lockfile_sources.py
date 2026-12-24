"""Regenerating test extras must not move general packages to the torch index."""

from pathlib import Path

import pytest
import tomllib

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["filelock", "numpy"])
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
