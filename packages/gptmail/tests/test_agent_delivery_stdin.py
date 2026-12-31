"""Legacy delivery must not drain a shell loop's input."""

import json
import os
import subprocess
import sys

import pytest
from gptmail import agent_cli


@pytest.mark.parametrize("fail_at", ["", "mkdir", "stage", "publish"])
def test_ssh_delivery_leaves_callers_input_alone(tmp_path, fail_at):
    tools = tmp_path / "bin"
    tools.mkdir()
    ssh = tools / "ssh"
    ssh.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "command = sys.argv[-1]\n"
        "phase = ('mkdir' if command.startswith('mkdir') else\n"
        "         'stage' if command.startswith('umask') else\n"
        "         'publish' if command.startswith('python3') else 'cleanup')\n"
        "data = sys.stdin.buffer.read()\n"
        "with open(os.environ['SSH_TRACE'], 'a') as trace:\n"
        "    trace.write(phase + '\\n')\n"
        "if phase == os.environ['SSH_FAIL_AT']:\n"
        "    sys.exit(23)\n"
        "sys.exit(subprocess.run(['sh', '-c', command], input=data).returncode)\n"
    )
    ssh.chmod(0o755)
    source = tmp_path / "message.md"
    source.write_bytes(b"complete message\n")
    remote = tmp_path / "peer"
    trace = tmp_path / "ssh.trace"
    # Run the actual delivery hook in a child with fd 0 connected to a pipe,
    # as it is when called from `while read peer; do gptmail agent send ...`.
    script = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from gptmail.agent_cli import _ssh_deliver\n"
        "deliver = _ssh_deliver({'alice': {'ssh': 'alice@test', 'workspace': sys.argv[2]}})\n"
        "ok = deliver(Path(sys.argv[1]), 'alice')\n"
        "print(json.dumps({'ok': ok, 'remaining': os.read(0, 4096).decode()}))\n"
    )
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "PYTHONPATH": str(agent_cli.__file__.rsplit("/gptmail/", 1)[0]),
        "SSH_TRACE": str(trace),
        "SSH_FAIL_AT": fail_at,
    }
    result = subprocess.run(
        [sys.executable, "-c", script, str(source), str(remote)],
        input="next-peer\n",
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"ok": not fail_at, "remaining": "next-peer\n"}
    phases = trace.read_text().splitlines()
    assert phases[-1] == "cleanup"
    assert not list((remote / "messages" / "inbox").glob(".*.part"))
    if not fail_at:
        assert phases == ["mkdir", "stage", "publish", "cleanup"]
        assert (remote / "messages" / "inbox" / source.name).read_bytes() == source.read_bytes()
