"""Tests for the gptme-moshi notification hooks."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from gptme_moshi.hooks import notify


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Capture notifications instead of spawning moshi-hook."""
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        notify, "_send", lambda binary, title, body: calls.append((binary, title, body))
    )
    return calls


@pytest.fixture
def moshi_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """moshi-hook installed, inside tmux, interactive chat."""
    monkeypatch.setattr(notify.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.delenv(notify.ENV_TOGGLE, raising=False)
    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setattr(notify, "_interactive", lambda: True)


def _manager(*messages: tuple[str, str]) -> Any:
    msgs = [SimpleNamespace(role=role, content=content) for role, content in messages]
    return SimpleNamespace(log=SimpleNamespace(messages=msgs))


def _run_turn_post(manager: Any) -> list[Any]:
    return list(notify.on_turn_post(manager))


@pytest.mark.usefixtures("moshi_env")
def test_turn_post_sends_last_assistant_message(sent: list) -> None:
    manager = _manager(("user", "fix it"), ("assistant", "Fixed.\n\nAll  tests pass."))
    assert _run_turn_post(manager) == []
    assert len(sent) == 1
    binary, title, body = sent[0]
    assert binary == "/bin/moshi-hook"
    assert title.endswith(": turn done")
    assert body == "Fixed. All tests pass."


@pytest.mark.usefixtures("moshi_env")
def test_turn_post_clips_long_body(sent: list) -> None:
    _run_turn_post(_manager(("assistant", "x" * 500)))
    assert len(sent[0][2]) == notify.MAX_BODY_CHARS
    assert sent[0][2].endswith("…")


@pytest.mark.usefixtures("moshi_env")
def test_turn_post_fallback_body(sent: list) -> None:
    _run_turn_post(_manager(("user", "hi")))
    assert sent[0][2] == "Waiting for your input"


@pytest.mark.usefixtures("moshi_env")
def test_turn_post_skipped_when_non_interactive(
    sent: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "_interactive", lambda: False)
    _run_turn_post(_manager(("assistant", "done")))
    assert sent == []


@pytest.mark.usefixtures("moshi_env")
def test_outside_multiplexer_is_quiet(
    sent: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TMUX")
    _run_turn_post(_manager(("assistant", "done")))
    notify.on_turn_blocked(SimpleNamespace(kind="elicitation", summary="?", tool=None))
    assert sent == []


@pytest.mark.usefixtures("moshi_env")
def test_toggle_forces_outside_multiplexer(
    sent: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TMUX")
    monkeypatch.setenv(notify.ENV_TOGGLE, "1")
    _run_turn_post(_manager(("assistant", "done")))
    assert len(sent) == 1


@pytest.mark.usefixtures("moshi_env")
def test_toggle_disables(sent: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(notify.ENV_TOGGLE, "0")
    _run_turn_post(_manager(("assistant", "done")))
    assert sent == []


@pytest.mark.usefixtures("moshi_env")
def test_missing_binary_is_quiet(sent: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify.shutil, "which", lambda name: None)
    monkeypatch.setenv(notify.ENV_TOGGLE, "1")
    _run_turn_post(_manager(("assistant", "done")))
    assert sent == []


@pytest.mark.usefixtures("moshi_env")
def test_turn_blocked_confirmation(sent: list) -> None:
    notify.on_turn_blocked(
        SimpleNamespace(kind="confirmation", summary="rm -rf build/", tool="shell")
    )
    _, title, body = sent[0]
    assert title.endswith(": shell needs approval")
    assert body == "rm -rf build/"


@pytest.mark.usefixtures("moshi_env")
def test_turn_blocked_elicitation(sent: list) -> None:
    notify.on_turn_blocked(
        SimpleNamespace(kind="elicitation", summary="Which branch?", tool=None)
    )
    _, title, body = sent[0]
    assert title.endswith(": question for you")
    assert body == "Which branch?"


@pytest.mark.usefixtures("moshi_env")
def test_turn_blocked_ignores_interactivity(
    sent: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless run that blocks on a prompt still has someone to wake."""
    monkeypatch.setattr(notify, "_interactive", lambda: False)
    notify.on_turn_blocked(SimpleNamespace(kind="confirmation", summary="s", tool=None))
    assert sent[0][1].endswith(": approval needed")


def test_send_passes_body_after_separator(monkeypatch: pytest.MonkeyPatch) -> None:
    """A body starting with '-' must not be parsed as a moshi-hook flag."""
    calls: list[list[str]] = []

    class _Thread:
        def __init__(self, target: Any, **_: Any) -> None:
            self._target = target

        def start(self) -> None:
            self._target()

    monkeypatch.setattr(notify.threading, "Thread", _Thread)
    monkeypatch.setattr(notify.subprocess, "run", lambda args, **kw: calls.append(args))
    notify._send("/bin/moshi-hook", "t", "--error oops")
    assert calls[0][:2] == ["/bin/moshi-hook", "notify"]
    assert calls[0][-2:] == ["--", "--error oops"]


def test_send_swallows_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Thread:
        def __init__(self, target: Any, **_: Any) -> None:
            self._target = target

        def start(self) -> None:
            self._target()

    def _boom(*_: Any, **__: Any) -> None:
        raise OSError("no such daemon")

    monkeypatch.setattr(notify.threading, "Thread", _Thread)
    monkeypatch.setattr(notify.subprocess, "run", _boom)
    notify._send("/bin/moshi-hook", "t", "b")  # must not raise


def test_register_matches_installed_gptme(monkeypatch: pytest.MonkeyPatch) -> None:
    registered: list[Any] = []
    monkeypatch.setattr(
        notify, "register_hook", lambda **kw: registered.append(kw["hook_type"])
    )
    notify.register()
    assert notify.HookType.TURN_POST in registered
    expected_blocked = getattr(notify.HookType, "TURN_BLOCKED", None)
    if expected_blocked is None:
        assert len(registered) == 1
    else:
        assert registered == [notify.HookType.TURN_POST, expected_blocked]
