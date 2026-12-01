"""The ``bobutils`` alias must be indistinguishable from ``gptme_agent_utils``."""

import importlib
import pkgutil
import subprocess
import sys
from pathlib import Path

import gptme_agent_utils
import pytest

MODULES = sorted(m.name for m in pkgutil.iter_modules(gptme_agent_utils.__path__))
SHIM_SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.mark.parametrize("name", MODULES)
def test_submodule_is_the_same_object(name):
    real = importlib.import_module(f"gptme_agent_utils.{name}")
    assert importlib.import_module(f"bobutils.{name}") is real
    assert getattr(importlib.import_module("bobutils"), name) is real


def test_string_monkeypatch_target_reaches_real_module(monkeypatch):
    from gptme_agent_utils import slugs

    monkeypatch.setattr("bobutils.slugs.slugify", lambda *a, **k: "patched")
    assert slugs.slugify("x") == "patched"


def test_source_checkout_without_installed_target():
    """-S drops site-packages: only the shim's own src dir is importable."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from bobutils.slugs import slugify; print(slugify('A B'))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code, str(SHIM_SRC)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "a-b"
