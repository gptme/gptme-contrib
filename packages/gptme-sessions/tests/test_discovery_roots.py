"""Custom log roots and undated gptme conversations (gptme/gptme-contrib#3331)."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.discovery import (
    _get_cc_projects_dir,
    _get_codex_sessions_dir,
    _get_gptme_logs_dir,
    discover_gptme_sessions,
    discover_harness_sessions,
    parse_root_specs,
    session_date_from_path,
)

TODAY = date.today()
WEEK_AGO = TODAY - timedelta(days=7)


def _gptme_conv(logs: Path, name: str, when: datetime | None = None) -> Path:
    conv = logs / name
    conv.mkdir(parents=True)
    jsonl = conv / "conversation.jsonl"
    jsonl.write_text(json.dumps({"role": "user", "content": "hi"}) + "\n")
    if when is not None:
        os.utime(jsonl, (when.timestamp(), when.timestamp()))
    return conv


def _cc_session(projects: Path, sid: str) -> Path:
    project = projects / "-tmp-arm"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{sid}.jsonl"
    line = json.dumps({"type": "user", "timestamp": f"{TODAY.isoformat()}T10:00:00Z"})
    path.write_text((line + "\n") * 80)  # above the stub-size floor
    return path


def test_undated_gptme_conversation_dated_by_mtime(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    fresh = _gptme_conv(logs, "space-v1-deepseek-gptme-20261216-0326")
    _gptme_conv(logs, "old-undated", datetime.now() - timedelta(days=30))
    (logs / "not-a-conversation").mkdir()
    dated = _gptme_conv(logs, f"{TODAY.isoformat()}-dated")

    found = discover_gptme_sessions(WEEK_AGO, TODAY, logs_dir=logs)

    assert sorted(found) == sorted([fresh, dated])


def test_undated_gptme_eval_conversations_still_excluded(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    _gptme_conv(logs, "gptme-evals-run")
    assert discover_gptme_sessions(WEEK_AGO, TODAY, logs_dir=logs) == []


def test_env_roots_follow_harness_config_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
    monkeypatch.delenv("GPTME_LOGS_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    assert _get_cc_projects_dir() == tmp_path / "claude" / "projects"
    assert _get_codex_sessions_dir() == tmp_path / "codex" / "sessions"
    assert _get_gptme_logs_dir() == tmp_path / "xdg" / "gptme" / "logs"

    # The explicit variables keep precedence.
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(tmp_path / "cs"))
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "gl"))
    assert _get_cc_projects_dir() == tmp_path / "home" / "projects"
    assert _get_codex_sessions_dir() == tmp_path / "cs"
    assert _get_gptme_logs_dir() == tmp_path / "gl"


def test_parse_root_specs_globs_and_errors(tmp_path: Path) -> None:
    (tmp_path / "arm-a").mkdir()
    (tmp_path / "arm-b").mkdir()
    roots = parse_root_specs([f"gptme={tmp_path}/arm-*", f"codex={tmp_path}/c"])
    assert roots == {
        "gptme": [tmp_path / "arm-a", tmp_path / "arm-b"],
        "codex": [tmp_path / "c"],
    }
    assert parse_root_specs([f"gptme={tmp_path}/none-*"]) == {"gptme": []}
    with pytest.raises(ValueError, match="HARNESS=PATH"):
        parse_root_specs(["gptme"])
    with pytest.raises(ValueError, match="unknown harness"):
        parse_root_specs(["cursor=/x"])


def test_cc_root_accepts_config_dir_and_replaces_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_home = tmp_path / "default"
    _cc_session(default_home / "projects", "default-session")
    monkeypatch.setenv("CLAUDE_HOME", str(default_home))
    arm_a = _cc_session(tmp_path / "arm-a" / "projects", "a")  # a CLAUDE_CONFIG_DIR
    arm_b = _cc_session(tmp_path / "arm-b", "b")  # a projects dir itself

    found = discover_harness_sessions(
        "claude-code", WEEK_AGO, TODAY, [tmp_path / "arm-a", tmp_path / "arm-b"]
    )

    assert sorted(found) == sorted([arm_a, arm_b])
    assert discover_harness_sessions("claude-code", WEEK_AGO, TODAY, []) == []


def test_default_gptme_discovery_includes_extra_logs_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = tmp_path / "main"
    monkeypatch.setenv("GPTME_LOGS_DIR", str(main))
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", str(tmp_path / "runs-*"))
    in_main = _gptme_conv(main, f"{TODAY.isoformat()}-main")
    in_extra = _gptme_conv(tmp_path / "runs-1", "undated-arm")

    found = discover_harness_sessions("gptme", WEEK_AGO, TODAY)

    assert sorted(found) == sorted([in_main, in_extra])


def test_discover_cli_root_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "empty"))
    arm = _gptme_conv(tmp_path / "arm", "space-v1-astra-gptme")
    runner = CliRunner()
    args = ["--sessions-dir", str(tmp_path / "store"), "discover", "--harness", "gptme"]

    result = runner.invoke(cli, [*args, "--json", "--root", f"gptme={tmp_path}/arm"])
    assert result.exit_code == 0, result.output
    assert str(arm / "conversation.jsonl") in result.output

    bad = runner.invoke(cli, [*args, "--root", "nope"])
    assert bad.exit_code == 2
    assert "HARNESS=PATH" in bad.output

    help_text = runner.invoke(cli, ["discover", "--help"]).output
    assert "CLAUDE_CONFIG_DIR" in help_text and "GPTME_EXTRA_LOGS_DIRS" in help_text


def test_sync_cli_root_option_imports_isolated_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "empty"))
    _gptme_conv(tmp_path / "arm", "space-v1-astra-gptme")
    store = tmp_path / "store"

    result = CliRunner().invoke(
        cli,
        [
            "--sessions-dir",
            str(store),
            "sync",
            "--harness",
            "gptme",
            "--root",
            f"gptme={tmp_path}/arm",
        ],
    )

    assert result.exit_code == 0, result.output
    records = [
        json.loads(line)
        for f in store.glob("*.jsonl")
        for line in f.read_text().splitlines()
        if line
    ]
    assert any("space-v1-astra-gptme" in (r.get("trajectory_path") or "") for r in records)


def test_undated_gptme_conversation_keeps_its_date_in_discover_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The date found by discovery must reach `discover` output and the sync timestamp."""
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "empty"))
    when = datetime.now() - timedelta(days=3)
    conv = _gptme_conv(tmp_path / "arm", "space-v1-astra-gptme", when)
    # An unreadable transcript timestamp forces sync onto the session_date fallback.
    (conv / "conversation.jsonl").write_text("not json\n")
    os.utime(conv / "conversation.jsonl", (when.timestamp(), when.timestamp()))
    assert session_date_from_path("gptme", conv) == when.date()
    assert session_date_from_path("gptme", conv / "conversation.jsonl") == when.date()

    runner = CliRunner()
    base = ["--sessions-dir", str(tmp_path / "store")]
    out = runner.invoke(
        cli,
        [*base, "discover", "--harness", "gptme", "--json", "--root", f"gptme={tmp_path}/arm"],
    )
    assert out.exit_code == 0, out.output
    assert when.date().isoformat() in out.output
    assert '"session_date": null' not in out.output

    sync = runner.invoke(
        cli, [*base, "sync", "--harness", "gptme", "--root", f"gptme={tmp_path}/arm"]
    )
    assert sync.exit_code == 0, sync.output
    stamps = [
        json.loads(line)["timestamp"]
        for f in (tmp_path / "store").glob("*.jsonl")
        for line in f.read_text().splitlines()
        if line
    ]
    assert stamps and all(t.startswith(when.date().isoformat()) for t in stamps)


def test_root_glob_skips_files_and_explicit_file_is_a_usage_error(tmp_path: Path) -> None:
    (tmp_path / "arm-a").mkdir()
    (tmp_path / "arm-notes.txt").write_text("not a run")
    assert parse_root_specs([f"gptme={tmp_path}/arm-*"]) == {"gptme": [tmp_path / "arm-a"]}
    with pytest.raises(ValueError, match="not a directory"):
        parse_root_specs([f"gptme={tmp_path}/arm-notes.txt"])

    result = CliRunner().invoke(
        cli,
        [
            "--sessions-dir",
            str(tmp_path / "store"),
            "discover",
            "--root",
            f"gptme={tmp_path}/arm-notes.txt",
        ],
    )
    assert result.exit_code == 2
    assert "not a directory" in result.output


def test_root_with_glob_characters_in_name_is_literal(tmp_path: Path) -> None:
    """``--root gptme=/runs/[exp1]`` names a real directory; glob syntax must not eat it."""
    runs = tmp_path / "runs" / "[exp1]"
    conv = _gptme_conv(runs, f"{TODAY.isoformat()}-dated")
    spec = f"gptme={runs}"
    assert parse_root_specs([spec]) == {"gptme": [runs]}

    result = CliRunner().invoke(
        cli,
        [
            "--sessions-dir",
            str(tmp_path / "store"),
            "discover",
            "--harness",
            "gptme",
            "--json",
            "--root",
            spec,
        ],
    )
    assert result.exit_code == 0, result.output
    assert conv.name in result.output
    # a pattern that is not an existing directory is still a glob
    assert parse_root_specs([f"gptme={tmp_path}/runs/[[]exp1]"]) == {"gptme": [runs]}
