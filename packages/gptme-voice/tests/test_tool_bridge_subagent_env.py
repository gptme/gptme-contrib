"""The voice server's own venv must not leak into delegated gptme subagents."""

import asyncio
import os
import sys

import gptme_voice.realtime.tool_bridge as tool_bridge
import pytest
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


@pytest.mark.parametrize("server_venv", [True, False])
def test_execute_strips_only_the_servers_own_venv_from_subagent_env(
    monkeypatch, tmp_path, server_venv
) -> None:
    other_venv = tmp_path / "project-venv"
    other_venv.mkdir()
    venv = sys.prefix if server_venv else str(other_venv)
    venv_bin = os.path.join(venv, "bin")
    monkeypatch.setenv("VIRTUAL_ENV", venv)
    monkeypatch.setenv("PATH", os.pathsep.join([venv_bin, "/usr/bin", "/bin"]))
    seen_env: list[dict[str, str]] = []

    async def exercise():
        async def fake_spawn(*args, **kwargs):
            seen_env.append(kwargs["env"])
            # Stop at the spawn boundary: the env handed to Popen is the contract.
            raise FileNotFoundError("test stops before exec")

        monkeypatch.setattr(tool_bridge, "_spawn_subagent", fake_spawn)
        bridge = GptmeToolBridge(workspace=str(tmp_path))
        await bridge._execute("Look up a release", mode="fast")

    asyncio.run(exercise())
    assert len(seen_env) == 1
    env = seen_env[0]
    if server_venv:
        assert "VIRTUAL_ENV" not in env
        assert env["PATH"].split(os.pathsep) == ["/usr/bin", "/bin"]
    else:
        assert env["VIRTUAL_ENV"] == venv
        assert env["PATH"].split(os.pathsep)[0] == venv_bin
