"""Packages that use the ledger install it, outside a source checkout too.

In a checkout ``gptme_sessions._moved`` finds the sibling source directory, so a
consumer that forgets to declare ``gptme-session-records`` still passes its own
tests and only breaks when installed from a wheel (gptme/gptme-contrib#3328).
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import gptme_sessions
from gptme_sessions import _moved

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

PACKAGES = Path(__file__).resolve().parents[2]
RECORDS = "gptme-session-records"
# The reader resolves the moved modules itself; it must not depend on them.
PROVIDERS = {"gptme-sessions", RECORDS}


def _uses_ledger(source: str) -> bool:
    """True when the code imports a moved module, or names one for importlib."""
    moved_paths = {f"gptme_sessions.{name}" for name in _moved.MOVED}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module in moved_paths or (node.module or "").startswith(_moved.TARGET):
                return True
            if node.module == "gptme_sessions":
                for alias in node.names:
                    lazy = gptme_sessions._LAZY_EXPORTS.get(alias.name)
                    if alias.name in _moved.MOVED or (lazy and lazy[0] in _moved.MOVED):
                        return True
        elif isinstance(node, ast.Import):
            if any(a.name in moved_paths or a.name.startswith(_moved.TARGET) for a in node.names):
                return True
        elif isinstance(node, ast.Constant) and node.value in moved_paths:
            return True
    return False


def _ledger_consumers() -> list[str]:
    return sorted(
        pkg.name
        for pkg in PACKAGES.iterdir()
        if pkg.name not in PROVIDERS
        and (pkg / "pyproject.toml").is_file()
        and any(_uses_ledger(f.read_text(encoding="utf-8")) for f in (pkg / "src").rglob("*.py"))
    )


def _names(requirements: list[str]) -> set[str]:
    return {canonicalize_name(Requirement(req).name) for req in requirements}


def test_scan_finds_the_known_consumers() -> None:
    # Guards the scan itself: an empty result would make the next test vacuous.
    assert {"gptme-runloops", "gptme-dashboard"} <= set(_ledger_consumers())


@pytest.mark.parametrize("package", _ledger_consumers())
def test_ledger_consumer_declares_records(package: str) -> None:
    config = tomllib.loads((PACKAGES / package / "pyproject.toml").read_text(encoding="utf-8"))
    project = config["project"]
    # An optional import may be declared in an extra; whichever requirement set
    # brings in gptme-sessions has to bring in the ledger with it.
    groups = {"dependencies": project.get("dependencies", [])}
    groups.update(project.get("optional-dependencies", {}))
    with_sessions = {k for k, reqs in groups.items() if "gptme-sessions" in _names(reqs)}
    assert with_sessions, f"{package} imports gptme_sessions without declaring it"
    missing = {k for k in with_sessions if RECORDS not in _names(groups[k])}
    assert not missing, f"{package}: {sorted(missing)} need {RECORDS}"
    # Agent workspaces link single packages, so the root's sources do not apply there.
    assert config["tool"]["uv"]["sources"][RECORDS] == {"workspace": True}


def test_reader_does_not_depend_on_records() -> None:
    project = tomllib.loads((PACKAGES / "gptme-sessions/pyproject.toml").read_text())["project"]
    assert RECORDS not in _names(project["dependencies"])


def _run(*args: str | Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    return subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300
    )


def _check(*args: str | Path, cwd: Path) -> str:
    result = _run(*args, cwd=cwd)
    # Only uv dependency downloads may skip. Never hide build, resolver or
    # installed-import regressions behind a generic nonzero exit status.
    downloads = args[:2] == ("uv", "build") or args[:3] == ("uv", "pip", "install")
    if (
        result.returncode
        and downloads
        and any(
            message in result.stderr
            for message in ("client error (Connect)", "operation timed out", "network was disabled")
        )
    ):
        pytest.skip(f"uv dependency download unavailable: {result.stderr}")
    assert result.returncode == 0, f"{args}\n{result.stdout}\n{result.stderr}"
    return result.stdout


def _with_siblings(package: str) -> set[str]:
    """The package and every gptme-contrib package its dependencies reach."""
    found: set[str] = set()
    todo = {package}
    while todo:
        name = todo.pop()
        found.add(name)
        project = tomllib.loads((PACKAGES / name / "pyproject.toml").read_text())["project"]
        siblings = {n for n in _names(project["dependencies"]) if (PACKAGES / n).is_dir()}
        todo |= siblings - found
    return found


@pytest.fixture(scope="module")
def wheels(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("uv") is None:
        pytest.skip("needs uv to build wheels")
    if os.environ.get("UV_OFFLINE", "").lower() in {"1", "true"}:
        pytest.skip("wheel-install tests resolve dependencies from PyPI (UV_OFFLINE)")
    out = tmp_path_factory.mktemp("wheels")
    # The ledger is built even if no one asks for it, so a consumer that drops the
    # declaration fails on the import, not on a missing wheel.
    for package in sorted(_with_siblings("gptme-runloops") | {"gptme-sessions", RECORDS}):
        _check("uv", "build", "--wheel", "--out-dir", out, PACKAGES / package, cwd=out)
    return out


def _install(wheels: Path, env: Path, package: str) -> Path:
    """Install one built wheel; its siblings are only reachable as dependencies."""
    _check("uv", "venv", "--python", sys.executable, env, cwd=wheels)
    wheel = next(wheels.glob(f"{package.replace('-', '_')}-*.whl"))
    python = env / "bin" / "python"
    _check("uv", "pip", "install", "--python", python, "--find-links", wheels, wheel, cwd=wheels)
    return python


def test_reader_wheel_works_without_records(wheels: Path, tmp_path: Path) -> None:
    python = _install(wheels, tmp_path / "venv", "gptme-sessions")
    _check(python, "-c", "from gptme_sessions import read_transcript", cwd=tmp_path)
    cli = python.parent / "gptme-sessions"
    _check(cli, "transcript", "--help", cwd=tmp_path)
    absent = _run(python, "-c", "import gptme_sessions.store", cwd=tmp_path)
    assert "No module named 'gptme_sessions.store'" in absent.stderr
    record_command = _run(cli, "stats", cwd=tmp_path)
    assert record_command.returncode != 0
    assert RECORDS in record_command.stdout + record_command.stderr


def test_consumer_wheel_brings_the_ledger(wheels: Path, tmp_path: Path) -> None:
    python = _install(wheels, tmp_path / "venv", "gptme-runloops")
    code = (
        "import gptme_runloops.pm_bandit\n"
        "import gptme_sessions.store, gptme_session_records.store as new\n"
        "from gptme_sessions.post_session import post_session\n"
        "assert gptme_sessions.store is new\n"
        "assert 'site-packages' in new.__file__, new.__file__\n"
    )
    _check(python, "-c", code, cwd=tmp_path)
    _check(python.parent / "gptme-sessions", "stats", "--help", cwd=tmp_path)
    _check(python, "-m", "gptme_sessions.journal_path", "--help", cwd=tmp_path)


@pytest.mark.parametrize(
    "error",
    ["client error (Connect): dns error", "operation timed out", "network was disabled"],
)
def test_dependency_transport_failure_skips(monkeypatch, tmp_path: Path, error: str) -> None:
    monkeypatch.setitem(
        _check.__globals__, "_run", lambda *a, **kw: subprocess.CompletedProcess(a, 2, "", error)
    )
    with pytest.raises(pytest.skip.Exception, match="dependency download unavailable"):
        _check("uv", "build", cwd=tmp_path)
    with pytest.raises(pytest.skip.Exception, match="dependency download unavailable"):
        _check("uv", "pip", "install", cwd=tmp_path)


@pytest.mark.parametrize(
    ("command", "error"),
    [
        (("uv", "build"), "Failed to build: invalid project metadata"),
        (("uv", "pip", "install"), "No solution found: incompatible requirements"),
        (("python", "-c", "import broken"), "ImportError: operation timed out"),
        (("uv", "venv"), "operation timed out"),
    ],
)
def test_package_failures_do_not_skip(monkeypatch, tmp_path: Path, command, error: str) -> None:
    monkeypatch.setitem(
        _check.__globals__, "_run", lambda *a, **kw: subprocess.CompletedProcess(a, 2, "", error)
    )
    with pytest.raises(AssertionError, match=error):
        _check(*command, cwd=tmp_path)
