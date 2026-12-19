"""The records package imports on its own; its behaviour is tested in gptme-sessions/tests."""

import importlib
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

from packaging.requirements import Requirement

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
    assert reader["project"]["version"] in requirement.specifier


def test_every_moved_module_imports() -> None:
    for name in sorted(_moved.MOVED):
        importlib.import_module(f"gptme_session_records.{name}")
