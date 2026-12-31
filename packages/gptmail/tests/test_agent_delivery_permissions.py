"""Private file modes survive the legacy SSH delivery path."""

import subprocess

import pytest
from gptmail import agent_cli


@pytest.mark.parametrize("remote_umask", ["022", "002"])
def test_ssh_push_keeps_private_message_private(tmp_path, monkeypatch, remote_umask):
    """Execute the actual staging and publication commands under a permissive umask."""
    remote = tmp_path / "remote"
    local = tmp_path / "message.md"
    local.write_text("private mail\n", encoding="utf-8")
    local.chmod(0o600)
    real_run = subprocess.run
    staged_modes = []

    def run_ssh(cmd, **kwargs):
        assert cmd[0] == "ssh"
        result = real_run(["sh", "-c", f"umask {remote_umask}; {cmd[-1]}"], **kwargs)
        if cmd[-1].startswith("umask 077; cat > "):
            staged = list((remote / "messages" / "inbox").glob(".*.part"))
            assert len(staged) == 1
            staged_modes.append(staged[0].stat().st_mode & 0o777)
        return result

    monkeypatch.setattr(agent_cli.subprocess, "run", run_ssh)
    deliver = agent_cli._ssh_deliver({"alice": {"ssh": "alice@test", "workspace": str(remote)}})
    assert deliver(local, "alice")
    delivered = remote / "messages" / "inbox" / local.name
    assert delivered.read_bytes() == local.read_bytes()
    assert staged_modes == [0o600]
    assert delivered.stat().st_mode & 0o777 == 0o600
    assert not list(delivered.parent.glob(".*.part"))
