"""Shared fixtures for the gptodo test suite."""

import os

import pytest

# Env vars that point gptodo at a real workspace. An agent session that exports
# one (Bob's launcher sets GPTODO_TASKS_DIR) would otherwise make CLI tests
# read and rewrite the live tasks directory instead of tmp_path: `gptodo expire`
# tests moved 136 real someday tasks to expired before this fixture existed.
WORKSPACE_ENV_VARS = (
    "GPTODO_TASKS_DIR",
    # Read by load_tasks callers (utils.TASKS_PATH_ENV); a leaked value would
    # make the new ordering tests read the live named stores.
    "GPTODO_TASKS_PATH",
    "TASKS_REPO_ROOT",
    "GPTODO_GATE_RECEIPTS",
)


@pytest.fixture(autouse=True)
def _isolate_workspace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in WORKSPACE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep fixture repos from inheriting the host's git configuration.

    A global ``core.hooksPath`` (an agent host installs commit guards there)
    otherwise runs inside every temp repo, so a fixture ``git commit`` exits 1
    and the archive tests fail on that host while passing in CI.
    """
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def _isolate_cache_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep `gptodo show`'s probe-receipt index out of the real ~/.cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("xdg-cache")))
