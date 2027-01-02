"""Regression tests for numeric environment variable parsing in gptme_review."""

from __future__ import annotations

import contextlib
import importlib

import pytest
from gptme_review import execution_lock as execution_lock_mod
from gptme_review import lifecycle, panel, writer
from gptme_review.sweep import sweep_identity


@pytest.fixture
def reload_panel(monkeypatch: pytest.MonkeyPatch):
    """Reload ``gptme_review.panel`` with custom env vars and restore afterwards."""

    def _reload(**env: str) -> object:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(panel)

    yield _reload
    monkeypatch.undo()
    importlib.reload(panel)


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not-a-float", "0", "-5", "nan", "inf", "-inf"],
)
def test_panel_timeout_invalid_env_falls_back_to_default(
    reload_panel, raw: str
) -> None:
    mod = reload_panel(AI_REVIEW_PANEL_TIMEOUT_S=raw)
    assert mod.PANEL_TIMEOUT_S == 420.0


def test_panel_timeout_valid_env_is_parsed(reload_panel) -> None:
    mod = reload_panel(AI_REVIEW_PANEL_TIMEOUT_S=" 123.5 ")
    assert mod.PANEL_TIMEOUT_S == 123.5


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not-an-int", "-1", "12.5"],
)
def test_primary_daily_max_invalid_env_falls_back_to_default(
    reload_panel, raw: str
) -> None:
    mod = reload_panel(AI_REVIEW_PANEL_PRIMARY_DAILY_MAX=raw)
    assert mod.PRIMARY_DAILY_MAX == 120


@pytest.mark.parametrize(("raw", "expected"), [("0", 0), (" 50 ", 50)])
def test_primary_daily_max_valid_env_is_parsed(
    reload_panel, raw: str, expected: int
) -> None:
    mod = reload_panel(AI_REVIEW_PANEL_PRIMARY_DAILY_MAX=raw)
    assert mod.PRIMARY_DAILY_MAX == expected


def _run_review_main_capturing_timeout(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> tuple[int, list[float]]:
    monkeypatch.setenv("AI_REVIEW_RUN_TIMEOUT_S", raw)
    captured: list[float] = []

    class _FakeRun:
        def configure(
            self, config: dict[str, object], timeout_s: float | None = None
        ) -> None:
            val = config["run_timeout_s"]
            assert isinstance(val, float)
            captured.append(val)

        def stage(self, name: str, **coordinates: object) -> None:
            pass

    monkeypatch.setattr(lifecycle, "current_run", lambda: _FakeRun())
    monkeypatch.setattr(
        execution_lock_mod,
        "execution_lock",
        lambda repo, number: contextlib.nullcontext(False),
    )
    bound = writer.bind_io(writer.default_io(sweep_identity("test-bot", "test-ns")))
    rc = bound.review_main(["owner/repo", "1"])
    return rc, captured


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not-a-float", "0", "-10", "nan", "inf", "-inf"],
)
def test_review_main_invalid_run_timeout_env_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    rc, captured = _run_review_main_capturing_timeout(monkeypatch, raw)
    assert rc == writer.EXIT_DEFERRED
    assert captured == [1800.0]


def test_review_main_valid_run_timeout_env_is_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rc, captured = _run_review_main_capturing_timeout(monkeypatch, " 900.5 ")
    assert rc == writer.EXIT_DEFERRED
    assert captured == [900.5]


@pytest.mark.parametrize("raw", ["", "   ", "not-a-float"])
def test_review_main_invalid_run_timeout_env_does_not_crash_help(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("AI_REVIEW_RUN_TIMEOUT_S", raw)
    bound = writer.bind_io(writer.default_io(sweep_identity("test-bot", "test-ns")))
    with pytest.raises(SystemExit) as exc_info:
        bound.review_main(["--help"])
    assert exc_info.value.code == 0
