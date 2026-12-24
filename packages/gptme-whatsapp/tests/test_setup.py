"""Basic tests for gptme-whatsapp setup module."""

import subprocess

import pytest
from gptme_whatsapp.setup import generate_systemd_service


def test_generate_systemd_service():
    """Test that systemd service generation works."""
    service = generate_systemd_service(
        agent_name="sven",
        workspace="/home/sven/sven",
        allowed_contacts=["447700900000"],
    )
    assert "sven" in service
    assert "/home/sven/sven" in service
    assert "447700900000" in service
    assert "ExecStart=" in service
    assert "[Unit]" in service
    assert "[Service]" in service
    assert "[Install]" in service


def test_generate_systemd_service_no_contacts():
    """Test service generation with no contact filter."""
    service = generate_systemd_service(
        agent_name="test-agent",
        workspace="/tmp/test",
        allowed_contacts=[],
    )
    assert "ALLOWED_CONTACTS=" in service
    assert "test-agent" in service


def test_service_writes_resolved_gptme_cmd(tmp_path, monkeypatch):
    """A gptme found only outside the unit's PATH is written as GPTME_CMD."""
    from click.testing import CliRunner
    from gptme_whatsapp.setup import main

    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    gptme = bin_dir / "gptme"
    gptme.write_text("#!/bin/sh\n")
    gptme.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    result = CliRunner().invoke(main, ["service", "--agent", "a", "--workspace", "/w"])

    assert result.exit_code == 0, result.output
    assert f'Environment="GPTME_CMD={gptme}"' in result.output


def test_service_fails_when_gptme_missing(tmp_path, monkeypatch):
    """Without a reachable gptme, setup fails instead of emitting a dead unit."""
    from click.testing import CliRunner
    from gptme_whatsapp.setup import main

    monkeypatch.setenv("PATH", str(tmp_path))

    result = CliRunner().invoke(main, ["service", "--agent", "a", "--workspace", "/w"])

    assert result.exit_code == 1
    assert "GPTME_CMD" not in result.output


def test_claude_code_backend_does_not_require_gptme(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from gptme_whatsapp.setup import main

    monkeypatch.setenv("PATH", str(tmp_path))

    result = CliRunner().invoke(
        main,
        ["service", "--agent", "a", "--workspace", "/w", "--backend", "claude-code"],
    )

    assert result.exit_code == 0, result.output
    assert "GPTME_CMD" not in result.output


def _exec_start(service: str) -> list[str]:
    import shlex

    line = next(ln for ln in service.splitlines() if ln.startswith("ExecStart="))
    return shlex.split(line.removeprefix("ExecStart="))


def test_node_path_used_for_execstart_and_path(tmp_path):
    bin_dir = tmp_path / "node22" / "bin"
    service = generate_systemd_service("a", "/w", ["1"], node_path=str(bin_dir))
    assert _exec_start(service)[0] == str(bin_dir / "node")
    assert f'Environment="PATH={bin_dir}:' in service


def test_node_path_pointing_at_binary(tmp_path):
    bin_dir = tmp_path / "node22" / "bin"
    service = generate_systemd_service(
        "a", "/w", ["1"], node_path=str(bin_dir / "node")
    )
    assert _exec_start(service)[0] == str(bin_dir / "node")
    assert f'Environment="PATH={bin_dir}:' in service


@pytest.mark.parametrize("node_path", ["node-bin", "node-bin/node"])
def test_relative_node_path_is_absolute(tmp_path, monkeypatch, node_path):
    monkeypatch.chdir(tmp_path)

    service = generate_systemd_service("a", "/w", ["1"], node_path=node_path)

    assert _exec_start(service)[0] == str(tmp_path / "node-bin" / "node")
    assert f'Environment="PATH={tmp_path / "node-bin"}:' in service


def test_default_node_uses_absolute_which(tmp_path, monkeypatch):
    bin_dir = tmp_path / ".nvm" / "bin"
    monkeypatch.setattr(
        "gptme_whatsapp.setup.shutil.which", lambda name: str(bin_dir / "node")
    )
    service = generate_systemd_service("a", "/w", ["1"])
    assert _exec_start(service)[0] == str(bin_dir / "node")
    assert f'Environment="PATH={bin_dir}:' in service


@pytest.mark.parametrize("selection", ["default", "directory", "binary"])
def test_node_survives_temporary_path_removal(tmp_path, monkeypatch, selection):
    node_dir = tmp_path / "node-versions" / "v22" / "bin"
    node_dir.mkdir(parents=True)
    node = node_dir / "node"
    node.write_text("#!/bin/sh\n")
    node.chmod(0o755)
    shell_bin = tmp_path / "fnm_multishells" / "session" / "bin"
    shell_bin.parent.mkdir(parents=True)
    shell_bin.symlink_to(node_dir, target_is_directory=True)
    monkeypatch.setenv("PATH", str(shell_bin))

    node_path = {
        "default": "",
        "directory": str(shell_bin),
        "binary": str(shell_bin / "node"),
    }
    service = generate_systemd_service("a", "/w", ["1"], node_path=node_path[selection])
    shell_bin.unlink()

    assert _exec_start(service)[0] == str(node)
    assert f'Environment="PATH={node_dir}:' in service
    assert node.is_file()


@pytest.mark.parametrize("dispatcher_name", ["snap", "volta-shim"])
@pytest.mark.parametrize("selection", ["default", "directory", "binary"])
def test_node_preserves_dispatcher_symlink(
    tmp_path, monkeypatch, dispatcher_name, selection
):
    dispatcher = tmp_path / dispatcher_name
    dispatcher.write_text(
        '#!/bin/sh\n[ "${0##*/}" = node ] || exit 1\nprintf "v22.0.0\\n"\n'
    )
    dispatcher.chmod(0o755)
    node_dir = tmp_path / "bin"
    node_dir.mkdir()
    node = node_dir / "node"
    node.symlink_to(dispatcher)
    monkeypatch.setenv("PATH", str(node_dir))

    node_path = {"default": "", "directory": str(node_dir), "binary": str(node)}
    service = generate_systemd_service("a", "/w", ["1"], node_path=node_path[selection])
    result = subprocess.run(
        [_exec_start(service)[0], "--version"], capture_output=True, text=True
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "v22.0.0"
    assert _exec_start(service)[0] == str(node)
    assert f'Environment="PATH={node_dir}:' in service


def test_default_node_falls_back_when_missing(monkeypatch):
    monkeypatch.setattr("gptme_whatsapp.setup.shutil.which", lambda name: None)
    service = generate_systemd_service("a", "/w", ["1"])
    assert _exec_start(service)[0] == "/usr/bin/node"


def test_cli_node_path_flows_to_execstart(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from gptme_whatsapp.setup import main

    gptme = tmp_path / "gptme"
    gptme.write_text("#!/bin/sh\n")
    gptme.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    bin_dir = tmp_path / "n" / "bin"
    result = CliRunner().invoke(
        main,
        ["service", "--agent", "a", "--workspace", "/w", "--node-path", str(bin_dir)],
    )
    assert result.exit_code == 0, result.output
    assert _exec_start(result.output)[0] == str(bin_dir / "node")
    assert f'Environment="GPTME_CMD={gptme}"' in result.output


def test_service_workspace_is_absolute(tmp_path, monkeypatch):
    # gptme/gptme-contrib#3742: the unit's WorkingDirectory is the bridge's
    # node/ directory, so a relative workspace must be resolved at generation.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "myagent").mkdir()
    assert f'"AGENT_WORKSPACE={tmp_path}"' in generate_systemd_service("a", ".", [])
    unit = generate_systemd_service("a", "./myagent", [])
    assert f'"AGENT_WORKSPACE={tmp_path / "myagent"}"' in unit
