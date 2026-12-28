"""``config.toml``: extra roots and archives for every command."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import discovery, session_index
from gptme_sessions.config import ConfigError, load_config
from gptme_sessions.reader_cli import cli

STAMP = "2026-03-01T10:00:00Z"
ALL = (date(2026, 1, 1), date(2026, 12, 31))


@pytest.fixture
def write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "config.toml"

    def write(text: str) -> Path:
        path.write_text(text)
        monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(path))
        return path

    return write


@pytest.fixture
def empty_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every default location at an empty directory."""
    for name in ("CLAUDE_HOME", "CODEX_HOME", "GPTME_LOGS_DIR", "COPILOT_STATE_DIR"):
        directory = tmp_path / "default" / name
        directory.mkdir(parents=True)
        monkeypatch.setenv(name, str(directory))
    monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("GPTME_SESSIONS_INDEX", str(tmp_path / "index" / "index.db"))


def _write(path: Path, *rows: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _claude(root: Path) -> Path:
    # Discovery skips transcripts under 4 KiB.
    message = {"role": "user", "content": "hello from laptop " * 300}
    row = {"type": "user", "sessionId": "s1", "timestamp": STAMP, "message": message}
    return _write(root / "-home-me" / "s1.jsonl", row)


def _sessions(root: Path) -> dict[str, Path]:
    """One session per harness under *root*, in that harness's own layout."""
    gptme = _write(
        root / "gptme" / "2026-03-01-talk" / "conversation.jsonl",
        {"role": "user", "content": "hi", "timestamp": STAMP},
    )
    return {
        "gptme": gptme.parent,
        "claude-code": _claude(root / "claude-code"),
        "codex": _write(root / "codex/2026/03/01/rollout-1.jsonl", {"timestamp": STAMP}),
        "copilot-cli": _write(root / "copilot-cli/u1/events.jsonl", {"timestamp": STAMP}),
        "agy": _write(
            root / "agy/u1/.system_generated/logs/transcript.jsonl", {"created_at": STAMP}
        ),
    }


def _roots(root: Path, harnesses) -> str:
    return "".join(f'[[roots]]\nharness = "{h}"\npath = "{root / h}"\n' for h in harnesses)


@pytest.mark.usefixtures("empty_defaults")
def test_roots_add_to_the_defaults_of_every_harness(tmp_path: Path, write_config) -> None:
    sessions = _sessions(tmp_path / "laptop")
    for harness in sessions:
        assert discovery.discover_harness_sessions(harness, *ALL) == []
    write_config(_roots(tmp_path / "laptop", sessions))
    for harness, path in sessions.items():
        assert discovery.discover_harness_sessions(harness, *ALL) == [path], harness
    # index and seal go through discover_paths.
    expected = {p / "conversation.jsonl" if p.is_dir() else p for p in sessions.values()}
    assert set(session_index.discover_paths()) == {p.resolve() for p in expected}


@pytest.mark.usefixtures("empty_defaults")
def test_default_and_configured_roots_are_both_found(
    tmp_path: Path, write_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = _write(tmp_path / "here/sessions/2026/03/02/rollout-2.jsonl", {"timestamp": STAMP})
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "here"))
    there = _sessions(tmp_path / "laptop")["codex"]
    write_config(_roots(tmp_path / "laptop", ["codex"]))
    assert set(discovery.discover_codex_sessions(*ALL)) == {here, there}


@pytest.mark.usefixtures("empty_defaults")
def test_explicit_root_replaces_configured_roots(tmp_path: Path, write_config) -> None:
    sessions = _sessions(tmp_path / "laptop")
    write_config(_roots(tmp_path / "laptop", sessions))
    empty = tmp_path / "empty"
    empty.mkdir()
    for harness in sessions:
        assert discovery.discover_harness_sessions(harness, *ALL, roots=[empty]) == []


@pytest.mark.usefixtures("empty_defaults")
def test_index_refuses_while_a_configured_root_is_missing(tmp_path: Path, write_config) -> None:
    laptop = tmp_path / "laptop"
    _claude(laptop / "claude-code")
    write_config(_roots(laptop, ["claude-code"]))
    run = CliRunner()
    assert run.invoke(cli, ["index"]).exit_code == 0
    laptop.rename(tmp_path / "unmounted")
    # --root does not help: sessions are dropped by path, not by the roots scanned.
    for args in ([], ["--root", f"claude-code={tmp_path / 'default'}"]):
        result = run.invoke(cli, ["index", *args])
        assert result.exit_code == 1
        assert "configured directory missing or empty" in result.output
    # The session is still in the index.
    count = run.invoke(cli, ["sql", "SELECT count(*) AS n FROM sessions", "--json"])
    assert json.loads(count.output)["rows"] == [[1]]


@pytest.mark.usefixtures("empty_defaults")
@pytest.mark.parametrize(
    "gone",
    [
        "empty mount point",
        pytest.param(
            "unreadable parent",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything"),
        ),
    ],
)
def test_index_refuses_when_a_disk_is_gone_but_its_path_is_not(
    tmp_path: Path, write_config, gone: str
) -> None:
    disk = tmp_path / "disk"
    root = disk / "claude-code"
    _claude(root)
    write_config(_roots(disk, ["claude-code"]))
    run = CliRunner()
    assert run.invoke(cli, ["index"]).exit_code == 0
    if gone == "empty mount point":
        (root / "-home-me").rename(tmp_path / "elsewhere")
    else:
        disk.chmod(0)
    try:
        result = run.invoke(cli, ["index"])
        lookup = discovery.find_cc_session_file("s1")
    finally:
        disk.chmod(0o700)
    assert result.exit_code == 1
    assert "configured directory missing or empty" in result.output
    assert lookup is None
    count = run.invoke(cli, ["sql", "SELECT count(*) AS n FROM sessions", "--json"])
    assert json.loads(count.output)["rows"] == [[1]]


@pytest.mark.usefixtures("empty_defaults")
@pytest.mark.parametrize("args", [[], ["--rebuild"]])
def test_a_disk_that_disappears_during_the_run_drops_nothing(
    tmp_path: Path, write_config, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    disk = tmp_path / "disk"
    _claude(disk / "claude-code")
    write_config(_roots(disk, ["claude-code"]))
    run = CliRunner()
    assert run.invoke(cli, ["index"]).exit_code == 0
    discover = session_index.discover_paths

    def unmount_then_discover(*args, **kwargs):
        disk.rename(tmp_path / "unmounted")
        return discover(*args, **kwargs)

    monkeypatch.setattr(session_index, "discover_paths", unmount_then_discover)
    result = run.invoke(cli, ["index", *args])
    assert result.exit_code == 1
    assert "No session was dropped" in result.output
    count = run.invoke(cli, ["sql", "SELECT count(*) AS n FROM sessions", "--json"])
    assert json.loads(count.output)["rows"] == [[1]]


def test_a_caller_with_its_own_paths_needs_no_other_root(tmp_path: Path, write_config) -> None:
    index = tmp_path / "scoped.db"
    disk = tmp_path / "disk"
    on_disk, elsewhere = _claude(disk), _claude(tmp_path / "elsewhere")
    session_index.build_index(index, paths=[on_disk, elsewhere])
    write_config("[[root]]\n")
    session_index.build_index(index, paths=[on_disk])
    write_config(f'[[roots]]\nharness = "claude-code"\npath = "{tmp_path / "unrelated"}"\n')
    elsewhere.unlink()
    assert session_index.build_index(index, paths=[on_disk]).removed == 1
    # But not when it would drop a session of a root that is away.
    write_config(f'[[roots]]\nharness = "claude-code"\npath = "{disk}"\n')
    disk.rename(tmp_path / "unmounted")
    with pytest.raises(session_index.SessionIndexError, match="missing or empty"):
        session_index.build_index(index, paths=[])


@pytest.mark.usefixtures("empty_defaults")
def test_configured_archives_reach_index(
    tmp_path: Path, write_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    write_config(f'archives = ["{sealed}"]\n')
    seen: dict = {}

    def build_index(**kwargs):
        seen.update(kwargs)
        return session_index.BuildStats()

    monkeypatch.setattr(session_index, "build_index", build_index)
    assert CliRunner().invoke(cli, ["index"]).exit_code == 0
    assert seen["archives"] == (sealed,)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("roots = [", "config.toml"),
        ("[[root]]\nharness = 'codex'\npath = '/x'\n", "unknown key root"),
        ("[[roots]]\nharness = 'claude'\npath = '/x'\n", "unknown harness 'claude'"),
        ("[[roots]]\nharness = 'codex'\n", "needs 'harness' and 'path'"),
        ("[[roots]]\nharness = 'codex'\npath = '/x'\nhost = 3\n", "host must be a name"),
        ("[[roots]]\nharness = 'codex'\npath = 'sessions'\n", "absolute path"),
        ("archives = '/x'\n", "list of directories"),
        ("[behavior]\nenable = true\n", r"unknown key in \[behavior\]: enable"),
        ("[behavior]\nenabled = 'no'\n", "must be true or false"),
        ("[behavior]\nqueue_pattern = '('\n", "not a pattern"),
        ("[behavior]\nqueue_pattern = 'a{999999999999999999999}'\n", "not a pattern"),
        ("[behavior]\ndeadline_pattern = 'a{999999999999999999999}'\n", "not a pattern"),
        (f"[behavior]\nqueue_pattern = '{'(' * 5000}a{')' * 5000}'\n", "not a pattern"),
        ("[behavior]\ndeadline_pattern = 'by (.*)'\n", "hour and minute"),
    ],
)
def test_invalid_config_is_an_error(write_config, text: str, message: str) -> None:
    write_config(text)
    with pytest.raises(ConfigError, match=message):
        load_config()
    result = CliRunner().invoke(cli, ["index"])
    assert result.exit_code == 1
    assert message.replace("\\", "") in result.output


@pytest.mark.usefixtures("empty_defaults")
@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[[root]]\n", "unknown key root"),
        ("[behavior]\nqueue_pattern = 'a{999999999999999999999}'\n", "not a pattern"),
        ("[behavior]\ndeadline_pattern = 'a{999999999999999999999}'\n", "not a pattern"),
        (f"[behavior]\nqueue_pattern = '{'(' * 5000}a{')' * 5000}'\n", "not a pattern"),
    ],
)
def test_a_mistake_in_the_file_does_not_break_a_lookup(
    write_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, text: str, message: str
) -> None:
    here = _claude(tmp_path / "here" / "projects")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "here"))
    write_config(text)
    assert discovery.find_cc_session_file("s1") == here
    assert message in caplog.text


@pytest.mark.usefixtures("empty_defaults")
def test_order_is_by_date_across_roots(
    tmp_path: Path, write_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    newer = _write(tmp_path / "here/sessions/2026/03/02/rollout-2.jsonl", {"timestamp": STAMP})
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "here"))
    older = _sessions(tmp_path / "laptop")["codex"]
    write_config(_roots(tmp_path / "laptop", ["codex"]))
    assert discovery.discover_codex_sessions(*ALL) == [older, newer]


@pytest.mark.parametrize(("harness", "child"), [("claude-code", "projects"), ("codex", "sessions")])
def test_a_harness_home_is_an_error(tmp_path: Path, write_config, harness: str, child: str) -> None:
    """Its settings would hide that the directory with the sessions is gone."""
    (tmp_path / "home" / child).mkdir(parents=True)
    write_config(f'[[roots]]\nharness = "{harness}"\npath = "{tmp_path / "home"}"\n')
    with pytest.raises(ConfigError, match=f"use .*/home/{child} instead"):
        load_config()


def test_paths_are_literal(tmp_path: Path, write_config) -> None:
    """A glob would hide that one of its matches is gone, so it counts as missing."""
    odd = tmp_path / "backup[laptop]"
    codex = _sessions(tmp_path / "other")["codex"]
    roots = _roots(tmp_path / "other", ["codex"])
    _claude(odd)
    write_config(roots + f'[[roots]]\nharness = "claude-code"\npath = "{odd}"\n')
    assert load_config().roots["claude-code"] == [odd]
    odd.rename(tmp_path / "unmounted")
    config = load_config()
    assert config.missing == [odd]
    assert config.roots == {"codex": [codex.parents[3]]}
    write_config(f'archives = ["{tmp_path}/*"]\n')
    assert load_config().missing == [tmp_path / "*"]


def test_no_file_changes_nothing() -> None:
    config = load_config()
    assert (config.roots, config.archives, config.missing) == ({}, [], [])
