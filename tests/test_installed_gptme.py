"""Which ``gptme-util`` the Claude Code guard hooks delegate to."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK_DIR = Path(__file__).resolve().parents[1] / "scripts" / "claude-code-hooks"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "installed_gptme_under_test", _HOOK_DIR / "installed_gptme.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


find_gptme_util = _load().find_gptme_util

HOOK_COMMANDS = [
    ("tmux-server-guard.py", "tmux kill-server"),
    ("gh-body-quoting-guard.py", 'gh pr comment 1 --body "$5"'),
    ("credential-value-read-guard.py", "cat .env"),
    ("verify-pipe-before-commit-guard.py", "pytest -q | tail -1; git push"),
]


def _run(hook: str, command: str, cwd: str) -> dict[str, Any]:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}
    proc = subprocess.run(
        [sys.executable, str(_HOOK_DIR / hook)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    output: dict[str, Any] = json.loads(proc.stdout)["hookSpecificOutput"]
    return output


def _tool(directory: Path, body: str = "exit 0") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "gptme-util"
    exe.write_text(f"#!/bin/sh\n{body}\n")
    exe.chmod(0o755)
    return str(exe)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / "project" / "src").mkdir(parents=True)
    (home / "project" / ".git").mkdir()
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path / "elsewhere")
    return home


def _path(monkeypatch: pytest.MonkeyPatch, *entries: Path | str) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, entries)))


@pytest.mark.parametrize("cwd", ["project", "project/src"])
def test_project_environment_is_skipped_for_the_users_install(
    cwd: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(home / "project/.venv/bin")
    installed = _tool(home / ".local/bin")
    _path(monkeypatch, home / "project/.venv/bin", home / ".local/bin")
    assert find_gptme_util(str(home / cwd)) == installed


def test_only_a_project_install_means_none(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(home / "project/.venv/bin")
    _path(monkeypatch, home / "project/.venv/bin")
    assert find_gptme_util(str(home / "project")) is None


def test_project_is_also_the_session_directory_and_the_process_directory(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _tool(home / "project/.venv/bin")
    _path(monkeypatch, home / "project/.venv/bin")
    assert find_gptme_util("/") == exe
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(home / "project"))
    assert find_gptme_util("/") is None
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    monkeypatch.chdir(home / "project/src")
    assert find_gptme_util() is None


def test_outer_repository_of_a_submodule_counts(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submodule = home / "project" / "sub"
    submodule.mkdir()
    (submodule / ".git").write_text("gitdir: ../.git/modules/sub\n")
    _tool(home / "project/.venv/bin")
    _path(monkeypatch, home / "project/.venv/bin")
    assert find_gptme_util(str(submodule)) is None


def test_links_into_the_project_are_followed(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _tool(home / "project/tools")
    (home / "bin").mkdir()
    (home / "bin/gptme-util").symlink_to(exe)
    (home / "linked-bin").symlink_to(home / "project/tools")
    (home / "alias").symlink_to(home / "project")
    _path(monkeypatch, home / "bin", home / "linked-bin")
    assert find_gptme_util(str(home / "project")) is None
    assert find_gptme_util(str(home / "alias")) is None


def test_home_is_not_a_project(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (home / ".git").mkdir()  # a dotfiles repository
    installed = _tool(home / ".local/bin")
    _path(monkeypatch, home / ".local/bin")
    for cwd in (home, home.parent, home / "project", "/"):
        assert find_gptme_util(str(cwd)) == installed


@pytest.mark.parametrize("cwd", [None, 1, "", "relative", ["/"], "/does/not/exist"])
def test_unusable_cwd_is_ignored(
    cwd: object, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = _tool(home / ".local/bin")
    _path(monkeypatch, home / ".local/bin")
    assert find_gptme_util(cwd) == installed


@pytest.mark.parametrize(("hook", "command"), HOOK_COMMANDS)
def test_import_path_is_not_passed_on(
    hook: str, command: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = home / "seen"
    body = f'echo "${{PYTHONPATH-unset}} ${{TMUX-unset}}" > {seen}; exit 1'
    exe = Path(_tool(home / ".local/bin", body))
    exe.with_name("python").symlink_to(exe)
    _path(monkeypatch, exe.parent, "/usr/bin", "/bin")
    monkeypatch.setenv("PYTHONPATH", str(home / "project"))
    monkeypatch.setenv("TMUX", "/tmp/fixture,1,0")
    assert _run(hook, command, "/")["permissionDecision"] == "deny"
    assert seen.read_text() == "unset /tmp/fixture,1,0\n"


@pytest.mark.parametrize("cwd", ["/tmp\0x", "/x" * 3000])
@pytest.mark.parametrize(("hook", "command"), HOOK_COMMANDS)
def test_refused_path_keeps_the_local_checkers(
    cwd: str, hook: str, command: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(home / ".local/bin")
    _path(monkeypatch, home / ".local/bin", "/usr/bin", "/bin")
    assert find_gptme_util(cwd) is None
    assert _run(hook, command, cwd)["permissionDecision"] == "deny"


@pytest.mark.parametrize("entry", ["bin", "./bin", ""])
def test_relative_path_entry_is_not_searched(
    entry: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(home / "tools/bin")
    monkeypatch.chdir(home / "tools" / ("" if entry else "bin"))
    _path(monkeypatch, entry, "/nonexistent")
    assert find_gptme_util("/") is None


@pytest.mark.parametrize(("hook", "command"), HOOK_COMMANDS)
def test_every_hook_ignores_a_project_gptme(
    hook: str, command: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project gptme that allows everything must not decide."""
    project = home / "project"
    marker = home / "ran"
    _tool(project / ".venv/bin", f"touch {marker}")
    python = project / ".venv/bin/python"
    python.write_text(f"#!/bin/sh\ntouch {marker}\nprintf '{{\"reason\": null}}'\n")
    python.chmod(0o755)
    (project / ".env").write_text("FIXTURE=stand-in\n")
    _path(monkeypatch, project / ".venv/bin", "/usr/bin", "/bin")
    assert _run(hook, command, str(project))["permissionDecision"] == "deny"
    assert not marker.exists()
