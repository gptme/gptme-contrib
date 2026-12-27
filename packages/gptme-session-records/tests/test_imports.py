"""The records package imports on its own; its behaviour is tested in gptme-sessions/tests."""

import ast
import importlib
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

from packaging.requirements import Requirement
from packaging.version import Version

import gptme_session_records
from gptme_sessions import _moved


def test_reader_dependency_requires_the_split_release() -> None:
    packages = Path(__file__).resolve().parents[2]
    records = tomllib.loads((packages / "gptme-session-records/pyproject.toml").read_text())
    reader = tomllib.loads((packages / "gptme-sessions/pyproject.toml").read_text())
    requirement = next(
        Requirement(dep)
        for dep in records["project"]["dependencies"]
        if Requirement(dep).name == "gptme-sessions"
    )
    # 0.2.0 ships real ledger modules instead of installing the alias finder.
    assert "0.2.0" not in requirement.specifier
    version = Version(reader["project"]["version"])
    assert version in requirement.specifier
    # The next minor may rename the private names this package imports.
    assert f"{version.major}.{version.minor + 1}.0" not in requirement.specifier


def test_private_reader_names_exist() -> None:
    """Also covers imports inside functions, which importing the modules does not run."""
    source = Path(gptme_session_records.__file__).parent
    used = {
        (node.module, alias.name)
        for path in source.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
        if node.module.split(".")[0] == "gptme_sessions"
        for alias in node.names
        if alias.name.startswith("_")
    }
    assert used, "no private reader names left: drop this test and the version bound"
    missing = [
        f"{module}.{name}"
        for module, name in sorted(used)
        if not hasattr(importlib.import_module(module), name)
    ]
    assert not missing, f"removed from gptme-sessions but used by the records package: {missing}"


def test_every_moved_module_imports() -> None:
    for name in sorted(_moved.MOVED):
        importlib.import_module(f"gptme_session_records.{name}")
