"""``gptodo show`` surfaces the latest wait-sweep probe receipt for waiting tasks."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(repo: Path, name: str, state: str) -> None:
    (repo / "tasks" / f"{name}.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-01-01T00:00:00+00:00\n---\n# {name}\n"
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "tasks").mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


def _show(repo: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(cli, ["show", name])
    assert result.exit_code == 0, result.output
    return result.output


def test_waiting_task_shows_latest_probe_receipt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    _task(repo, "busy", "active")
    now = datetime.now(timezone.utc)
    rows = [
        {"task_id": "gated", "exit_code": 1, "ts": (now - timedelta(hours=3)).isoformat()},
        {"task_id": "busy", "exit_code": 0, "ts": now.isoformat()},
        {
            "task_id": "gated",
            "exit_code": 1,
            "result": "fail",
            "source": "graphql-batch",
            "ts": (now - timedelta(minutes=7)).isoformat(),
        },
    ]
    (repo / "state").mkdir()
    (repo / "state" / "probe-history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows) + "not json\n"
    )

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "7m ago: fail (graphql-batch, exit 1)" in output
    # Only waiting tasks carry the row.
    assert "Last probe" not in _show(repo, monkeypatch, "busy")


def test_no_history_file_means_no_row(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _task(repo, "gated", "waiting")
    assert "Last probe" not in _show(repo, monkeypatch, "gated")


@pytest.mark.parametrize("name", ["café-launch", 'quoted-"task', "back\\slash-task"])
@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_show_matches_json_escaped_task_names(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, ensure_ascii: bool
) -> None:
    _task(repo, name, "waiting")
    (repo / "state").mkdir()
    receipt = {
        "task_id": name,
        "exit_code": 0,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    (repo / "state" / "probe-history.jsonl").write_text(
        json.dumps(receipt, ensure_ascii=ensure_ascii) + "\n", encoding="utf-8"
    )

    output = _show(repo, monkeypatch, name)
    assert "Last probe" in output
    assert "ago: pass (shell, exit 0)" in output


@pytest.mark.parametrize("corrupt_first", [True, False])
def test_invalid_utf8_bytes_do_not_break_show(
    repo: Path, monkeypatch: pytest.MonkeyPatch, corrupt_first: bool
) -> None:
    """A partially written multibyte sequence must not abort `gptodo show`.

    After ``errors="replace"`` the corrupted bytes are U+FFFD *inside a JSON
    string*, so the line still parses — only its timestamp is unusable. Both
    orders matter: with the corrupted record newest (the concurrent-writer
    case) the earlier readable receipt must still render.
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    good = json.dumps(
        {
            "task_id": "gated",
            "exit_code": 0,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    ).encode()
    # Truncated UTF-8 sequence, as a concurrent writer can leave behind.
    corrupt = b'{"task_id": "gated", "exit_code": 1, "ts": "\xff\xfe"}\n'
    lines = corrupt + good + b"\n" if corrupt_first else good + b"\n" + corrupt
    (repo / "state" / "probe-history.jsonl").write_bytes(lines)

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "ago: pass (shell, exit 0)" in output


def test_receipt_without_result_or_exit_code_is_unknown(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    receipt = {
        "task_id": "gated",
        "source": "graphql-batch",
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    (repo / "state" / "probe-history.jsonl").write_text(json.dumps(receipt) + "\n")

    output = _show(repo, monkeypatch, "gated")
    assert "ago: unknown (graphql-batch)" in output
    assert "exit None" not in output


@pytest.mark.parametrize("field", ["result", "source"])
@pytest.mark.parametrize("value", ["fail [rate-limited]", "[/x]"])
def test_show_renders_receipt_fields_as_literal_text(
    repo: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    receipt = {
        "task_id": "gated",
        "exit_code": 1,
        "ts": datetime.now(timezone.utc).isoformat(),
        field: value,
    }
    (repo / "state" / "probe-history.jsonl").write_text(json.dumps(receipt) + "\n")

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert value in output


@pytest.mark.parametrize("bad_ts", [None, "", "not-a-timestamp"])
def test_unusable_ts_on_newest_receipt_keeps_earlier_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, bad_ts: object
) -> None:
    """An unreadable `ts` must not hide the previous readable receipt.

    Wait-sweep writers can append a row without a timestamp; the reader must
    fall back to the newest row it can actually render rather than reporting
    nothing (which reads as "the probe never ran").
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    rows = [
        {
            "task_id": "gated",
            "exit_code": 1,
            "result": "fail",
            "source": "graphql-batch",
            "ts": (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat(),
        },
        {"task_id": "gated", "exit_code": 0, "result": "pass", "ts": bad_ts},
    ]
    (repo / "state" / "probe-history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "7m ago: fail (graphql-batch, exit 1)" in output
