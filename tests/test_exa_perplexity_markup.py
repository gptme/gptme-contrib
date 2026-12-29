"""Regression tests ensuring scripts/exa.py and scripts/perplexity.py do not parse untrusted text as Rich markup."""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from rich.console import Console

ROOT = Path(__file__).resolve().parent.parent
EXA_PATH = ROOT / "scripts" / "exa.py"
PERPLEXITY_PATH = ROOT / "scripts" / "perplexity.py"


def _load_script(
    name: str,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stubs: dict[str, types.ModuleType],
) -> types.ModuleType:
    for mod_name, stub in stubs.items():
        if mod_name not in sys.modules:
            monkeypatch.setitem(sys.modules, mod_name, stub)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def exa_mod(monkeypatch: pytest.MonkeyPatch):
    exa_stub = types.ModuleType("exa_py")
    exa_stub.Exa = MagicMock()  # type: ignore[attr-defined]
    mod = _load_script("exa_markup_test", EXA_PATH, monkeypatch, {"exa_py": exa_stub})
    buf = StringIO()
    test_console = Console(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr(mod, "console", test_console)
    return mod, buf


@pytest.fixture
def perplexity_mod(monkeypatch: pytest.MonkeyPatch):
    openai_stub = types.ModuleType("openai")
    openai_stub.OpenAI = MagicMock()  # type: ignore[attr-defined]
    mod = _load_script(
        "perplexity_markup_test", PERPLEXITY_PATH, monkeypatch, {"openai": openai_stub}
    )
    buf = StringIO()
    test_console = Console(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr(mod, "console", test_console)
    return mod, buf


def test_exa_search_prints_untrusted_markup_literally(
    exa_mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, buf = exa_mod
    answer_text = "Result with [/bold] and [red]unclosed"
    title_text = "Doc [/italic] [1]"
    url_text = "https://example.com/[/blue]?a=[0]"

    fake_exa = MagicMock()
    fake_exa.search.return_value = mod.SearchResult(
        answer=answer_text,
        sources=[{"title": title_text, "url": url_text}],
        query="q",
    )
    monkeypatch.setattr(mod, "ExaSearch", lambda: fake_exa)

    res = CliRunner().invoke(mod.cli, ["search", "q"])
    assert res.exit_code == 0, res.exception
    out = buf.getvalue()
    assert answer_text in out
    assert title_text in out
    assert url_text in out


def test_exa_search_error_with_markup_does_not_crash(
    exa_mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, buf = exa_mod
    err_msg = "API failed: [/bold] [red]unexpected"

    fake_exa = MagicMock()
    fake_exa.search.side_effect = RuntimeError(err_msg)
    monkeypatch.setattr(mod, "ExaSearch", lambda: fake_exa)
    monkeypatch.setattr(logging.getLogger(), "level", logging.DEBUG)

    res = CliRunner().invoke(mod.cli, ["-v", "search", "q"])
    assert res.exit_code == 1
    assert res.exception is None or isinstance(res.exception, SystemExit)
    out = buf.getvalue()
    assert err_msg in out
    assert "Traceback (most recent call last):" in out


def test_exa_answer_prints_untrusted_markup_literally(
    exa_mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, buf = exa_mod
    answer_text = "Direct answer [/bold] [cyan]literal"

    fake_exa = MagicMock()
    fake_exa.client.answer.return_value = object()
    fake_exa._extract_answer_text.return_value = answer_text
    monkeypatch.setattr(mod, "ExaSearch", lambda: fake_exa)

    res = CliRunner().invoke(mod.cli, ["answer", "q"])
    assert res.exit_code == 0, res.exception
    assert answer_text in buf.getvalue()


def test_exa_answer_error_with_markup_does_not_crash(
    exa_mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, buf = exa_mod
    err_msg = "Answer failed: [/bold] [yellow]bad"

    fake_exa = MagicMock()
    fake_exa.client.answer.side_effect = RuntimeError(err_msg)
    monkeypatch.setattr(mod, "ExaSearch", lambda: fake_exa)

    res = CliRunner().invoke(mod.cli, ["answer", "q"])
    assert res.exit_code == 1
    assert res.exception is None or isinstance(res.exception, SystemExit)
    assert err_msg in buf.getvalue()


def test_perplexity_search_prints_untrusted_markup_literally(
    perplexity_mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, buf = perplexity_mod
    answer_text = "Perplexity answer [/bold] [green]text"
    source_url = "https://example.com/[/bold]/[1]"

    fake_pplx = MagicMock()
    fake_pplx.search.return_value = mod.SearchResult(
        answer=answer_text,
        sources=[source_url],
        query="q",
    )
    monkeypatch.setattr(mod, "PerplexitySearch", lambda: fake_pplx)

    res = CliRunner().invoke(mod.cli, ["search", "q"])
    assert res.exit_code == 0, res.exception
    out = buf.getvalue()
    assert answer_text in out
    assert source_url in out
