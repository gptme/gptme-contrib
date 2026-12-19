"""The publish LICENSE gate must only fire for packages that carry a LICENSE.

publish.yml builds one package per release tag. Only some packages ship a
package-local LICENSE; failing the build for the rest would block their
releases until each one is converted, and the maintainer would only find out
after pushing the tag (found in review of gptme/gptme-contrib#3428).

The gate is therefore opt-in: a package-local ``LICENSE*``/``COPYING*`` turns
it on for that package, and it then requires the built wheel and sdist to ship
that text.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/publish.yml"
STEP_NAME = "Verify dist contains LICENSE"
SDIST_ROOT = "gptme_x-0.1.0"


def _gate_script() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    step = next(
        s for s in workflow["jobs"]["build"]["steps"] if s.get("name") == STEP_NAME
    )
    run: str = step["run"]
    start = run.index("<<'PY'")
    end = run.rindex("PY")
    return run[start + len("<<'PY'") : end]


def _write_dist(dist: Path, *, with_license: bool) -> None:
    with zipfile.ZipFile(dist / "gptme_x-0.1.0-py3-none-any.whl", "w") as zf:
        zf.writestr("gptme_x/__init__.py", "")
        if with_license:
            zf.writestr("gptme_x-0.1.0.dist-info/licenses/LICENSE", "MIT\n")

    def _add(tf: tarfile.TarFile, name: str, data: bytes = b"") -> None:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with tarfile.open(dist / "gptme_x-0.1.0.tar.gz", "w:gz") as tf:
        _add(tf, f"{SDIST_ROOT}/PKG-INFO")
        if with_license:
            _add(tf, f"{SDIST_ROOT}/LICENSE", b"MIT\n")


def _run_gate(
    tmp_path: Path, *, package_license: bool, dist_license: bool
) -> subprocess.CompletedProcess[str]:
    """Run the workflow step's script against a synthetic package + dist."""
    pkg = tmp_path / "packages" / "gptme-x"
    dist = pkg / "dist"
    dist.mkdir(parents=True)
    if package_license:
        (pkg / "LICENSE").write_text("MIT\n")
    _write_dist(dist, with_license=dist_license)

    return subprocess.run(
        [sys.executable, "-c", _gate_script()],
        cwd=dist,
        env=dict(os.environ, PKG="gptme-x"),
        capture_output=True,
        text=True,
    )


def test_gate_passes_when_dist_ships_license(tmp_path: Path) -> None:
    result = _run_gate(tmp_path, package_license=True, dist_license=True)
    assert result.returncode == 0, result.stderr
    assert "Verified license files" in result.stdout


def test_gate_fails_when_package_has_license_but_dist_does_not(
    tmp_path: Path,
) -> None:
    result = _run_gate(tmp_path, package_license=True, dist_license=False)
    assert result.returncode != 0
    assert "ships no dist-info/licenses" in result.stderr


def test_gate_skips_packages_without_a_package_local_license(
    tmp_path: Path,
) -> None:
    """Regression: an unconditional gate blocks releases of unconverted packages."""
    result = _run_gate(tmp_path, package_license=False, dist_license=False)
    assert result.returncode == 0, result.stderr
    assert "skipping the dist license check" in result.stdout
