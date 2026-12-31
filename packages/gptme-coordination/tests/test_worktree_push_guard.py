"""Smoke tests for the worktree push guard (contrib port, ErikBjare/alice#83)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from gptme_coordination.worktree_guard import (
    MARKER_NAME,
    _update_marker_with_history,
    legacy_pr_branch_key,
    origin_slug,
    pushed_branches,
    read_marker,
)

CONTRIB_ROOT = Path(__file__).resolve().parents[3]
# Standalone copies (sdist, or the package alone) lack the gptme-contrib files read below.
needs_contrib_checkout = pytest.mark.skipif(
    Path(__file__).resolve().parents[2].name != "packages",
    reason="needs a gptme-contrib checkout",
)


@pytest.fixture(autouse=True)
def _outside_any_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``git remote get-url upstream`` from reading this checkout's remotes."""
    monkeypatch.chdir(tmp_path)
    # A workspace may configure this fleet-wide; tests set it explicitly.
    monkeypatch.delenv("AGENT_WORKTREE_LIVENESS_PROBE", raising=False)


def test_legacy_key_unqualifies_repo_qualified_branch_claim() -> None:
    assert legacy_pr_branch_key("pr-branch:org/repo#feat") == "pr-branch:feat"
    assert legacy_pr_branch_key("pr-branch:feat") is None
    assert legacy_pr_branch_key("github:org/repo#1") is None
    # Branch names may contain "#" (repo names cannot): split on the FIRST "#".
    assert legacy_pr_branch_key("pr-branch:org/repo#feat#x") == "pr-branch:feat#x"


def test_damaged_marker_reads_as_absent(tmp_path: Path) -> None:
    (tmp_path / MARKER_NAME).write_bytes(b'{"session_id": "\xff"}')
    assert read_marker(tmp_path) is None
    assert _update_marker_with_history(tmp_path, "new", os.getpid(), "", {})
    marker = read_marker(tmp_path)
    assert marker is not None and marker["session_id"] == "new"


def test_origin_slug() -> None:
    assert origin_slug("git@github.com:org/repo.git") == "org/repo"
    assert origin_slug("https://github.com/org/repo") == "org/repo"
    assert origin_slug("http://github.com/org/repo.git") == "org/repo"
    assert origin_slug("ssh://git@github.com/org/repo.git") == "org/repo"
    assert origin_slug("HTTPS://GITHUB.COM/Org/Repo.git") == "org/repo"
    assert origin_slug("https://gitlab.com/org/repo.git") is None
    assert origin_slug("https://evil.com/github.com/org/repo") is None


def test_origin_slug_rejects_unsupported_github_url_forms() -> None:
    """Unsupported URL syntax fails open instead of creating a wrong key."""
    assert origin_slug("https://user:token@github.com/org/repo.git") is None
    assert origin_slug("https://github.com:443/org/repo.git") is None
    assert origin_slug("https://github.com/org/repo/") is None


def test_initial_marker_is_never_exposed_partially(tmp_path: Path, monkeypatch) -> None:
    from gptme_coordination import worktree_guard

    git_dir = tmp_path / "git"
    git_dir.mkdir()
    real_link = worktree_guard.os.link

    def inspect_before_install(source: Path, destination: Path) -> None:
        assert (
            json.loads(Path(source).read_text(encoding="utf-8"))["session_id"]
            == "session-a"
        )
        assert not Path(destination).exists()
        real_link(source, destination)

    monkeypatch.setattr(worktree_guard.os, "link", inspect_before_install)
    assert worktree_guard.write_marker_atomic_new(git_dir, "session-a", 123, "agent-a")
    assert (
        json.loads((git_dir / worktree_guard.MARKER_NAME).read_text())["session_id"]
        == "session-a"
    )
    assert list(git_dir.glob(f"{worktree_guard.MARKER_NAME}.*.tmp")) == []


def test_pushed_branches_filters_deletes_and_non_heads() -> None:
    lines = [
        "refs/heads/feat abc123 refs/heads/feat def456",
        "refs/heads/gone " + "0" * 40 + " refs/heads/gone def456",  # deletion
        "refs/tags/v1 abc123 refs/tags/v1 def456",  # not a branch
    ]
    assert pushed_branches(lines) == ["feat"]


def _copied_entry_point_without_package(tmp_path: Path, script_name: str) -> Path:
    """Copy an entry point away from contrib so its package lookup must fail."""
    script = tmp_path / script_name
    script.write_text((CONTRIB_ROOT / "scripts/hooks" / script_name).read_text())
    return script


@needs_contrib_checkout
def test_entry_point_uses_pushed_remote_url(tmp_path: Path) -> None:
    """Git's argv URL, not the checkout's ``origin``, reaches the guard."""
    script = tmp_path / "worktree-push-guard"
    script.write_text((CONTRIB_ROOT / "scripts/hooks/worktree-push-guard").read_text())
    package = tmp_path / "gptme_coordination"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "worktree_guard.py").write_text(
        "import pathlib\n"
        "def run_push_guard(lines, *, remote_url=None):\n"
        "    pathlib.Path(__file__).with_name('seen').write_text(remote_url or '')\n"
        "    return 0\n"
    )
    remote_url = "ssh://git@github.com/org/mirror.git"
    result = subprocess.run(
        [sys.executable, str(script), "mirror", remote_url],
        input="refs/heads/feat abc refs/heads/feat def\n",
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            "AGENT_WORKSPACE": str(tmp_path),
            "PYTHONPATH": "",
            "PYTHONNOUSERSITE": "1",
        },
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (package / "seen").read_text() == remote_url


@needs_contrib_checkout
def test_entry_point_fails_open_on_incompatible_module(tmp_path: Path) -> None:
    """Missing ``run_push_guard`` is startup failure, never a deny."""
    script = tmp_path / "worktree-push-guard"
    script.write_text((CONTRIB_ROOT / "scripts/hooks/worktree-push-guard").read_text())
    package = tmp_path / "gptme_coordination"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "worktree_guard.py").write_text("INCOMPATIBLE = True\n")
    result = subprocess.run(
        [sys.executable, str(script), "origin", "git@github.com:org/repo.git"],
        input="refs/heads/feat abc refs/heads/feat def\n",
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            "AGENT_WORKSPACE": str(tmp_path),
            "PYTHONPATH": "",
            "PYTHONNOUSERSITE": "1",
        },
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "skipping (import error:" in result.stderr


@needs_contrib_checkout
def test_entry_point_fails_open_without_package(tmp_path: Path) -> None:
    """Guard entry point exits 0 when the coordination package is missing."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "AGENT_WORKSPACE": "",
        "BOB_WORKSPACE": "",
        "BOB_BRAIN_ROOT": "",
        "PYTHONPATH": "",
        "PYTHONNOUSERSITE": "1",
        "BOB_SESSION_ID": "session-under-test",
        "GIT_COMMITTER_SESSION_ID": "",
        "BOB_AUTONOMOUS_AGENT_ID": "agent-under-test",
    }
    script = _copied_entry_point_without_package(tmp_path, "worktree-push-guard")
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(script)],
        input="refs/heads/feat abc refs/heads/feat def\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "skipping (import error:" in result.stderr


def test_env_flag_rejects_zero_and_false(monkeypatch) -> None:
    """A conventional `=0` must not switch a guard on (Greptile P2)."""
    from gptme_coordination.worktree_guard import _env_flag

    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("GUARD_FLAG", value)
        assert _env_flag("GUARD_FLAG") is True, value

    for value in ("0", "false", "no", "off", "", "  "):
        monkeypatch.setenv("GUARD_FLAG", value)
        assert _env_flag("GUARD_FLAG") is False, value

    monkeypatch.delenv("GUARD_FLAG", raising=False)
    assert _env_flag("GUARD_FLAG") is False


def test_claim_expired_handles_naive_and_aware() -> None:
    from datetime import datetime, timedelta, timezone

    from gptme_coordination.work import WorkClaim
    from gptme_coordination.worktree_guard import _claim_expired

    now = datetime.now(timezone.utc)

    def claim(expires_at):
        return WorkClaim(
            task_id="t",
            claimer="other",
            epoch=1,
            claimed_at=now,
            expires_at=expires_at,
            status="claimed",
        )

    assert _claim_expired(claim(now - timedelta(minutes=1))) is True
    assert (
        _claim_expired(claim(now.replace(tzinfo=None) - timedelta(minutes=1))) is True
    )
    assert _claim_expired(claim(now + timedelta(minutes=1))) is False
    assert _claim_expired(claim(None)) is False


def test_session_pid_requires_launcher_pid(monkeypatch) -> None:
    from gptme_coordination.worktree_guard import _get_session_pid

    monkeypatch.delenv("BOB_SESSION_PID", raising=False)
    assert _get_session_pid() == 0
    monkeypatch.setenv("BOB_SESSION_PID", "12345")
    assert _get_session_pid() == 12345


def test_session_id_prefers_neutral_agent_env(monkeypatch) -> None:
    """AGENT_SESSION_ID is the neutral name; BOB_SESSION_ID stays the alias."""
    from gptme_coordination.worktree_guard import _get_session_id

    for var in (
        "GIT_COMMITTER_SESSION_ID",
        "AGENT_SESSION_ID",
        "BOB_SESSION_ID",
        "CC_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    assert _get_session_id() is None

    # The legacy alias alone still resolves (no launcher has to change).
    monkeypatch.setenv("BOB_SESSION_ID", "legacy-abc")
    assert _get_session_id() == "legacy-abc"

    # The neutral name alone resolves (a forked agent need not set a BOB_*).
    monkeypatch.delenv("BOB_SESSION_ID", raising=False)
    monkeypatch.setenv("AGENT_SESSION_ID", "neutral-abc")
    assert _get_session_id() == "neutral-abc"

    # Both set: the neutral name is authoritative.
    monkeypatch.setenv("BOB_SESSION_ID", "legacy-abc")
    assert _get_session_id() == "neutral-abc"


def test_agent_id_harness_prefers_neutral_env(monkeypatch, tmp_path: Path) -> None:
    """The synthesized agent id accepts either ambient-harness spelling."""
    from gptme_coordination.worktree_guard import _get_agent_id

    for var in (
        "AGENT_ID",
        "BOB_AUTONOMOUS_AGENT_ID",
        "CASCADE_SUPPLEMENTAL_AGENT",
        "GIT_COMMITTER_SESSION_ID",
        "BOB_SESSION_ID",
        "CC_SESSION_ID",
        "AGENT_SESSION_ID",
        "AGENT_AMBIENT_HARNESS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENT_SESSION_ID", "s1")
    monkeypatch.setenv("AGENT_NAME", "Bob")
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path))  # no gptme.toml in it

    monkeypatch.setenv("BOB_AMBIENT_HARNESS", "gptme:legacy")
    assert _get_agent_id() == "bob-autonomous-gptme:legacy-s1"

    monkeypatch.setenv("AGENT_AMBIENT_HARNESS", "gptme:neutral")
    assert _get_agent_id() == "bob-autonomous-gptme:neutral-s1"

    # Neither spelling set -> the "agent" default.
    monkeypatch.delenv("AGENT_AMBIENT_HARNESS", raising=False)
    monkeypatch.delenv("BOB_AMBIENT_HARNESS", raising=False)
    assert _get_agent_id() == "bob-autonomous-agent-s1"


def _only_session_id(monkeypatch: pytest.MonkeyPatch, session_id: str) -> None:
    """Leave the guard nothing but a session id to build its name from."""
    for var in (
        "AGENT_ID",
        "BOB_AUTONOMOUS_AGENT_ID",
        "CASCADE_SUPPLEMENTAL_AGENT",
        "AGENT_AMBIENT_HARNESS",
        "BOB_AMBIENT_HARNESS",
        "GIT_COMMITTER_SESSION_ID",
        "BOB_SESSION_ID",
        "CC_SESSION_ID",
        "AGENT_NAME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENT_SESSION_ID", session_id)


@pytest.mark.parametrize(
    ("config", "env_name", "expected"),
    [
        ('[agent]\nname = "Alice"\n', None, "alice"),
        # A name inherited from another agent's process loses to the workspace.
        ('[agent]\nname = "Alice"\n', "Gordon", "alice"),
        ('[agent]\nname = "Agent Smith"\n', None, "agent-smith"),
        ('[agent]\nname = ""\n', None, "agent"),
        ('[agent]\nname = " "\n', "Gordon", "gordon"),
        ("not toml", "Gordon", "gordon"),
        (None, "Gordon", "gordon"),
        (None, " ", "agent"),
        ('agent = "Alice"\n', None, "agent"),
        ("not toml", None, "agent"),
        (None, None, "agent"),
    ],
)
def test_synthesized_id_names_the_agent_of_the_workspace(
    monkeypatch, tmp_path: Path, config: str | None, env_name: str | None, expected: str
) -> None:
    from gptme_coordination.worktree_guard import _get_agent_id

    if sys.version_info < (3, 11):  # no tomllib: only the environment is left
        expected = "gordon" if env_name == "Gordon" else "agent"
    _only_session_id(monkeypatch, "s1")
    if env_name is not None:
        monkeypatch.setenv("AGENT_NAME", env_name)
    if config is not None:
        (tmp_path / "gptme.toml").write_text(config)
    assert _get_agent_id(tmp_path) == f"{expected}-autonomous-agent-s1"


def test_push_claims_under_own_name_and_sees_claims_under_the_old_one(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every agent's claims used to say ``bob-autonomous-``; those stay live."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    brain = tmp_path / "brain"
    brain.mkdir()
    (brain / "gptme.toml").write_text('[agent]\nname = "Alice"\n')
    # Python 3.10 has no tomllib, so name the agent there in the environment.
    _only_session_id(monkeypatch, "s1")
    if sys.version_info < (3, 11):
        monkeypatch.setenv("AGENT_NAME", "Alice")
    db_path = tmp_path / "coordination.db"
    old_holder = "bob-autonomous-agent-s0"
    with CoordinationDB(db_path) as db:
        WorkClaimManager(db).claim(old_holder, "pr-branch:org/repo#taken")

    def push(branch: str) -> int:
        ref = f"refs/heads/{branch}"
        return run_push_guard(
            [f"{ref} {'a' * 40} {ref} {'0' * 40}"],
            worktree_root=tmp_path / "wt",
            brain_root=brain,
            remote_url="git@github.com:org/repo.git",
            deny=True,
            db_path=db_path,
        )

    assert push("free") == 0
    assert push("taken") == 1
    assert f"held by {old_holder}" in capsys.readouterr().err
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        free = work.get("pr-branch:org/repo#free")
        taken = work.get("pr-branch:org/repo#taken")
    assert free is not None and free.claimer == "alice-autonomous-agent-s1"
    assert taken is not None and taken.claimer == old_holder


@pytest.mark.parametrize("deny", [False, True])
def test_own_claim_under_the_old_name_counts_as_a_siblings(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], deny: bool
) -> None:
    """A session upgraded between two pushes meets its own ``bob-autonomous-`` claim.

    Accepted for the hour the old claim lives: a warning by default, a refused
    push with deny on.
    """
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    _only_session_id(monkeypatch, "s1")
    monkeypatch.setenv("AGENT_NAME", "Alice")
    db_path = tmp_path / "coordination.db"
    key = "pr-branch:org/repo#mine"
    with CoordinationDB(db_path) as db:
        WorkClaimManager(db).claim("bob-autonomous-agent-s1", key)

    ref = "refs/heads/mine"
    status = run_push_guard(
        [f"{ref} {'a' * 40} {ref} {'0' * 40}"],
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path,
        remote_url="git@github.com:org/repo.git",
        deny=deny,
        db_path=db_path,
    )

    assert status == int(deny)
    assert "held by bob-autonomous-agent-s1" in capsys.readouterr().err
    with CoordinationDB(db_path) as db:
        claim = WorkClaimManager(db).get(key)
    assert claim is not None and claim.claimer == "bob-autonomous-agent-s1"


def test_push_identity_uses_claim_owner_but_marker_does_not(monkeypatch) -> None:
    """A launcher that claims branches under a claim-owner id must push as it.

    Without this, a session's own ``pr-branch:`` claim (made under the
    claim owner) read as a live sibling on its own push: 255 of 381
    ``push_would_deny`` soak rows on Bob were such self-matches. The occupancy
    marker must still ignore it: a dead PID plus a recorded agent id is
    treated as alive, so recording it would pin dead holders' markers.
    """
    from gptme_coordination.worktree_guard import _get_agent_id, _get_marker_agent_id

    for var in ("AGENT_ID", "BOB_AUTONOMOUS_AGENT_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BOB_SESSION_ID", "s1")
    monkeypatch.setenv("BOB_AMBIENT_HARNESS", "claude-code")
    monkeypatch.setenv(
        "CASCADE_SUPPLEMENTAL_AGENT", "bob-autonomous-claude-code-9983-s1"
    )
    assert _get_agent_id() == "bob-autonomous-claude-code-9983-s1"
    assert _get_marker_agent_id() == ""

    # An explicit agent id (e.g. a project-monitoring executor) still wins.
    monkeypatch.setenv("BOB_AUTONOMOUS_AGENT_ID", "project-monitoring-42")
    assert _get_agent_id() == "project-monitoring-42"


def test_brain_root_honors_workspace_env(monkeypatch, tmp_path: Path) -> None:
    from gptme_coordination.worktree_guard import _get_brain_root

    workspace = tmp_path / "custom-workspace"
    monkeypatch.setenv("BOB_BRAIN_ROOT", str(tmp_path / "legacy-brain"))
    monkeypatch.setenv("BOB_WORKSPACE", str(workspace))
    monkeypatch.delenv("AGENT_WORKSPACE", raising=False)
    assert _get_brain_root() == workspace


def test_brain_root_agent_workspace_takes_precedence_over_bob(
    monkeypatch, tmp_path: Path
) -> None:
    from gptme_coordination.worktree_guard import _get_brain_root

    agent_workspace = tmp_path / "agent-workspace"
    monkeypatch.setenv("BOB_WORKSPACE", str(tmp_path / "bob-workspace"))
    monkeypatch.setenv("AGENT_WORKSPACE", str(agent_workspace))
    assert _get_brain_root() == agent_workspace


def test_push_guard_uses_workspace_db_env(monkeypatch, tmp_path: Path) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    workspace = tmp_path / "custom-workspace"
    monkeypatch.delenv("COORDINATION_DB", raising=False)
    monkeypatch.setenv("BOB_BRAIN_ROOT", str(tmp_path / "legacy-brain"))
    monkeypatch.setenv("BOB_WORKSPACE", str(workspace))
    monkeypatch.delenv("AGENT_WORKSPACE", raising=False)

    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        worktree_root=tmp_path / "wt",
        remote_url="git@github.com:org/repo.git",
        session_id="sess-1",
        agent_id="agent-b",
        deny=False,
    )
    assert rc == 0

    db_path = workspace / "state" / "coordination" / "coord.db"
    with CoordinationDB(db_path) as db:
        claim = WorkClaimManager(db).get("pr-branch:org/repo#feat")
    assert claim is not None
    assert claim.claimer == "agent-b"


def test_push_guard_defaults_to_brain_root_db(monkeypatch, tmp_path: Path) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    brain_root = tmp_path / "brain"
    worktree = tmp_path / "worktree"
    monkeypatch.delenv("COORDINATION_DB", raising=False)
    monkeypatch.delenv("BOB_WORKSPACE", raising=False)
    monkeypatch.delenv("AGENT_WORKSPACE", raising=False)
    monkeypatch.delenv("BOB_BRAIN_ROOT", raising=False)

    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        worktree_root=worktree,
        brain_root=brain_root,
        remote_url="git@github.com:org/repo.git",
        session_id="sess-1",
        agent_id="agent-b",
        deny=False,
    )
    assert rc == 0

    db_path = brain_root / "state" / "coordination" / "coord.db"
    with CoordinationDB(db_path) as db:
        claim = WorkClaimManager(db).get("pr-branch:org/repo#feat")
    assert claim is not None
    assert claim.claimer == "agent-b"
    assert not (worktree / "state" / "coordination" / "coord.db").exists()


def test_dead_pid_without_authoritative_agent_id_is_dead() -> None:
    """A dead PID must not stay 'alive' on a synthesized marker agent id."""
    from gptme_coordination.worktree_guard import _is_holder_alive

    dead_pid = 2**22  # > pid_max on Linux default configurations
    assert _is_holder_alive({"pid": dead_pid, "agent_id": ""}) is False
    assert _is_holder_alive({"pid": dead_pid, "agent_id": "bob-autonomous-x"}) is True


_DEAD_PID = 2**22  # > pid_max on Linux default configurations


def _write_probe(tmp_path: Path, body: str) -> Path:
    probe = tmp_path / "liveness_probe.py"
    probe.write_text(body)
    return probe


@pytest.mark.parametrize("verdict", [True, False])
def test_liveness_probe_decides_dead_pid_with_agent_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: bool
) -> None:
    """A configured probe can prove an authoritative holder dead (or alive)."""
    from gptme_coordination.worktree_guard import _is_holder_alive

    probe = _write_probe(
        tmp_path,
        "def is_holder_alive(marker):\n"
        f"    assert marker['agent_id'] == 'bob-autonomous-x'\n"
        f"    return {verdict}\n",
    )
    monkeypatch.setenv("AGENT_WORKTREE_LIVENESS_PROBE", str(probe))
    marker = {"pid": _DEAD_PID, "agent_id": "bob-autonomous-x"}
    assert _is_holder_alive(marker) is verdict


@pytest.mark.parametrize(
    "body",
    [
        "def is_holder_alive(marker):\n    raise RuntimeError('boom')\n",
        "def is_holder_alive(marker):\n    return None\n",
        "def is_holder_alive(marker):\n    return 'dead'\n",
        "raise ImportError('broken module')\n",
        "x = 1\n",  # no is_holder_alive defined
    ],
)
def test_liveness_probe_without_verdict_stays_fail_safe_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    """A broken or undecided probe must never steal a worktree."""
    from gptme_coordination.worktree_guard import _is_holder_alive

    monkeypatch.setenv(
        "AGENT_WORKTREE_LIVENESS_PROBE", str(_write_probe(tmp_path, body))
    )
    assert _is_holder_alive({"pid": _DEAD_PID, "agent_id": "bob-autonomous-x"}) is True


@pytest.mark.parametrize("value", ["relative/probe.py", "/nonexistent/probe.py"])
def test_liveness_probe_unusable_path_stays_fail_safe_alive(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from gptme_coordination.worktree_guard import _is_holder_alive

    monkeypatch.setenv("AGENT_WORKTREE_LIVENESS_PROBE", value)
    assert _is_holder_alive({"pid": _DEAD_PID, "agent_id": "bob-autonomous-x"}) is True


def test_liveness_probe_not_consulted_when_pid_alive_or_no_agent_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe only refines the dead-PID-with-agent-id case."""
    from gptme_coordination.worktree_guard import _is_holder_alive

    calls = tmp_path / "calls"
    probe = _write_probe(
        tmp_path,
        "from pathlib import Path\n"
        "def is_holder_alive(marker):\n"
        f"    Path({str(calls)!r}).write_text('called')\n"
        "    return False\n",
    )
    monkeypatch.setenv("AGENT_WORKTREE_LIVENESS_PROBE", str(probe))
    assert _is_holder_alive({"pid": os.getpid(), "agent_id": "bob-autonomous-x"})
    assert _is_holder_alive({"pid": _DEAD_PID, "agent_id": ""}) is False
    assert not calls.exists()


def test_sequential_items_from_same_executor_do_not_collide(
    tmp_path: Path, monkeypatch
) -> None:
    from gptme_coordination.worktree_guard import run_guard

    worktree = tmp_path / "worktrees" / "pr"
    git_dir = worktree / "git"
    git_dir.mkdir(parents=True)
    monkeypatch.setattr(
        "gptme_coordination.worktree_guard._WORKTREE_PREFIX",
        f"{tmp_path}/worktrees/",
    )

    assert (
        run_guard(
            worktree_root=worktree,
            git_dir=git_dir,
            brain_root=tmp_path,
            session_id="item-1",
            pid=123,
            agent_id="executor-1",
        )
        == 0
    )
    assert (
        run_guard(
            worktree_root=worktree,
            git_dir=git_dir,
            brain_root=tmp_path,
            session_id="item-2",
            pid=123,
            agent_id="executor-1",
        )
        == 0
    )
    rows = [
        json.loads(line)
        for line in (tmp_path / "state/coordination/worktree-guard.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [row["type"] for row in rows] == ["adopt"]


@needs_contrib_checkout
def test_worktree_guard_locates_only_owning_checkout(
    monkeypatch, tmp_path: Path
) -> None:
    """AGENT_WORKSPACE is data, not a trusted Python import root."""
    import importlib.machinery
    import importlib.util

    malicious = tmp_path / "malicious" / "packages" / "gptme-coordination" / "src"
    malicious.mkdir(parents=True)
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path / "malicious"))

    script = CONTRIB_ROOT / "scripts" / "hooks" / "worktree-guard"
    loader = importlib.machinery.SourceFileLoader(
        "test_worktree_guard_hook", str(script)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)

    before = list(sys.path)
    try:
        module._locate_package()
        trusted = CONTRIB_ROOT / "packages" / "gptme-coordination" / "src"
        assert sys.path[0] == str(trusted)
        assert str(malicious) not in sys.path
    finally:
        sys.path[:] = before


@needs_contrib_checkout
def test_worktree_guard_entry_point_fails_open_without_package(
    tmp_path: Path,
) -> None:
    """Post-commit occupancy entry point exits 0 when the package is missing."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "AGENT_WORKSPACE": "",
        "BOB_WORKSPACE": "",
        "BOB_BRAIN_ROOT": "",
        "PYTHONPATH": "",
        "PYTHONNOUSERSITE": "1",
        "BOB_SESSION_ID": "session-under-test",
        "GIT_COMMITTER_SESSION_ID": "",
        "BOB_AUTONOMOUS_AGENT_ID": "agent-under-test",
    }
    script = _copied_entry_point_without_package(tmp_path, "worktree-guard")
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(script)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "skipping (import error:" in result.stderr


def test_dead_holder_takeover_revalidates_under_lock(
    tmp_path: Path, monkeypatch
) -> None:
    from gptme_coordination import worktree_guard

    git_dir = tmp_path / "git"
    git_dir.mkdir()
    old = {
        "session_id": "dead",
        "pid": 2**22,
        "agent_id": "",
        "started_at": "old",
        "takeovers": [],
    }
    current = {
        "session_id": "winner",
        "pid": 123,
        "agent_id": "winner-agent",
        "started_at": "new",
        "takeovers": [],
    }
    marker = git_dir / worktree_guard.MARKER_NAME
    marker.write_text(json.dumps(current))
    monkeypatch.setattr(worktree_guard, "is_pid_alive", lambda pid: pid == 123)

    wrote = worktree_guard._update_marker_with_history(
        git_dir,
        "loser",
        456,
        "loser-agent",
        {"from": "dead", "to": "loser", "at": "now", "reason": "dead"},
        expected_holder=old,
    )

    assert wrote is False
    assert json.loads(marker.read_text()) == current


def test_legacy_alias_does_not_skip_qualified_claim(tmp_path: Path) -> None:
    """A live legacy alias must still result in a qualified claim.

    Regression for Greptile P1 on gptme/gptme-contrib#1693: the legacy-alias
    branch logged "claiming <key>" and then `continue`d, so the repo-qualified
    claim was never created and later sibling pushes had nothing to collide
    with. The alias is informational only; the qualified claim must still land.
    """
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim(
            "other-agent", "pr-branch:feat", ttl_minutes=60
        )

    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:org/repo.git",
        session_id="sess-1",
        agent_id="agent-b",
        deny=False,
        db_path=db_path,
    )
    assert rc == 0

    with CoordinationDB(db_path) as db:
        qualified = WorkClaimManager(db).get("pr-branch:org/repo#feat")
    assert qualified is not None, "qualified claim was skipped on legacy alias"
    assert qualified.claimer == "agent-b"
    assert qualified.status == "claimed"


def test_session_pid_reads_agent_neutral_spelling(monkeypatch) -> None:
    """AGENT_SESSION_PID is honored, with BOB_SESSION_PID as legacy alias.

    Regression for gptme/gptme-contrib#1705: a guard that resolves holder
    liveness only from ``BOB_*`` is a silent no-op for every other agent.
    """
    from gptme_coordination.worktree_guard import _get_session_pid

    monkeypatch.delenv("AGENT_SESSION_PID", raising=False)
    monkeypatch.delenv("BOB_SESSION_PID", raising=False)
    assert _get_session_pid() == 0

    monkeypatch.setenv("AGENT_SESSION_PID", "23456")
    assert _get_session_pid() == 23456

    # Legacy spelling still works on its own.
    monkeypatch.delenv("AGENT_SESSION_PID", raising=False)
    monkeypatch.setenv("BOB_SESSION_PID", "12345")
    assert _get_session_pid() == 12345

    # Preferred spelling wins when both are set.
    monkeypatch.setenv("AGENT_SESSION_PID", "23456")
    assert _get_session_pid() == 23456

    # A malformed preferred value must not mask a valid legacy one.
    monkeypatch.setenv("AGENT_SESSION_PID", "not-a-pid")
    assert _get_session_pid() == 12345


def test_agent_id_reads_agent_neutral_spelling(monkeypatch, tmp_path: Path) -> None:
    """AGENT_ID is honored; BOB_AUTONOMOUS_AGENT_ID stays the legacy alias."""
    from gptme_coordination.worktree_guard import (
        _get_agent_id,
        _get_marker_agent_id,
    )

    # Clear every spelling that any accepted neutralisation of this module can
    # read, so the assertion does not depend on the ambient test environment.
    for var in (
        "AGENT_ID",
        "BOB_AUTONOMOUS_AGENT_ID",
        "CASCADE_SUPPLEMENTAL_AGENT",
        "AGENT_AMBIENT_HARNESS",
        "BOB_AMBIENT_HARNESS",
        "AGENT_SESSION_ID",
        "GIT_COMMITTER_SESSION_ID",
        "BOB_SESSION_ID",
        "CC_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)

    # No env-provided id: synthesized from a session id, but the marker records
    # only env-provided ids so a dead holder can never look permanently alive.
    monkeypatch.setenv("GIT_COMMITTER_SESSION_ID", "sess-1")
    monkeypatch.setenv("AGENT_NAME", "Bob")
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path))  # no gptme.toml in it
    assert _get_agent_id() == "bob-autonomous-agent-sess-1"
    assert _get_marker_agent_id() == ""

    monkeypatch.setenv("BOB_AUTONOMOUS_AGENT_ID", "legacy-agent")
    assert _get_agent_id() == "legacy-agent"
    assert _get_marker_agent_id() == "legacy-agent"

    monkeypatch.setenv("AGENT_ID", "neutral-agent")
    assert _get_agent_id() == "neutral-agent"
    assert _get_marker_agent_id() == "neutral-agent"


def test_env_flag_accepts_agent_neutral_and_legacy_spellings(monkeypatch) -> None:
    """Both guard flags accept either env spelling."""
    from gptme_coordination.worktree_guard import (
        _GUARD_FORCE_ENV,
        _PUSH_GUARD_DENY_ENV,
        _env_flag,
    )

    for names in (_GUARD_FORCE_ENV, _PUSH_GUARD_DENY_ENV):
        for name in names:
            for other in names:
                monkeypatch.delenv(other, raising=False)
            monkeypatch.setenv(name, "1")
            assert _env_flag(*names) is True, (names, name)
            monkeypatch.setenv(name, "0")
            assert _env_flag(*names) is False, (names, name)


def test_env_flag_prefers_first_set_spelling(monkeypatch) -> None:
    """A recognized preferred value wins; anything else falls through.

    Pins the precedence model the module docstring claims: a recognized
    agent-neutral value is authoritative, so an explicit ``AGENT_...=0``
    disables the flag even when a stale ``BOB_...=1`` is still exported. Unset,
    empty, or unrecognized values are not a decision and fall through to the
    legacy alias.
    """
    from gptme_coordination.worktree_guard import (
        _GUARD_FORCE_ENV,
        _PUSH_GUARD_DENY_ENV,
        _env_flag,
    )

    for names in (_GUARD_FORCE_ENV, _PUSH_GUARD_DENY_ENV):
        neutral, legacy = names

        # Deliberate neutral disable beats a stale legacy enable.
        monkeypatch.setenv(neutral, "0")
        monkeypatch.setenv(legacy, "1")
        assert _env_flag(*names) is False, (names, "0/1")

        # Empty string is "unset": the legacy spelling still applies.
        monkeypatch.setenv(neutral, "")
        assert _env_flag(*names) is True, (names, "/1")

        # An unrecognized value is not a decision either: it must not mask a
        # valid legacy enable.
        monkeypatch.setenv(neutral, "definitely-not-a-flag")
        assert _env_flag(*names) is True, (names, "garbage/1")

        # Explicit neutral enable beats a legacy disable.
        monkeypatch.setenv(neutral, "yes")
        monkeypatch.setenv(legacy, "0")
        assert _env_flag(*names) is True, (names, "1/0")


def test_push_guard_deny_via_agent_neutral_flag(tmp_path: Path, monkeypatch) -> None:
    """AGENT_WORKTREE_PUSH_GUARD_DENY=1 drives the Phase-3 deny path.

    Fails on pre-fix code: the flag was read only from the BOB_* spelling, so
    the guard warned instead of denying.
    """
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim(
            "holder-agent", "pr-branch:org/repo#feat", ttl_minutes=60
        )

    monkeypatch.delenv("BOB_WORKTREE_PUSH_GUARD_DENY", raising=False)
    monkeypatch.delenv("AGENT_WORKTREE_PUSH_GUARD_DENY", raising=False)

    kwargs = {
        "worktree_root": tmp_path / "wt",
        "brain_root": tmp_path / "brain",
        "remote_url": "git@github.com:org/repo.git",
        "session_id": "sess-1",
        "agent_id": "agent-b",
        "db_path": db_path,
    }
    refspec = ["refs/heads/feat abc123 refs/heads/feat def456"]

    # Warn mode by default.
    assert run_push_guard(refspec, **kwargs) == 0

    # Neutral spelling is enough to block.
    monkeypatch.setenv("AGENT_WORKTREE_PUSH_GUARD_DENY", "1")
    assert run_push_guard(refspec, **kwargs) == 1

    # Legacy spelling still blocks too.
    monkeypatch.delenv("AGENT_WORKTREE_PUSH_GUARD_DENY", raising=False)
    monkeypatch.setenv("BOB_WORKTREE_PUSH_GUARD_DENY", "1")
    assert run_push_guard(refspec, **kwargs) == 1

    rows = [
        json.loads(line)
        for line in (tmp_path / "brain/state/coordination/worktree-guard.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [row["type"] for row in rows] == [
        "push_would_deny",
        "push_deny",
        "push_deny",
    ]


def test_guard_force_via_agent_neutral_flag(tmp_path: Path, monkeypatch) -> None:
    """AGENT_WORKTREE_GUARD_FORCE=1 takes over from a live holder.

    Fails on pre-fix code: the force flag was read only from BOB_*, so an
    otherwise-live holder produced ``would_deny`` instead of ``force``.
    """
    from gptme_coordination.worktree_guard import run_guard

    worktree = tmp_path / "worktrees" / "pr"
    git_dir = worktree / "git"
    git_dir.mkdir(parents=True)
    monkeypatch.setattr(
        "gptme_coordination.worktree_guard._WORKTREE_PREFIX",
        f"{tmp_path}/worktrees/",
    )
    monkeypatch.delenv("BOB_WORKTREE_GUARD_FORCE", raising=False)
    monkeypatch.delenv("AGENT_WORKTREE_GUARD_FORCE", raising=False)

    common = {
        "worktree_root": worktree,
        "git_dir": git_dir,
        "brain_root": tmp_path,
        # A live PID: the holder cannot be reaped, so only force can take over.
        "pid": os.getpid(),
    }
    assert (
        run_guard(session_id="holder-session", agent_id="holder-agent", **common) == 0
    )
    assert run_guard(session_id="my-session", agent_id="my-agent", **common) == 0

    monkeypatch.setenv("AGENT_WORKTREE_GUARD_FORCE", "1")
    assert run_guard(session_id="my-session", agent_id="my-agent", **common) == 0

    rows = [
        json.loads(line)
        for line in (tmp_path / "state/coordination/worktree-guard.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [row["type"] for row in rows] == ["adopt", "would_deny", "force"]


@pytest.mark.parametrize("via_fork_remote", [False, True])
def test_push_guard_does_not_alias_unrelated_upstream(
    tmp_path: Path, via_fork_remote: bool
) -> None:
    """An upstream convenience remote is not necessarily a fork parent."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if via_fork_remote:
        subprocess.run(
            ["git", "remote", "add", "fork", "git@github.com:agent/workspace.git"],
            check=True,
        )
    db_path = tmp_path / "coord.db"
    unrelated_key = "pr-branch:library/tools#feat"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim("other-agent", unrelated_key)

    assert (
        run_push_guard(
            ["refs/heads/feat abc123 refs/heads/feat def456"],
            worktree_root=tmp_path / "wt",
            brain_root=tmp_path / "brain",
            remote_url="git@github.com:agent/workspace.git",
            origin_url="git@github.com:agent/workspace.git"
            if not via_fork_remote
            else "git@github.com:library/tools.git",
            upstream_url="git@github.com:library/tools.git"
            if not via_fork_remote
            else "",
            session_id="sess-1",
            agent_id="agent-b",
            deny=True,
            db_path=db_path,
        )
        == 0
    )
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.get(unrelated_key).claimer == "other-agent"
        assert work.get("pr-branch:agent/workspace#feat").claimer == "agent-b"


def test_push_guard_aliases_fork_destination_to_upstream_slug(tmp_path: Path) -> None:
    """A fork push collides with a claim held under the upstream repo slug.

    ``worktree-create`` claims ``pr-branch:<upstream>#branch`` while the pre-push
    hook keys on the push destination (the fork). Fails on pre-alias code: the
    two keys never met, so the guard saw no holder.
    """
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim(
            "holder-agent", "pr-branch:upstream-org/repo#feat", ttl_minutes=60
        )

    kwargs = {
        "worktree_root": tmp_path / "wt",
        "brain_root": tmp_path / "brain",
        "remote_url": "git@github.com:fork-user/repo.git",
        "upstream_url": "git@github.com:upstream-org/repo.git",
        "session_id": "sess-1",
        "agent_id": "agent-b",
        "db_path": db_path,
    }
    refspec = ["refs/heads/feat abc123 refs/heads/feat def456"]

    assert run_push_guard(refspec, deny=False, **kwargs) == 0
    assert run_push_guard(refspec, deny=True, **kwargs) == 1

    ledger = tmp_path / "brain" / "state" / "coordination" / "worktree-guard.jsonl"
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    denied = [r for r in rows if r["type"] in {"push_would_deny", "push_deny"}]
    assert {r["key"] for r in denied} == {"pr-branch:upstream-org/repo#feat"}
    assert {r["holder"] for r in denied} == {"holder-agent"}


def test_push_guard_deny_releases_fork_claim_taken_before_alias_denial(
    tmp_path: Path,
) -> None:
    """A denied fork push must not leave a fresh claim on the free fork key."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim(
            "holder-agent", "pr-branch:upstream-org/repo#feat", ttl_minutes=60
        )

    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        deny=True,
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:fork-user/repo.git",
        upstream_url="git@github.com:upstream-org/repo.git",
        session_id="sess-1",
        agent_id="agent-b",
        db_path=db_path,
    )
    assert rc == 1

    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        fork = work.get("pr-branch:fork-user/repo#feat")
        assert fork is None or fork.status != "claimed"
        upstream = work.get("pr-branch:upstream-org/repo#feat")
        assert upstream and upstream.claimer == "holder-agent"


def test_push_guard_claims_both_keys_for_fork_push(tmp_path: Path) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:fork-user/repo.git",
        upstream_url="git@github.com:upstream-org/repo.git",
        session_id="sess-1",
        agent_id="agent-b",
        deny=True,
        db_path=db_path,
    )
    assert rc == 0
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        for key in (
            "pr-branch:fork-user/repo#feat",
            "pr-branch:upstream-org/repo#feat",
        ):
            claim = work.get(key)
            assert claim is not None and claim.claimer == "agent-b"


@pytest.mark.parametrize("origin_claimed", [False, True])
@pytest.mark.parametrize(
    "upstream_url,fork_url",
    [
        ("", ""),
        ("", "git@github.com:fork-user/frontend.git"),
        ("git@github.com:base/backend.git", "git@github.com:org/backend.git"),
    ],
)
def test_push_guard_does_not_alias_unrelated_origin(
    tmp_path: Path, origin_claimed: bool, upstream_url: str, fork_url: str
) -> None:
    """An arbitrary destination must neither claim nor collide with origin."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if fork_url:
        subprocess.run(["git", "remote", "add", "fork", fork_url], check=True)
    db_path = tmp_path / "coord.db"
    origin_key = "pr-branch:org/frontend#feat"
    with CoordinationDB(db_path) as db:
        if origin_claimed:
            assert WorkClaimManager(db).claim("holder-agent", origin_key)

    assert (
        run_push_guard(
            ["refs/heads/feat abc123 refs/heads/feat def456"],
            worktree_root=tmp_path / "wt",
            brain_root=tmp_path / "brain",
            remote_url="git@github.com:org/backend.git",
            origin_url="git@github.com:org/frontend.git",
            upstream_url=upstream_url,
            session_id="sess-1",
            agent_id="agent-b",
            deny=True,
            db_path=db_path,
        )
        == 0
    )
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        destination = work.get("pr-branch:org/backend#feat")
        assert destination and destination.claimer == "agent-b"
        origin = work.get(origin_key)
        if origin_claimed:
            assert origin and origin.claimer == "holder-agent"
        else:
            assert origin is None
        if upstream_url:
            upstream = work.get("pr-branch:base/backend#feat")
            assert upstream and upstream.claimer == "agent-b"


@pytest.mark.parametrize("origin_claimed", [False, True])
def test_push_guard_unrelated_upstream_preserves_fork_origin_alias(
    tmp_path: Path, origin_claimed: bool
) -> None:
    """An unrelated upstream must not suppress the genuine fork/origin alias."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for remote, slug in (
        ("origin", "ActivityWatch/aw-server"),
        ("fork", "TimeToBuildBob/aw-server"),
        ("upstream", "library/tools"),
    ):
        subprocess.run(
            ["git", "remote", "add", remote, f"git@github.com:{slug}.git"],
            check=True,
        )
    db_path = tmp_path / "coord.db"
    origin_key = "pr-branch:activitywatch/aw-server#feat"
    fork_key = "pr-branch:timetobuildbob/aw-server#feat"
    unrelated_key = "pr-branch:library/tools#feat"
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.claim("other-agent", unrelated_key)
        if origin_claimed:
            assert work.claim("holder-agent", origin_key)

    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:TimeToBuildBob/aw-server.git",
        session_id="sess-1",
        agent_id="agent-b",
        deny=True,
        db_path=db_path,
    )
    assert rc == (1 if origin_claimed else 0)
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.get(unrelated_key).claimer == "other-agent"
        assert work.get(origin_key).claimer == (
            "holder-agent" if origin_claimed else "agent-b"
        )
        if origin_claimed:
            assert work.get(fork_key) is None  # denial rolls back the fork claim
        else:
            assert work.get(fork_key).claimer == "agent-b"


def test_push_guard_aliases_origin_when_no_upstream_remote(tmp_path: Path) -> None:
    """A ``worktree-create`` layout has ``origin`` = base, ``fork`` = fork.

    There is no ``upstream`` remote, so pre-fix the fork push claimed only the
    fork slug and never met the base-repo claim held by the worktree creator.
    """
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "remote", "add", "fork", "https://github.com/TimeToBuildBob/aw-server"],
        check=True,
    )
    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim(
            "holder-agent", "pr-branch:activitywatch/aw-server#feat", ttl_minutes=60
        )

    kwargs = {
        "worktree_root": tmp_path / "wt",
        "brain_root": tmp_path / "brain",
        "remote_url": "git@github.com:TimeToBuildBob/aw-server.git",
        "origin_url": "git@github.com:ActivityWatch/aw-server.git",
        "session_id": "sess-1",
        "agent_id": "agent-b",
        "db_path": db_path,
    }
    refspec = ["refs/heads/feat abc123 refs/heads/feat def456"]

    assert run_push_guard(refspec, deny=False, **kwargs) == 0
    assert run_push_guard(refspec, deny=True, **kwargs) == 1

    ledger = tmp_path / "brain" / "state" / "coordination" / "worktree-guard.jsonl"
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    denied = [r for r in rows if r["type"] in {"push_would_deny", "push_deny"}]
    assert {r["key"] for r in denied} == {"pr-branch:activitywatch/aw-server#feat"}
    assert {r["holder"] for r in denied} == {"holder-agent"}


@pytest.mark.parametrize("separate_push_url", [False, True])
@pytest.mark.parametrize("additional_push_url", [False, True])
def test_push_guard_reads_base_slug_from_origin_remote(
    tmp_path: Path, separate_push_url: bool, additional_push_url: bool
) -> None:
    """With no explicit ``origin_url``, the guard reads the ``origin`` remote."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "remote",
            "add",
            "origin",
            "git@github.com:ActivityWatch/aw-server.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "remote",
            "add",
            "fork",
            "git@github.com:TimeToBuildBob/aw-server.git",
        ],
        check=True,
    )

    if separate_push_url:
        subprocess.run(
            ["git", "remote", "set-url", "fork", "git@github.com:mirror/aw-server.git"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "remote",
                "set-url",
                "--push",
                "fork",
                "git@github.com:TimeToBuildBob/aw-server.git",
            ],
            check=True,
        )

    destination = "git@github.com:TimeToBuildBob/aw-server.git"
    if additional_push_url:
        # Without --all Git returns only the first URL. Git nevertheless calls
        # pre-push for every destination, so a later push URL must also alias.
        subprocess.run(
            ["git", "remote", "set-url", "--push", "fork", destination], check=True
        )
        destination = "git@github.com:backup/aw-server.git"
        subprocess.run(
            ["git", "remote", "set-url", "--add", "--push", "fork", destination],
            check=True,
        )

    db_path = tmp_path / "coord.db"
    rc = run_push_guard(
        ["refs/heads/feat abc123 refs/heads/feat def456"],
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url=destination,
        session_id="sess-1",
        agent_id="agent-b",
        deny=True,
        db_path=db_path,
    )
    assert rc == 0
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        destination_slug = "backup" if additional_push_url else "timetobuildbob"
        for key in (
            f"pr-branch:{destination_slug}/aw-server#feat",
            "pr-branch:activitywatch/aw-server#feat",
        ):
            claim = work.get(key)
            assert claim is not None and claim.claimer == "agent-b"


def test_push_guard_same_upstream_and_destination_is_unchanged(tmp_path: Path) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    assert (
        run_push_guard(
            ["refs/heads/feat abc123 refs/heads/feat def456"],
            worktree_root=tmp_path / "wt",
            brain_root=tmp_path / "brain",
            remote_url="git@github.com:org/repo.git",
            upstream_url="https://github.com/Org/repo",
            session_id="sess-1",
            agent_id="agent-b",
            deny=True,
            db_path=db_path,
        )
        == 0
    )
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).get("pr-branch:org/repo#feat") is not None


def test_denied_multi_branch_push_releases_earlier_branch_claims(
    tmp_path: Path,
) -> None:
    """A denied push (exit 1 aborts the whole git push) must not keep claims
    it took on *other* branches of the same push."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        assert WorkClaimManager(db).claim(
            "holder-agent", "pr-branch:org/repo#b", ttl_minutes=60
        )

    rc = run_push_guard(
        [
            "refs/heads/a 1111111 refs/heads/a 2222222",
            "refs/heads/b 3333333 refs/heads/b 4444444",
        ],
        deny=True,
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:org/repo.git",
        upstream_url="",
        session_id="sess-1",
        agent_id="agent-b",
        db_path=db_path,
    )
    assert rc == 1  # push refused -> branch a was never pushed

    with CoordinationDB(db_path) as db:
        a = WorkClaimManager(db).get("pr-branch:org/repo#a")
    assert (
        a is None or a.status != "claimed"
    ), f"refused push left claim on branch a held by {a.claimer}"


def _push_a_then_denied_b(tmp_path: Path, db_path: Path) -> int:
    from gptme_coordination.worktree_guard import run_push_guard

    return run_push_guard(
        [
            "refs/heads/a 1111111 refs/heads/a 2222222",
            "refs/heads/b 3333333 refs/heads/b 4444444",
        ],
        deny=True,
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:org/repo.git",
        upstream_url="",
        session_id="sess-1",
        agent_id="agent-b",
        db_path=db_path,
    )


@pytest.mark.parametrize("prior", ["expired", "completed"])
def test_denied_push_releases_lapsed_own_claim_reacquired(
    tmp_path: Path, prior: str
) -> None:
    """gptme/gptme-contrib#2871: re-taking this agent's own *lapsed* grant is a
    fresh claim (new epoch), not a renew — a refused push must release it."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        w = WorkClaimManager(db)
        assert w.claim("agent-b", "pr-branch:org/repo#a", ttl_minutes=60)
        if prior == "expired":
            db.conn.execute(
                "UPDATE work SET expires_at = datetime('now', '-5 minutes') "
                "WHERE task_id = 'pr-branch:org/repo#a'"
            )
        else:
            assert w.complete("agent-b", "pr-branch:org/repo#a", result="merged")
        before = w.get("pr-branch:org/repo#a")
        assert before is not None
        assert w.claim("holder-agent", "pr-branch:org/repo#b", ttl_minutes=60)

    assert _push_a_then_denied_b(tmp_path, db_path) == 1

    with CoordinationDB(db_path) as db:
        a = WorkClaimManager(db).get("pr-branch:org/repo#a")
    assert a is not None
    assert not (a.status == "claimed" and a.epoch > before.epoch), (
        f"refused push left a new grant on branch a: status={a.status} "
        f"claimer={a.claimer} epoch {before.epoch}->{a.epoch}"
    )


def test_denied_push_keeps_live_own_claim_it_renewed(tmp_path: Path) -> None:
    """A live own grant that the push only renewed predates the push and must
    survive the deny (only grants taken by this push are released)."""
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        w = WorkClaimManager(db)
        assert w.claim("agent-b", "pr-branch:org/repo#a", ttl_minutes=60)
        before = w.get("pr-branch:org/repo#a")
        assert before is not None
        assert w.claim("holder-agent", "pr-branch:org/repo#b", ttl_minutes=60)

    assert _push_a_then_denied_b(tmp_path, db_path) == 1

    with CoordinationDB(db_path) as db:
        a = WorkClaimManager(db).get("pr-branch:org/repo#a")
    assert a is not None
    assert a.status == "claimed"
    assert a.claimer == "agent-b"
    assert a.epoch == before.epoch


@pytest.mark.parametrize("previous_owner", ["agent-b", "previous-agent"])
def test_denied_push_restores_completed_record(
    tmp_path: Path, previous_owner: str
) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager

    db_path = tmp_path / "coord.db"
    key = "pr-branch:org/repo#a"
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.claim(previous_owner, key, metadata="history", secret=b"test")
        assert work.complete(previous_owner, key, result="merged at abc123")
        before = dict(
            db.conn.execute("SELECT * FROM work WHERE task_id=?", (key,)).fetchone()
        )
        assert work.claim("holder-agent", "pr-branch:org/repo#b")

    assert _push_a_then_denied_b(tmp_path, db_path) == 1

    with CoordinationDB(db_path) as db:
        after = dict(
            db.conn.execute("SELECT * FROM work WHERE task_id=?", (key,)).fetchone()
        )
    assert after == before


def test_denied_push_preserves_renewal_crossing_clock_boundary(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from gptme_coordination import worktree_guard
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager

    db_path = tmp_path / "coord.db"
    key = "pr-branch:org/repo#a"
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.claim("agent-b", key)
        before = work.get(key)
        assert work.claim("holder-agent", "pr-branch:org/repo#b")

    class LaterClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(timezone.utc) + timedelta(hours=2)

    # The DB renews under its real clock; the guard observes a later instant.
    # A same-epoch renewal must never turn into a newly acquired grant.
    monkeypatch.setattr(worktree_guard, "datetime", LaterClock)
    assert _push_a_then_denied_b(tmp_path, db_path) == 1

    with CoordinationDB(db_path) as db:
        after = WorkClaimManager(db).get(key)
    assert after == before


def test_allowed_push_classifies_renewal_crossing_clock_boundary_as_renew(
    tmp_path: Path, monkeypatch
) -> None:
    """The denied variant above cannot see the classification: a denied push
    rolls back and never writes its claim events. Allow the push and assert the
    same-epoch renewal is ledgered as ``push_renew`` even when the guard's clock
    already sees the prior grant as expired (gptme/gptme-contrib#2898)."""
    from datetime import datetime, timedelta, timezone

    from gptme_coordination import worktree_guard
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager
    from gptme_coordination.worktree_guard import run_push_guard

    db_path = tmp_path / "coord.db"
    key = "pr-branch:org/repo#a"
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.claim("agent-b", key, ttl_minutes=60)
        before = work.get(key)
        assert before is not None

    class LaterClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(timezone.utc) + timedelta(hours=2)

    monkeypatch.setattr(worktree_guard, "datetime", LaterClock)
    rc = run_push_guard(
        ["refs/heads/a 1111111 refs/heads/a 2222222"],
        deny=False,
        worktree_root=tmp_path / "wt",
        brain_root=tmp_path / "brain",
        remote_url="git@github.com:org/repo.git",
        upstream_url="",
        session_id="sess-1",
        agent_id="agent-b",
        db_path=db_path,
    )
    assert rc == 0

    with CoordinationDB(db_path) as db:
        after = WorkClaimManager(db).get(key)
    assert after is not None
    assert after.claimer == "agent-b"
    assert after.epoch == before.epoch
    rows = [
        json.loads(line)
        for line in (tmp_path / "brain/state/coordination/worktree-guard.jsonl")
        .read_text()
        .splitlines()
    ]
    claim_rows = [r for r in rows if r.get("key") == key]
    assert [r["type"] for r in claim_rows] == ["push_renew"]


def test_push_claim_error_rolls_back_whole_batch(tmp_path: Path, monkeypatch) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager

    db_path = tmp_path / "coord.db"
    with CoordinationDB(db_path) as db:
        work = WorkClaimManager(db)
        assert work.claim("agent-b", "pr-branch:org/repo#a")
        assert work.complete("agent-b", "pr-branch:org/repo#a", result="retain me")
        before = work.get("pr-branch:org/repo#a")

    def broken_admission(self, agent_id, task_id):
        if task_id.endswith("#b"):
            raise RuntimeError("admission unavailable")
        return None

    monkeypatch.setattr(WorkClaimManager, "_claim_admission", broken_admission)
    assert _push_a_then_denied_b(tmp_path, db_path) == 0  # existing fail-open policy
    with CoordinationDB(db_path) as db:
        after = WorkClaimManager(db).get("pr-branch:org/repo#a")
    assert after == before
    events = [
        json.loads(line)
        for line in (tmp_path / "brain/state/coordination/worktree-guard.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [event["type"] for event in events] == ["push_warning"]
