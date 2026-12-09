"""Basic tests for gptme-whatsapp setup module."""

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
