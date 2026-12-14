"""Declared gptme.plugins entry points must resolve, not silently disappear."""

import sys
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
SOURCES = sorted(PLUGINS.glob("*/src"))
LOCAL_PACKAGES = {path.name for src in SOURCES for path in src.iterdir()}


def _targets() -> list:
    targets = []
    for pyproject in sorted(PLUGINS.glob("*/pyproject.toml")):
        project = tomllib.loads(pyproject.read_text())["project"]
        for name, target in (
            project.get("entry-points", {}).get("gptme.plugins", {}).items()
        ):
            targets.append(
                pytest.param(name, target, id=f"{pyproject.parent.name}:{name}")
            )
    return targets


@pytest.mark.parametrize(("name", "target"), _targets())
def test_entry_point_target_resolves(name: str, target: str, monkeypatch) -> None:
    # Resolve this checkout, including sibling-plugin imports, without requiring
    # editable installs of every plugin. Use the actual entry-point resolver.
    for src in SOURCES:
        monkeypatch.syspath_prepend(str(src))
    entry_point = EntryPoint(name=name, value=target, group="gptme.plugins")
    try:
        assert entry_point.load() is not None, f"{target} exported None"
    except ModuleNotFoundError as exc:
        # Missing plugin modules or gptme APIs are defects, not optional deps.
        package = (exc.name or "").split(".")[0]
        if package and package not in LOCAL_PACKAGES | {"gptme"}:
            pytest.skip(f"{target}: optional dependency missing: {exc.name}")
        raise


def test_entry_points_were_found() -> None:
    assert _targets(), "no plugin entry points found; resolution guard is vacuous"
