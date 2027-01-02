"""Shared isolation for gptme-sessions tests."""

from __future__ import annotations

import json
import os

import pytest


@pytest.fixture(autouse=True)
def isolate_native_pi_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never let all-harness CLI tests scan a developer's real Pi history."""
    empty_root = tmp_path_factory.getbasetemp() / "no-native-pi-sessions"
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(empty_root))


@pytest.fixture(autouse=True)
def isolate_native_agy_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never let all-harness CLI tests scan a developer's real agy brain."""
    empty_root = tmp_path_factory.getbasetemp() / "no-native-agy-sessions"
    monkeypatch.setenv("AGY_BRAIN_DIR", str(empty_root))


@pytest.fixture(autouse=True)
def isolate_extra_claude_project_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let CLI tests scan a host's archived Claude Code transcripts.

    ``discover_cc_sessions`` adds every root in ``GPTME_CC_EXTRA_PROJECTS_DIRS``
    to the one under ``CLAUDE_HOME``. A test that points ``CLAUDE_HOME`` at a
    fixture still inherited the host archive. On a host whose archive held 58k
    transcripts, ``sync --since all`` read every one of them and the test hung.
    Tests that exercise extra roots set the variable explicitly.
    """
    monkeypatch.delenv("GPTME_CC_EXTRA_PROJECTS_DIRS", raising=False)


@pytest.fixture(autouse=True)
def isolate_session_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never let a test read the host's session ledger.

    ``index`` joins every record of the default ledger. On a host with 128k
    records, three tests in ``test_config.py`` took 37 to 52 seconds each.
    """
    empty_root = tmp_path_factory.getbasetemp() / "no-session-ledger"
    monkeypatch.setenv("GPTME_SESSIONS_DIR", str(empty_root))


@pytest.fixture(autouse=True)
def isolate_ambient_log_root_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host log-root variables out of default-root discovery.

    Discovery honours ``CLAUDE_CONFIG_DIR``, ``CODEX_HOME``, ``XDG_DATA_HOME``
    and ``GPTME_EXTRA_LOGS_DIRS``. Inside a Claude Code session
    ``CLAUDE_CONFIG_DIR`` points at the live config dir, so fixtures that set
    only ``CLAUDE_HOME``-less defaults would scan real transcripts. Tests that
    exercise these variables set them explicitly.
    """
    for name in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "XDG_DATA_HOME",
        "GPTME_EXTRA_LOGS_DIRS",
        "GROK_TRAJECTORY_DIR",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolate_user_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never add the roots in a developer's own config file to a test."""
    missing = tmp_path_factory.getbasetemp() / "no-config" / "config.toml"
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(missing))


@pytest.fixture(autouse=True)
def isolate_ambient_claude_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a launcher's ``CC_SESSION_ID`` out of fixture transcript ownership.

    ``post_session`` falls back to ``CC_SESSION_ID`` as the expected native
    Claude UUID. Inside a Claude Code session that is the running session's
    UUID, so fixtures with their own IDs were rejected as foreign (25 failures).
    Tests that exercise the fallback set it explicitly.
    """
    monkeypatch.delenv("CC_SESSION_ID", raising=False)


@pytest.fixture(autouse=True)
def isolate_live_openrouter_config(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep pytest off operator gptme config.local.toml OpenRouter keys.

    ``_resolve_openrouter_api_key`` / ``_load_config_env`` bind
    ``config_paths=CONFIG_PATHS`` at import. Patching the module name is a
    no-op for those defaults. Trajectory-secret-exposure 2026-11-02 captured
    pytest assertion diffs of live OPENROUTER_API_KEY_JUDGE. Opt out with
    ``@pytest.mark.allow_live_openrouter_config``.
    """
    if request.node.get_closest_marker("allow_live_openrouter_config"):
        return
    for name in list(os.environ):
        if "OPENROUTER_API_KEY" in name:
            monkeypatch.delenv(name, raising=False)
    try:
        from gptme_sessions import judge
    except Exception:
        return
    live_paths = judge.CONFIG_PATHS
    real_load = judge._load_config_env

    def load_config_env(config_paths=live_paths):
        if config_paths is live_paths:
            return {}
        return real_load(config_paths)

    monkeypatch.setattr(judge, "_load_config_env", load_config_env)
    monkeypatch.setattr(judge, "CONFIG_PATHS", ())


# Spawner-provided session lineage env that ``post_session`` falls back to.
# An agent running this suite from inside its own session exports these, and
# they override whatever a test sets via the legacy ``BOB_*`` alias.
_DISPATCH_ENV = (
    "AGENT_DISPATCH_CAUSE",
    "BOB_DISPATCH_CAUSE",
    "AGENT_DISPATCH_KIND",
    "BOB_DISPATCH_KIND",
    "AGENT_DISPATCH_ID",
    "BOB_DISPATCH_ID",
    "PM_DISPATCH_ID",
    "AGENT_PARENT_SESSION_ID",
    "BOB_PARENT_SESSION_ID",
    "GIT_COMMITTER_SESSION_ID",
)


@pytest.fixture(autouse=True)
def isolate_host_dispatch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no inherited dispatch/lineage env.

    Without this, running the suite inside an agent session (which exports
    ``AGENT_DISPATCH_CAUSE`` etc.) fails the dispatch-cause tests, and the
    failures read as "pre-existing" noise that hides real regressions.
    """
    for name in _DISPATCH_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolate_host_git_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the host's global git hooks and signing off throwaway test repos.

    Agent hosts set ``core.hooksPath`` to hooks that enforce an identity
    allowlist, so ``git commit`` as ``test@example.com`` in a tmp repo aborts.
    Env-injected config outranks global and repo config for every git
    subprocess the tests spawn.
    """
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "false")


@pytest.fixture(autouse=True)
def isolate_session_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never read or write the developer's real transcript index."""
    monkeypatch.setenv(
        "GPTME_SESSIONS_INDEX", str(tmp_path_factory.mktemp("session-index") / "index.db")
    )


@pytest.fixture
def recursive_json(monkeypatch: pytest.MonkeyPatch) -> str:
    """A JSON payload that makes ``json.loads`` raise ``RecursionError``.

    A fixed nesting depth cannot reliably overflow the decoder: from 3.15 on the
    limit follows the available C stack, so 100k levels still parse under a
    64 MB stack (``ulimit -s 65536``, or a thread with a large stack). Patch
    ``json.loads`` to raise for a marked payload instead. That is the contract
    the loaders handle, and unlike a depth literal it does not depend on the
    interpreter version or its stack size.
    """
    payload = '"__recursive_json__"'
    real_loads = json.loads

    # First parameter stays named ``s``: json.loads is callable as loads(s=...).
    def loads(s, *args, **kwargs):
        if isinstance(s, str) and payload in s:
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)
    return payload


@pytest.fixture
def allocated_bytes(monkeypatch: pytest.MonkeyPatch):
    """Give selected real files deterministic ``st_blocks`` values.

    File contents and filesystem operations stay real; only ``lstat`` results
    for the selected inodes report fixed allocated-byte counts.
    """
    real_lstat = os.lstat
    allocations: dict[tuple[int, int], int] = {}

    def assign(paths):
        expected: list[int] = []
        for path in paths:
            st = real_lstat(path)
            inode = (st.st_dev, st.st_ino)
            if inode not in allocations:
                allocations[inode] = (len(allocations) + 1) * 1024
            expected.append(allocations[inode])

        def deterministic_lstat(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            allocation = allocations.get((st.st_dev, st.st_ino))
            if allocation is None:
                return st
            # Python 3.15 refuses a name whose value the tuple already gives.
            extra = {n for n in dir(st) if n.startswith("st_")} - {*os.stat_result.__match_args__}
            attrs = {name: getattr(st, name) for name in extra}
            attrs["st_blocks"] = allocation // 512
            return os.stat_result(tuple(st), attrs)

        monkeypatch.setattr(os, "lstat", deterministic_lstat)
        return expected

    return assign
