"""The voice server's own venv must not leak into delegated gptme subagents."""

import asyncio
import os
import sys

import gptme_voice.realtime.tool_bridge as tool_bridge
import pytest
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


def _make_executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _dispatch(monkeypatch, tmp_path) -> tuple[tuple[str, ...], dict[str, str]]:
    """Run one fast-mode dispatch and return (cmd, env) at the spawn boundary."""
    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []

    async def exercise():
        async def fake_spawn(*args, **kwargs):
            seen.append((args, kwargs["env"]))
            # Stop at the spawn boundary: the argv/env handed to Popen is the contract.
            raise FileNotFoundError("test stops before exec")

        monkeypatch.delenv("GPTME_VOICE_SUBAGENT_PATH", raising=False)
        monkeypatch.setattr(tool_bridge, "_spawn_subagent", fake_spawn)
        bridge = GptmeToolBridge(workspace=str(tmp_path))
        await bridge._execute("Look up a release", mode="fast")

    asyncio.run(exercise())
    assert len(seen) == 1
    return seen[0]


@pytest.mark.parametrize("server_venv", [True, False])
def test_execute_strips_only_the_servers_own_venv_from_subagent_env(
    monkeypatch, tmp_path, server_venv
) -> None:
    other_venv = tmp_path / "project-venv"
    other_venv.mkdir()
    venv = sys.prefix if server_venv else str(other_venv)
    venv_bin = os.path.join(venv, "bin")
    # PATH entries live under tmp_path so none of them can collide with the
    # running interpreter's own prefix (e.g. sys.prefix == "/usr").
    server_bin = _make_executable_dir(tmp_path / "server-bin")
    other_bin = tmp_path / "other-bin"
    other_bin.mkdir()
    monkeypatch.setenv("VIRTUAL_ENV", venv)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([venv_bin, str(server_bin), str(other_bin)])
    )

    _, env = _dispatch(monkeypatch, tmp_path)

    if server_venv:
        assert "VIRTUAL_ENV" not in env
        assert env["PATH"].split(os.pathsep) == [str(server_bin), str(other_bin)]
    else:
        assert env["VIRTUAL_ENV"] == venv
        assert env["PATH"].split(os.pathsep)[0] == venv_bin


def test_a_subagent_in_the_servers_own_venv_is_resolved_before_stripping(
    monkeypatch, tmp_path
) -> None:
    """Single-venv deployment: gptme lives only in the venv whose bin is stripped.

    Without resolving the binary first, the child's stripped PATH can no longer
    find ``gptme`` and every delegated lookup fails (exit 127 / FileNotFoundError).
    """
    server_venv = tmp_path / "server-venv"
    gptme = _make_executable(server_venv / "bin" / "gptme")
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setattr(sys, "prefix", str(server_venv))
    monkeypatch.setenv("VIRTUAL_ENV", str(server_venv))
    monkeypatch.setenv("PATH", os.pathsep.join([str(gptme.parent), str(empty_bin)]))

    cmd, env = _dispatch(monkeypatch, tmp_path)

    assert "VIRTUAL_ENV" not in env
    assert str(gptme.parent) not in env["PATH"].split(os.pathsep)
    assert str(gptme) in cmd
    assert "gptme" not in cmd


def test_a_server_venv_gptme_is_pinned_when_another_gptme_remains_on_path(
    monkeypatch, tmp_path
) -> None:
    """Stripping the venv must not silently switch to another gptme on PATH.

    Production PATH is ``<venv>/bin:...:~/.local/bin:/usr/local/bin``. After
    ``_subagent_env`` drops the venv bin, a later install is still visible.
    Returning the bare name would exec that other binary.
    """
    server_venv = tmp_path / "server-venv"
    venv_gptme = _make_executable(server_venv / "bin" / "gptme")
    other_gptme = _make_executable(tmp_path / "other-bin" / "gptme")
    monkeypatch.setattr(sys, "prefix", str(server_venv))
    monkeypatch.setenv("VIRTUAL_ENV", str(server_venv))
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(venv_gptme.parent), str(other_gptme.parent)])
    )

    cmd, env = _dispatch(monkeypatch, tmp_path)

    assert "VIRTUAL_ENV" not in env
    assert str(venv_gptme.parent) not in env["PATH"].split(os.pathsep)
    assert str(other_gptme.parent) in env["PATH"].split(os.pathsep)
    assert str(venv_gptme) in cmd
    assert str(other_gptme) not in cmd
    assert "gptme" not in cmd


def _make_executable_dir(path):
    path.mkdir()
    _make_executable(path / "gptme")
    return path
