"""Host-header allowlist tests for the dashboard server (DNS-rebinding protection)."""

import textwrap
import unittest.mock
from pathlib import Path

import pytest
from click.testing import CliRunner

flask = pytest.importorskip("flask", reason="Flask required for dashboard server tests")

from gptme_dashboard.cli import main  # noqa: E402
from gptme_dashboard.server import create_app  # noqa: E402


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "gptme.toml").write_text(
        textwrap.dedent("""\
        [agent]
        name = "TestBot"
        """)
    )
    (tmp_path / "lessons").mkdir()
    return tmp_path


@pytest.fixture
def client(workspace: Path, tmp_path: Path):
    app = create_app(workspace, site_dir=tmp_path / "site")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _get_restart_token(client) -> str:
    resp = client.get("/api/services/restart-enabled")
    assert resp.status_code == 200
    return resp.get_json()["token"]


# ---------------------------------------------------------------------------
# Host header allowlist (DNS rebinding)
# ---------------------------------------------------------------------------

_REBIND_HOST = "rebind.attacker.example:8042"


@pytest.mark.parametrize(
    "path",
    [
        "/api/services/restart-enabled",
        "/api/status",
        "/api/tasks",
        "/api/journals",
        "/api/services/logs?service=gptme-dashboard",
        "/",
    ],
)
def test_foreign_host_header_rejected(client, path):
    """A rebound hostname resolving to loopback must not reach any route."""
    resp = client.get(path, headers={"Host": _REBIND_HOST})
    assert resp.status_code == 403


def test_foreign_host_cannot_read_restart_token(client):
    """The token response never leaks to a request carrying a foreign Host."""
    token = _get_restart_token(client)
    resp = client.get("/api/services/restart-enabled", headers={"Host": _REBIND_HOST})
    assert token.encode() not in resp.data


def test_foreign_host_cannot_restart_even_with_token(client):
    """A rebound page that somehow holds the token still cannot restart."""
    token = _get_restart_token(client)
    with unittest.mock.patch("subprocess.run") as run:
        resp = client.post(
            "/api/services/gptme-dashboard/restart",
            headers={"Host": _REBIND_HOST, "X-Restart-Token": token},
        )
    assert resp.status_code == 403
    run.assert_not_called()


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "localhost:8042",
        "LOCALHOST:8042",
        "127.0.0.1:8042",
        "127.0.0.1",
        "[::1]:8042",
        "[::1]",
        "192.168.1.20:8042",  # IP literals cannot be DNS-rebound
    ],
)
def test_loopback_and_ip_literal_hosts_allowed(client, host):
    resp = client.get("/api/status", headers={"Host": host})
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "localhost.attacker.example",
        "127.0.0.1.attacker.example:8042",
        "attacker.example",
        "evil.localhost.example:8042",
    ],
)
def test_lookalike_hosts_rejected(client, host):
    resp = client.get("/api/status", headers={"Host": host})
    assert resp.status_code == 403


def test_configured_allowed_host_accepted(workspace: Path, tmp_path: Path):
    """An operator behind a reverse proxy lists their hostname explicitly."""
    app = create_app(workspace, site_dir=tmp_path / "site", allowed_hosts=["dash.example.internal"])
    with app.test_client() as c:
        ok = c.get("/api/status", headers={"Host": "dash.example.internal:443"})
        bad = c.get("/api/status", headers={"Host": _REBIND_HOST})
    assert ok.status_code == 200
    assert bad.status_code == 403


def test_restart_guard_is_the_host_check_not_the_service_whitelist(client):
    """The same restart request, with a local Host, gets past the Host guard.

    Pins that the 403 in the foreign-Host restart test comes from the Host check:
    ``gptme-dashboard`` passes the service whitelist, so a local Host proceeds to
    ``systemctl`` (mocked here).
    """
    token = _get_restart_token(client)
    with (
        unittest.mock.patch("platform.system", return_value="Linux"),
        unittest.mock.patch("subprocess.run") as run,
    ):
        run.return_value = unittest.mock.MagicMock(returncode=0, stderr="", stdout="")
        resp = client.post(
            "/api/services/gptme-dashboard/restart",
            headers={"X-Restart-Token": token},
        )
    assert resp.status_code == 200
    run.assert_called()


@pytest.mark.parametrize(
    "value",
    [
        "https://bob.example.com:8042",
        "https:bob.example.com",
        "bob.example.com/api",
        "user@bob.example.com",
        "*.example.com",
        ".example.com",
        " ",
    ],
)
def test_serve_rejects_an_allowed_host_that_is_not_a_name(workspace: Path, value: str):
    """A pasted URL is refused at startup instead of never matching a request."""
    with unittest.mock.patch("flask.Flask.run") as run:
        result = CliRunner().invoke(
            main, ["serve", "--workspace", str(workspace), "--allowed-host", value]
        )
    assert result.exit_code == 2
    assert "is not a hostname" in result.output
    run.assert_not_called()


def test_serve_accepts_a_name_with_a_port(workspace: Path):
    with unittest.mock.patch("flask.Flask.run") as run:
        result = CliRunner().invoke(
            main,
            ["serve", "--workspace", str(workspace), "--allowed-host", "bob.example.com:8042"],
        )
    assert result.exit_code == 0, result.output
    run.assert_called_once()
