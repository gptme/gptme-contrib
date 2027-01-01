"""A disconnected aw-server should stop the scan after one actionable error."""

from __future__ import annotations

import http.client
import io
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
        (None, True),
    ],
    ids=["connection-refused", "invalid-server"],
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
    # No progress is recorded; a Codex scan only notes what it still has to do.
    state = list((tmp_path / "state").rglob("*.json"))
    assert [p for p in state if not p.name.endswith(".scan.json")] == []
    assert all(json.loads(p.read_text())["unfinished"] for p in state)


@pytest.mark.parametrize(
    "body_error",
    [
        http.client.IncompleteRead(b"truncated", 100),
        ConnectionResetError("reset"),
    ],
    ids=["short-error-body", "reset-error-body"],
)
def test_unreadable_error_body_keeps_scanning(tmp_path, monkeypatch, capsys, body_error):
    """A status line means the server is reachable, so keep scanning.

    A 5xx whose body is truncated is a server-side error for that request, not a
    connection failure: it must not print the "start ActivityWatch" advice or
    abort the remaining transcripts.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    project = tmp_path / "claude" / "projects" / "project"
    project.mkdir(parents=True)
    for i in range(3):
        (project / f"s{i}.jsonl").write_text(
            json.dumps({"type": "user", "timestamp": "2026-01-01T10:00:00Z", "sessionId": f"s{i}"}),
            encoding="utf-8",
        )
    requests = []

    def counted_request(*args, **kwargs):
        requests.append(args[0].full_url)
        error = urllib.error.HTTPError(args[0].full_url, 503, "unavailable", Message(), None)

        def failed_read(*args, **kwargs):
            raise body_error

        monkeypatch.setattr(error, "read", failed_read)
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", counted_request)
    assert cli.main(["tail-claude-code", "--server", "http://127.0.0.1:1"]) == 0

    output = capsys.readouterr()
    assert "transcripts=3" in output.out
    errors = output.err.splitlines()
    assert len(errors) == 3, errors
    for line in errors:
        assert "503" in line
        assert "Start ActivityWatch" not in line
    # Every transcript was attempted, not just the first.
    assert len(requests) >= 3
    assert len({url for url in requests}) >= 1


def test_server_rejection_keeps_scanning(tmp_path, monkeypatch, capsys):
    """A readable 4xx is a per-transcript error, never a connection failure."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    project = tmp_path / "claude" / "projects" / "project"
    project.mkdir(parents=True)
    for i in range(3):
        (project / f"s{i}.jsonl").write_text(
            json.dumps({"type": "user", "timestamp": "2026-01-01T10:00:00Z", "sessionId": f"s{i}"}),
            encoding="utf-8",
        )

    def rejecting_request(*args, **kwargs):
        raise urllib.error.HTTPError(
            args[0].full_url,
            422,
            "unprocessable",
            Message(),
            io.BytesIO(b'{"error": "events must be a list"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", rejecting_request)
    assert cli.main(["tail-claude-code", "--server", "http://127.0.0.1:1"]) == 0

    output = capsys.readouterr()
    errors = output.err.splitlines()
    assert len(errors) == 3, errors
    assert all("422" in line for line in errors)
    assert all("Start ActivityWatch" not in line for line in errors)


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("command", ["tail-claude-code", "tail-codex"])
@pytest.mark.parametrize(
    "server", ["http://localhost:56OO", "http://localhost:65536", "http://:5600", "http://[::1"]
)
def test_invalid_server_rejected_even_without_transcripts(
    tmp_path, monkeypatch, capsys, strict, command, server
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    assert cli.main((["--strict"] if strict else []) + [command, "--server", server]) == int(strict)
    output = capsys.readouterr()
    assert output.out == ""
    assert "invalid --server URL" in output.err
    assert "use http://" in output.err
    assert "Start ActivityWatch" not in output.err


def test_version_does_not_require_a_subcommand(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"aw-watcher-agent {__version__}\n"
