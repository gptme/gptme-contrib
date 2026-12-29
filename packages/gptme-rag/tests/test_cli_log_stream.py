"""Log lines must go to stderr, never to stdout (gptme/gptme-contrib#4184).

stdout carries command output and, for ``gptme-rag mcp``, the JSON-RPC
stream; a log line there breaks MCP clients. Both tests start a fresh
process: inside pytest the root logger already has handlers, so the CLI's
``logging.basicConfig`` would be a no-op and prove nothing.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import textwrap
import threading

import pytest

pytest.importorskip("chromadb", reason="CLI needs the 'full' extra")

_LOG_PROBE = textwrap.dedent(
    """
    import logging
    from gptme_rag.cli import cli

    @cli.command("log-probe")
    def log_probe():
        logging.getLogger("gptme_rag.probe").info("LOG-PROBE-MARKER")
        print("STDOUT-OUTPUT")

    cli(["log-probe"], standalone_mode=False)
    """
)


def _env() -> dict[str, str]:
    # A wide terminal keeps Rich from wrapping a short line; it does not
    # change which stream the handler writes to.
    return {**os.environ, "COLUMNS": "200"}


def test_cli_logs_go_to_stderr():
    proc = subprocess.run(
        [sys.executable, "-c", _LOG_PROBE],
        capture_output=True,
        text=True,
        timeout=120,
        env=_env(),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "STDOUT-OUTPUT"
    assert "LOG-PROBE-MARKER" in proc.stderr


def test_mcp_stdout_is_only_json_rpc(tmp_path):
    pytest.importorskip("mcp", reason="mcp extra not installed")

    proc = subprocess.Popen(
        [sys.executable, "-m", "gptme_rag", "mcp", "--persist-dir", str(tmp_path / "index")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(),
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    # Drain stderr so a chatty server never blocks on a full pipe.
    stderr_chunks: list[str] = []
    threading.Thread(target=lambda: stderr_chunks.extend(proc.stderr), daemon=True).start()

    def send(message: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def reply(request_id: int) -> dict:
        # Every stdout line before the reply must itself be JSON-RPC.
        while True:
            try:
                line = lines.get(timeout=120)
            except queue.Empty:
                pytest.fail(f"no reply to request {request_id}; stderr: {''.join(stderr_chunks)}")
            if line is None:
                pytest.fail(f"server exited before request {request_id}: {''.join(stderr_chunks)}")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                pytest.fail(f"non-JSON line on MCP stdout: {line!r}")
            assert message.get("jsonrpc") == "2.0", line
            if message.get("id") == request_id:
                return message

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            }
        )
        assert "result" in reply(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert "result" in reply(2)
        # A tool call opens the index, which logs through gptme-rag's own loggers.
        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "rag_index_status", "arguments": {}},
            }
        )
        assert "result" in reply(3)
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    # Anything printed after the last reply must be JSON too.
    while (line := lines.get(timeout=10)) is not None:
        try:
            json.loads(line)
        except json.JSONDecodeError:
            pytest.fail(f"non-JSON line on MCP stdout: {line!r}")
    # The logs went somewhere: stderr.
    assert "Processing request" in "".join(stderr_chunks)
