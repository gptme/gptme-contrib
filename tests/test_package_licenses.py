"""Published packages must carry the MIT license text and metadata.

hatchling only auto-includes ``LICENSE*`` from the project directory, not the
monorepo root, so a package without its own copy ships no license text.

One root test rather than a copy per package: same-named test modules in
packages without ``tests/__init__.py`` collide in the mypy pre-commit hook.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import tomllib

ROOT = Path(__file__).resolve().parents[1]

PACKAGES = [
    "aw-watcher-agent",
    "gptme-rag",
    "gptme-redact",
    "gptme-wisdom",
    "gptme-wisdom-mcp",
    "gptodo",
]


@pytest.mark.parametrize("package", PACKAGES)
def test_package_ships_root_license(package: str) -> None:
    license_file = ROOT / "packages" / package / "LICENSE"
    assert license_file.is_file(), f"{license_file} missing: dists ship no license text"
    assert license_file.read_bytes() == (ROOT / "LICENSE").read_bytes()


@pytest.mark.parametrize("package", PACKAGES)
def test_package_declares_mit_license(package: str) -> None:
    pyproject = ROOT / "packages" / package / "pyproject.toml"
    assert tomllib.loads(pyproject.read_text())["project"].get("license") == "MIT"
