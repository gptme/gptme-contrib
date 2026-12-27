"""Service endpoints accept only a single literal gptme or agent unit name.

journalctl and systemctl expand glob patterns in unit arguments, a leading ``-``
would be parsed as an option, and the part after ``@`` is an argument for another
template, so a name that merely contains ``gptme`` is not enough.
"""

import textwrap
import unittest.mock
import urllib.parse
from pathlib import Path

import pytest

pytest.importorskip("flask", reason="Flask required for dashboard server tests")

from gptme_dashboard.server import create_app  # noqa: E402

REFUSED_NAMES = [
    "*[!gptme]*",
    "gptme*",
    "gptme?.service",
    "gptme\\x2a",
    "-gptme.service",
    "podman-kube@-tmp-gptme.yaml.service",
    "other@testbot.service",
]


@pytest.fixture
def client(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "gptme.toml").write_text(
        textwrap.dedent("""\
        [agent]
        name = "TestBot"
        """)
    )
    (ws / "lessons").mkdir()
    app = create_app(ws, site_dir=tmp_path / "site")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _restart_token(client) -> str:
    resp = client.get("/api/services/restart-enabled")
    assert resp.status_code == 200
    return resp.get_json()["token"]


@pytest.mark.parametrize("name", REFUSED_NAMES)
def test_restart_rejects_other_unit_names(client, name):
    token = _restart_token(client)
    with (
        unittest.mock.patch("platform.system", return_value="Linux"),
        unittest.mock.patch("subprocess.run") as mock_run,
    ):
        resp = client.post(
            f"/api/services/{urllib.parse.quote(name, safe='')}/restart",
            headers={"X-Restart-Token": token},
        )
    assert resp.status_code == 403
    mock_run.assert_not_called()


@pytest.mark.parametrize("name", REFUSED_NAMES)
def test_logs_rejects_other_unit_names(client, name):
    with (
        unittest.mock.patch("platform.system", return_value="Linux"),
        unittest.mock.patch("subprocess.run") as mock_run,
    ):
        resp = client.get(
            "/api/services/logs",
            query_string={"service": name},
            environ_base={"REMOTE_ADDR": "203.0.113.9"},
        )
    assert resp.status_code == 403
    mock_run.assert_not_called()


@pytest.mark.parametrize("name", ["gptme-server.service", "gptme-agent@bob.service"])
def test_logs_allows_literal_unit_name(client, name):
    with (
        unittest.mock.patch("platform.system", return_value="Linux"),
        unittest.mock.patch("subprocess.run") as mock_run,
    ):
        mock_run.return_value = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        resp = client.get("/api/services/logs", query_string={"service": name})
    assert resp.status_code == 200
    assert mock_run.call_args[0][0][3] == name
