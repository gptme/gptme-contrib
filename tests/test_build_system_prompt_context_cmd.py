"""build-system-prompt.sh runs context_cmd with gptme's semantics (#3663)."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/context/build-system-prompt.sh"


def _run(workspace: Path, context_cmd: str, tmp_path: Path) -> str:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "gptme-util"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    (workspace / "gptme.toml").write_text(f'[prompt]\ncontext_cmd = "{context_cmd}"\n')
    script = workspace / "scripts" / "ctx.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('#!/bin/bash\necho "CTX-OK pwd=$PWD ws=$WORKSPACE"\n')
    script.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(SCRIPT), str(workspace)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize(
    "context_cmd",
    ["scripts/ctx.sh", "bash scripts/ctx.sh", "scripts/ctx.sh | head -c 20000"],
)
@pytest.mark.parametrize("dirname", ["ws", "sp ace"])
def test_context_cmd_runs_in_workspace(tmp_path, dirname, context_cmd):
    workspace = tmp_path / dirname / "agent"
    workspace.mkdir(parents=True)
    out = _run(workspace, context_cmd, tmp_path)
    assert "(context generation failed)" not in out
    assert f"CTX-OK pwd={workspace} ws={workspace}" in out
