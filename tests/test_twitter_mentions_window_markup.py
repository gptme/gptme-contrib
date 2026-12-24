"""An invalid TWITTER_MENTIONS_MAX_AGE_HOURS is shown verbatim (gptme/gptme-contrib#3724)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from rich.console import Console

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "twitter" / "mentions_window.py"
)


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "mentions_window_markup_test", MODULE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("raw", ["[blue]48h", "-[bold]1"])
def test_invalid_value_with_markup_is_printed_literally(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    module = _load_module()
    console = Console(record=True, width=200)
    monkeypatch.setattr(module, "console", console)
    monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", raw)

    assert module.mentions_window() == {}
    assert repr(raw) in console.export_text()
