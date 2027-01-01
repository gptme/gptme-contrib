"""Reader-only CLI commands must run without the ledger or analytics modules.

gptme core falls back to ``gptme-sessions transcript``, and reader-only
installs expose ``discover``, ``search``, ``index``, ``read``, ``sql``,
``schema``, and ``refs``.  Record/analytics commands print an install hint
when ``gptme-session-records`` is absent (gptme/gptme-contrib#3328 step 3b).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import subprocess
import sys
import types
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import index_cli, reader_cli

_READER_ONLY = """
import importlib, importlib.abc, sys

allowed = {allowed!r}

class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.startswith("gptme_sessions.") and name.split(".")[1] not in allowed:
            raise ModuleNotFoundError(name, name=name)
        if name == "gptme_session_records" or name.startswith("gptme_session_records."):
            raise ModuleNotFoundError(name, name=name)

sys.meta_path.insert(0, Refuse())
"""


def _reader_cli_modules() -> set[str]:
    """``TRANSCRIPT_LAYER`` plus the reader CLI modules."""
    tree = ast.parse((Path(__file__).parent / "test_transcript_layer_imports.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "TRANSCRIPT_LAYER":
            layer: set[str] = ast.literal_eval(node.value)
            return layer | {
                "reader_cli",
                "index_cli",
                "active",
                "active_cli",
                "archive",
                "archive_cli",
                "archived_rows",
                "index_stage",
                "index_upgrade",
                "launch",
                "launch_cli",
                "prune",
                "_moved",
            }
    raise AssertionError("TRANSCRIPT_LAYER not found")


def _run_reader_cli(
    args: list[str],
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    code = (
        _READER_ONLY.format(allowed=_reader_cli_modules())
        + "from gptme_sessions.reader_cli import main\n"
        + f"sys.argv = ['gptme-sessions', *{args!r}]\n"
        + "raise SystemExit(main())\n"
    )
    run_env = {"PATH": ""}
    if home is not None:
        run_env["HOME"] = str(home)
        run_env["XDG_DATA_HOME"] = str(home)
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=run_env,
    )


def _write_gptme_session(base: Path) -> Path:
    today = date.today().isoformat()
    session_dir = base / f"{today}-demo-session"
    session_dir.mkdir(parents=True)
    conv = session_dir / "conversation.jsonl"
    rows = [
        {"role": "user", "content": "hello reader world", "timestamp": f"{today}T10:00:00Z"},
        {"role": "assistant", "content": "hi from transcript", "timestamp": f"{today}T10:00:01Z"},
    ]
    conv.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return session_dir


def test_transcript_command_runs_without_ledger(tmp_path: Path) -> None:
    session_dir = _write_gptme_session(tmp_path)
    res = _run_reader_cli(["transcript", str(session_dir), "--json"])
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["harness"] == "gptme"
    assert len(payload["messages"]) == 2


def test_discover_command_runs_without_ledger(tmp_path: Path) -> None:
    _write_gptme_session(tmp_path)
    res = _run_reader_cli(
        [
            "discover",
            "--harness",
            "gptme",
            "--root",
            f"gptme={tmp_path}",
            "--since",
            "30d",
            "--json",
        ],
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["total_discovered"] == 1
    assert payload["sessions"][0]["synced"] is None


def test_discover_text_reports_unknown_sync_without_ledger(tmp_path: Path) -> None:
    _write_gptme_session(tmp_path)
    res = _run_reader_cli(
        ["discover", "--harness", "gptme", "--root", f"gptme={tmp_path}", "--since", "30d"],
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr
    assert "[?]" in res.stdout
    assert "sync status unknown" in res.stdout
    assert "pending" not in res.stdout
    assert "0 synced" not in res.stdout


@pytest.mark.parametrize("module", ["gptme_sessions", "gptme_sessions.reader_cli"])
@pytest.mark.parametrize("command", ["stats", "query", "sync", "prompts", "asks", "cadence"])
def test_module_entry_points_load_record_commands(
    tmp_path: Path, module: str, command: str
) -> None:
    res = subprocess.run(
        [sys.executable, "-m", module, "--sessions-dir", str(tmp_path), command, "--help"],
        capture_output=True,
        text=True,
        env={"PATH": "", "HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path)},
    )
    assert res.returncode == 0, res.stderr
    assert "Usage:" in res.stdout


@pytest.mark.parametrize("flag", ["--signals", "--unsynced"])
def test_discover_record_flags_print_install_hint_without_ledger(tmp_path: Path, flag: str) -> None:
    _write_gptme_session(tmp_path)
    res = _run_reader_cli(
        ["discover", "--harness", "gptme", "--root", f"gptme={tmp_path}", "--since", "30d", flag],
        home=tmp_path,
    )
    assert res.returncode != 0
    assert "gptme-session-records" in res.stderr


def test_index_read_sql_schema_search_run_without_ledger(tmp_path: Path) -> None:
    _write_gptme_session(tmp_path)
    index_path = tmp_path / "index.sqlite"
    env = {"GPTME_SESSIONS_INDEX": str(index_path)}

    res = _run_reader_cli(
        ["index", "--root", f"gptme={tmp_path}", "--json"], home=tmp_path, env=env
    )
    assert res.returncode == 0, res.stderr
    stats = json.loads(res.stdout)
    assert stats["indexed"] == 1

    res = _run_reader_cli(["search", "reader", "--json"], home=tmp_path, env=env)
    assert res.returncode == 0, res.stderr
    hits = json.loads(res.stdout)
    assert len(hits) == 1

    res = _run_reader_cli(["schema"], home=tmp_path, env=env)
    assert res.returncode == 0, res.stderr
    assert "turns" in res.stdout and "sessions" in res.stdout

    res = _run_reader_cli(["sql", "SELECT count(*) FROM sessions"], home=tmp_path, env=env)
    assert res.returncode == 0, res.stderr
    assert "1" in res.stdout

    session_id = hits[0]["session_id"]
    res = _run_reader_cli(["read", f"{session_id}:0"], home=tmp_path, env=env)
    assert res.returncode == 0, res.stderr
    assert "hello reader world" in res.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["stats", "--since", "7d"],
        ["sync", "--dry-run"],
        ["post-session", "--help"],
        ["query", "--limit", "5"],
        ["prompts"],
    ],
)
def test_record_commands_print_install_hint_when_absent(args: list[str]) -> None:
    res = _run_reader_cli(args)
    assert res.returncode != 0
    assert "gptme-session-records" in res.stderr


def test_bare_cli_runs_without_ledger() -> None:
    res = _run_reader_cli([])
    assert res.returncode == 0, res.stderr
    assert "reader-only" in res.stdout
    assert "gptme-session-records" in res.stdout


def test_record_command_table_matches_full_cli() -> None:
    """Every non-reader command registered in a full install is in ``_RECORD_COMMANDS``."""
    reader_only = {
        "active",
        "discover",
        "launch",
        "launches",
        "transcript",
        "search",
        "index",
        "read",
        "sql",
        "schema",
        "refs",
        "seal",
        "prune",
    }
    reader_cli.cli._ensure_records()
    actual_record_commands = set(reader_cli.cli.commands) - reader_only
    assert actual_record_commands == set(reader_cli._RECORD_COMMANDS)


@pytest.mark.parametrize(
    ("broken", "args"),
    [
        ("wake_summary", ["wake-signals"]),
        ("wake_summary", ["prompts", "--help"]),
        ("store", ["index", "--json"]),
        ("store", ["discover", "--unsynced"]),
        ("signals", ["discover", "--signals"]),
    ],
)
def test_broken_full_install_shows_the_import_error(
    tmp_path: Path, broken: str, args: list[str]
) -> None:
    """One missing module in a full install is a breakage, not a reader-only install."""
    code = f"""
import importlib.abc, sys

class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.rpartition(".")[2] == {broken!r} and name.startswith("gptme_session"):
            raise ModuleNotFoundError(f"No module named {{name!r}}", name=name)

sys.meta_path.insert(0, Refuse())
from gptme_sessions.reader_cli import main
sys.argv = ["gptme-sessions", *{args!r}]
raise SystemExit(main())
"""
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={
            "PATH": "",
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(tmp_path),
            "GPTME_SESSIONS_INDEX": str(tmp_path / "index.sqlite"),
        },
    )
    assert res.returncode != 0
    assert "ModuleNotFoundError" in res.stderr
    assert broken in res.stderr
    assert "pip install" not in res.stderr


@pytest.mark.parametrize(
    ("missing", "findable", "expected"),
    [
        # Reader-only install: no records module can be found.
        ("gptme_sessions.store", set(), True),
        # The records package itself is absent, whatever imports it.
        ("gptme_session_records", {"gptme_sessions.store"}, True),
        # Full install with one module missing.
        ("gptme_sessions.wake_summary", {"gptme_sessions.store"}, False),
        ("gptme_session_records.store", {"gptme_session_records"}, False),
        # Someone else's module.
        ("numpy", set(), False),
    ],
)
def test_records_missing(
    monkeypatch: pytest.MonkeyPatch, missing: str, findable: set[str], expected: bool
) -> None:
    def find_spec(name: str) -> object:
        if name not in findable:
            raise ModuleNotFoundError(name=name)
        return object()

    monkeypatch.setattr(index_cli.importlib.util, "find_spec", find_spec)
    assert index_cli.records_missing(ModuleNotFoundError(name=missing)) is expected


def test_records_missing_survives_a_module_without_a_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """find_spec raises ValueError for an imported module whose __spec__ is None."""
    for name in ("gptme_session_records", "gptme_sessions.store"):
        stub = types.ModuleType(name)
        stub.__spec__ = None
        monkeypatch.setitem(sys.modules, name, stub)
    with pytest.raises(ValueError):
        importlib.util.find_spec("gptme_sessions.store")
    # The unfindable modules count as absent; the real cli module is still found.
    exc = ModuleNotFoundError(name="gptme_sessions.wake_summary")
    assert index_cli.records_missing(exc) is False


def test_transcript_readable_output_has_no_terminal_controls(tmp_path: Path) -> None:
    esc = "\x1b]52;c;ZWNobw==\x07\x9b2J"
    call = {"type": "tool_use", "id": f"t{esc}", "name": f"Bash{esc}", "input": {"command": esc}}
    result = {"type": "tool_result", "tool_use_id": call["id"], "content": f"{esc}giraffe\nzebra"}
    shared = {
        "sessionId": f"sid{esc}",
        "cwd": f"/work{esc}",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    entries = [
        {"type": "user", "message": {"role": "user", "content": f"{esc}hello"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": f"claude{esc}\nHarness: forged",
                "content": [call],
            },
        },
        {"type": "user", "message": {"role": "user", "content": [result]}},
    ]
    log = tmp_path / "log.jsonl"
    log.write_text("".join(json.dumps({**shared, **entry}) + "\n" for entry in entries))

    readable = CliRunner().invoke(reader_cli.cli, ["transcript", str(log)])
    assert readable.exit_code == 0, readable.output
    assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", readable.output)
    assert "giraffe\\nzebra" in readable.output
    assert "hello" in readable.output
    assert "claude]52;c;ZWNobw==2J\\nHarness: forged" in readable.output
    assert not re.search(r"^Harness: forged", readable.output, re.MULTILINE)

    # The JSON contract keeps the recorded text.
    as_json = CliRunner().invoke(reader_cli.cli, ["transcript", str(log), "--json"])
    messages = json.loads(as_json.output)["messages"]
    assert f"{esc}hello" in [message["content"] for message in messages]
