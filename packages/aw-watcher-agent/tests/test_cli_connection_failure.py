"""A disconnected aw-server should stop the scan after one actionable error."""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from email.message import Message

import pytest

from aw_watcher_agent import __version__, cli


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("command", ["tail-claude-code", "tail-codex"])
@pytest.mark.parametrize(
    ("body_error", "invalid_server"),
    [
        (None, False),
        (http.client.IncompleteRead(b"truncated", 100), False),
        (ConnectionResetError("reset"), False),
        (None, True),
    ],
    ids=["connection-refused", "short-error-body", "reset-error-body", "invalid-server"],
)
def test_disconnected_server_stops_after_first_request(
    tmp_path, monkeypatch, capsys, strict, command, body_error, invalid_server
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    project = tmp_path / "claude" / "projects" / "project"
    project.mkdir(parents=True)
    for i in range(3):
        (project / f"s{i}.jsonl").write_text(
            json.dumps({"type": "user", "timestamp": "2026-01-01T10:00:00Z", "sessionId": f"s{i}"}),
            encoding="utf-8",
        )
    sessions = tmp_path / "codex" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout-test.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "response_item",
                    "timestamp": f"2026-01-01T10:00:0{i}Z",
                    "payload": {"type": kind, "call_id": "c1", **extra},
                }
            )
            for i, (kind, extra) in enumerate(
                [
                    ("function_call", {"name": "shell"}),
                    ("function_call_output", {"output": "Process exited with code 0"}),
                ]
            )
        ),
        encoding="utf-8",
    )
    requests = []
    urlopen = urllib.request.urlopen

    def counted_request(*args, **kwargs):
        requests.append(args[0].full_url)
        if body_error is not None:
            error = urllib.error.HTTPError(args[0].full_url, 503, "unavailable", Message(), None)

            def failed_read(*args, **kwargs):
                raise body_error

            monkeypatch.setattr(error, "read", failed_read)
            raise error
        return urlopen(*args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", counted_request)
    # Reserve an unlistened port: real connection refusal, without a port race.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        server = "localhost" if invalid_server else f"http://127.0.0.1:{reserved.getsockname()[1]}"
        argv = (["--strict"] if strict else []) + [command, "--server", server]
        assert cli.main(argv) == int(strict)

    output = capsys.readouterr()
    assert len(requests) == (0 if invalid_server else 1)
    assert output.out == ""
    assert len(output.err.splitlines()) == 1
    assert server in output.err
    assert ("use http://" if invalid_server else "Start ActivityWatch") in output.err
    assert "--server" in output.err
    assert not list((tmp_path / "state").rglob("*.json"))


def test_version_does_not_require_a_subcommand(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"aw-watcher-agent {__version__}\n"
