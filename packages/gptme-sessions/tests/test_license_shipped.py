"""The MIT license text must ship in the sdist and wheel (dist-info/licenses)."""

from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parents[1]


def test_license_file_next_to_pyproject() -> None:
    # hatchling only auto-includes LICENSE* from the project dir, not the repo root.
    lic = PKG_ROOT / "LICENSE"
    assert lic.is_file(), (
        "packages/gptme-sessions/LICENSE missing: built dists ship no license text"
    )
    assert "MIT License" in lic.read_text()
