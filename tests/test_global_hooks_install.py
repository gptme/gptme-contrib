"""install-global-hooks.sh and its drift check: ref-sourced installs and immutable workspace overlays."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts/git/install-global-hooks.sh"
HOOK = "dotfiles/.config/git/hooks/prepare-commit-msg"
PRE_COMMIT_TEXT = (
    "#!/bin/sh\nIDENTITY_ALLOWLIST=(\n"
    '    "bob@superuserlabs.org"\n    "timetobuildbob@gmail.com"\n)\n'
)
HOOKS = "dotfiles/.config/git/hooks"
SOURCE = "scripts/git/prepare-commit-msg-session-trailer"
RETENTION_REF = "refs/agent-hooks/session-trailer"
POLICY = "config/git/direct-publish.json"
POLICY_DEST = "dotfiles/.config/git/direct-publish.json"
POLICY_REF = "refs/agent-hooks/direct-publish"
POLICY_TEXT = '{"repositories": []}\n'


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        text=True,
    ).strip()


def write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    target.chmod(0o755)


def commit(repo: Path) -> str:
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def installation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    subprocess.run(
        ["git", "config", "--global", "user.email", "bob@superuserlabs.org"],
        check=True,
    )
    # Agent environments export it; tests that omit --workspace must not see it.
    monkeypatch.delenv("WORKSPACE_DIR", raising=False)
    bob = tmp_path / "bob"
    contrib = tmp_path / "contrib"
    for repo in (bob, contrib):
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Fixture")
        git(repo, "config", "user.email", "fixture@example.com")
    write(bob, SOURCE, "#!/bin/sh\necho committed-session\n")
    write(bob, POLICY, POLICY_TEXT)
    (bob / POLICY).chmod(0o644)
    bob_sha = commit(bob)
    for path in (
        HOOK,
        "dotfiles/.config/git/hooks/pre-push",
        "dotfiles/.config/git/allowed-repos.conf",
        "scripts/git/guard-mass-delete.sh",
        "scripts/git/direct-publish-policy.py",
        "scripts/hooks/worktree-push-guard",
        "scripts/hooks/disarm_auto_merge.py",
    ):
        write(contrib, path, "#!/bin/sh\necho contrib\n")
    # The installer reads the built-in identity default from this block, in the
    # layout of the real hook, instead of hard-coding any agent's address.
    write(contrib, f"{HOOKS}/pre-commit", PRE_COMMIT_TEXT)
    package = "packages/gptme-coordination/src/gptme_coordination"
    write(contrib, f"{package}/__init__.py", "")
    write(contrib, f"{package}/worktree_guard.py", "")
    contrib_sha = commit(contrib)
    git(contrib, "update-ref", "refs/remotes/origin/master", contrib_sha)
    installed = tmp_path / "installed"
    monkeypatch.setenv("CONTRIB_DIR", str(contrib))

    def install(*args: str, workspace: Path | None = bob):
        ws = ["--workspace", str(workspace)] if workspace else []
        return subprocess.run(
            ["bash", str(INSTALLER), "--install-root", str(installed), *ws, *args],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            cwd=tmp_path,
        )

    spec = importlib.util.spec_from_file_location(
        "check_hooks_overlay", ROOT / "scripts/git/check-global-hooks-drift.py"
    )
    assert spec and spec.loader
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    monkeypatch.setattr(checker, "WORKSPACE_DIR", bob)
    monkeypatch.setattr(checker, "CONTRIB_DIR", contrib)
    return bob, contrib, bob_sha, installed, install, checker


def test_overlay_uses_committed_blob_and_reports_provenance(installation):
    bob, _, sha, installed, install, checker = installation
    write(bob, SOURCE, "#!/bin/sh\necho uncommitted\n")
    result = install("--session-hook-ref", "HEAD", "--activate")
    assert result.returncode == 0, result.stderr
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho committed-session\n"
    assert os.access(installed / HOOK, os.X_OK)
    assert git(bob, "rev-parse", RETENTION_REF) == sha
    findings, info = checker.check(installed)
    assert findings == []
    overlay = info["manifest"]["session_hook"]
    assert overlay == {
        "source_repo": str(bob),
        "source_path": SOURCE,
        "source_ref": "HEAD",
        "source_sha": sha,
        "ref_namespace": "refs/agent-hooks",
    }


def test_drop_session_hook_replaces_overlay_with_contrib(installation):
    bob, _, _, installed, install, checker = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho committed-session\n"
    result = install("--drop-session-hook")
    assert result.returncode == 0, result.stderr
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho contrib\n"
    findings, info = checker.check(installed)
    assert findings == []
    assert info["manifest"].get("session_hook") is None
    assert git(bob, "for-each-ref", "--format=%(refname)", RETENTION_REF) == ""
    # A later upgrade must not resurrect the dropped overlay.
    result = install()
    assert result.returncode == 0, result.stderr
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho contrib\n"
    assert checker.check(installed)[1]["manifest"].get("session_hook") is None


def test_drop_session_hook_rejects_session_hook_ref(installation):
    _, _, _, installed, install, _ = installation
    result = install("--drop-session-hook", "--session-hook-ref", "HEAD")
    assert result.returncode != 0
    assert "cannot combine" in result.stderr
    assert not installed.exists()


def test_reinstall_preserves_sha_while_upgrading_contrib(installation):
    bob, contrib, sha, installed, install, checker = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    write(bob, SOURCE, "#!/bin/sh\necho newer-session\n")
    commit(bob)
    write(contrib, HOOK, "#!/bin/sh\necho newer-contrib\n")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    result = install()
    assert result.returncode == 0, result.stderr
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho committed-session\n"
    assert checker.check(installed)[1]["manifest"]["session_hook"]["source_sha"] == sha
    assert git(bob, "rev-parse", RETENTION_REF) == sha
    assert checker.check(installed)[0] == []
    assert install("--session-hook-ref", "HEAD").returncode == 0
    assert git(bob, "rev-parse", RETENTION_REF) == git(bob, "rev-parse", "HEAD")
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho newer-session\n"


@pytest.mark.parametrize("ref", ["missing-ref", "--help"])
def test_bad_ref_does_not_create_install(installation, ref):
    _, _, _, installed, install, _ = installation
    result = install("--session-hook-ref", ref)
    assert result.returncode != 0
    assert not installed.exists()


def test_nonexecutable_source_and_conflicting_pin_rejected(installation):
    bob, _, _, installed, install, _ = installation
    result = install("--session-hook-ref", "HEAD", "--pin", f"{HOOK}=HEAD")
    assert result.returncode != 0
    assert not installed.exists()
    (bob / SOURCE).chmod(0o644)
    sha = commit(bob)
    result = install("--session-hook-ref", sha)
    assert result.returncode != 0
    assert "committed executable" in result.stderr
    assert not installed.exists()


def test_drop_pins_removes_a_pinned_file_that_master_lacks(installation):
    """After --activate the live dir is the previous install: its pinned-only
    file must not be carried over as an unversioned hook (review finding)."""
    _, contrib, _, installed, install, _ = installation
    hook = f"{HOOKS}/post-checkout"
    base = git(contrib, "rev-parse", "HEAD")
    write(contrib, hook, "#!/bin/sh\necho pinned-only\n")
    pinned = commit(contrib)
    git(contrib, "update-ref", "refs/remotes/origin/master", base)

    first = install("--pin", f"{hook}={pinned}", "--activate")
    assert first.returncode == 0, first.stderr
    assert (installed / hook).is_file()

    dropped = install("--drop-pins", "--activate")
    assert dropped.returncode == 0, dropped.stderr
    assert not (installed / hook).exists()
    assert json.loads((installed / "manifest.json").read_text())["unversioned"] == []


def test_hook_deleted_on_master_is_removed_on_reinstall(installation):
    _, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    assert (installed / HOOKS / "pre-push").is_file()

    git(contrib, "rm", "-q", f"{HOOKS}/pre-push")
    new_master = commit(contrib)
    git(contrib, "update-ref", "refs/remotes/origin/master", new_master)

    again = install("--activate")
    assert again.returncode == 0, again.stderr
    assert not (installed / HOOKS / "pre-push").exists()
    assert json.loads((installed / "manifest.json").read_text())["unversioned"] == []


def test_hook_added_by_hand_after_install_is_still_carried_over(installation):
    _, _, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    write(installed, f"{HOOKS}/post-merge", "#!/bin/sh\necho local\n")

    again = install("--activate")
    assert again.returncode == 0, again.stderr
    assert (installed / HOOKS / "post-merge").read_text() == "#!/bin/sh\necho local\n"
    assert json.loads((installed / "manifest.json").read_text())["unversioned"] == [
        "post-merge"
    ]

    third = install("--activate")
    assert third.returncode == 0, third.stderr
    assert (installed / HOOKS / "post-merge").is_file()


def test_reinstall_refuses_to_silently_drop_a_recorded_pin(installation):
    _, contrib, _, installed, install, _ = installation
    hook = "dotfiles/.config/git/hooks/pre-push"
    base = git(contrib, "rev-parse", "HEAD")
    write(contrib, hook, "#!/bin/sh\necho guarded\n")
    pinned = commit(contrib)
    git(contrib, "update-ref", "refs/remotes/origin/master", base)
    assert install("--pin", f"{hook}={pinned}").returncode == 0

    for extra in ((), ("--dry-run",)):
        refused = install(*extra)
        assert refused.returncode != 0
        assert "would drop recorded pin" in refused.stderr
        assert (installed / hook).read_text() == "#!/bin/sh\necho guarded\n"

    kept = install("--pin", f"{hook}={pinned}")
    assert kept.returncode == 0, kept.stderr
    assert (installed / hook).read_text() == "#!/bin/sh\necho guarded\n"

    dropped = install("--drop-pins")
    assert dropped.returncode == 0, dropped.stderr
    assert (installed / hook).read_text() == "#!/bin/sh\necho contrib\n"
    assert json.loads((installed / "manifest.json").read_text())["pins"] == []


def test_dry_run_and_default_install(installation):
    bob, _, _, installed, install, checker = installation
    result = install("--session-hook-ref", "HEAD", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["session_hook"]
    assert not installed.exists()
    assert git(bob, "for-each-ref", "--format=%(refname)", RETENTION_REF) == ""
    assert install("--activate").returncode == 0
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho contrib\n"
    assert checker.check(installed)[0] == []


def test_overlay_tampering_and_source_mismatch_remain_visible(installation):
    _, _, _, installed, install, checker = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    (installed / HOOK).write_text("modified")
    findings, _ = checker.check(installed)
    assert ("CRITICAL", f"installed file modified since install: {HOOK}") in findings
    manifest_path = installed / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][HOOK] = hashlib.sha256(b"modified").hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    findings, _ = checker.check(installed)
    assert any(
        "differs from the recorded immutable source" in msg for _, msg in findings
    )


def test_missing_recorded_source_fails_reinstall_before_mutation(installation):
    _, _, _, installed, install, checker = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    manifest_path = installed / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["session_hook"]["source_sha"] = "a" * 40
    manifest_path.write_text(json.dumps(manifest))
    before = (installed / HOOK).read_bytes()
    result = install()
    assert result.returncode != 0
    assert (installed / HOOK).read_bytes() == before
    findings, _ = checker.check(installed)
    assert any("source commit is unavailable" in msg for _, msg in findings)


def test_install_ships_importable_push_guard_and_drift_flags_its_absence(
    installation,
):
    _, _, _, installed, install, checker = installation
    assert install("--activate").returncode == 0
    assert checker.check(installed)[0] == []
    guard = installed / "scripts/hooks/worktree-push-guard"
    assert os.access(guard, os.X_OK)
    package = installed / "packages/gptme-coordination/src/gptme_coordination"
    assert (package / "worktree_guard.py").is_file()
    for broken in (lambda: guard.chmod(0o644), guard.unlink):
        broken()
        findings = checker.check(installed)[0]
        assert any(
            level == "WARN" and "worktree push guard unreachable" in msg
            for level, msg in findings
        ), findings


def test_publish_policy_overlay_installs_committed_blob_and_survives_reinstall(
    installation,
):
    bob, _, sha, installed, install, checker = installation
    result = install("--publish-policy-ref", "HEAD", "--activate")
    assert result.returncode == 0, result.stderr
    assert (installed / POLICY_DEST).read_text() == POLICY_TEXT
    assert not os.access(installed / POLICY_DEST, os.X_OK)
    assert git(bob, "rev-parse", POLICY_REF) == sha
    findings, info = checker.check(installed)
    assert findings == []
    assert info["manifest"]["publish_policy"]["source_sha"] == sha
    # A newer committed policy is not picked up without an explicit ref.
    (bob / POLICY).write_text('{"repositories": [{"x": 1}]}\n')
    commit(bob)
    assert install().returncode == 0
    assert (installed / POLICY_DEST).read_text() == POLICY_TEXT
    assert checker.check(installed)[0] == []
    (installed / POLICY_DEST).write_text('{"repositories": [{"repo": "evil"}]}')
    findings, _ = checker.check(installed)
    assert (
        "CRITICAL",
        f"installed file modified since install: {POLICY_DEST}",
    ) in findings


@pytest.mark.parametrize(
    "text, mode, message",
    [
        ("not json", 0o644, "repositories list"),
        ('{"repos": []}', 0o644, "repositories list"),
        (POLICY_TEXT, 0o755, "committed regular file"),
    ],
)
def test_publish_policy_rejects_invalid_source(installation, text, mode, message):
    bob, _, _, installed, install, _ = installation
    (bob / POLICY).write_text(text)
    (bob / POLICY).chmod(mode)
    sha = commit(bob)
    result = install("--publish-policy-ref", sha)
    assert result.returncode != 0
    assert message in result.stderr
    assert not installed.exists()


ALLOWED = "dotfiles/.config/git/allowed-repos.conf"
ALLOWED_TEXT = 'ALLOWED_PATTERNS=(\n    "gptme/gptme-superuser"\n    "ActivityWatch/activitywatch-slop"\n)\n'
ALLOWED_DRIFT = (
    "installed allowed-repos.conf differs from the workspace's committed list"
)


def _commit_allowlist(bob: Path, text: str) -> str:
    (bob / ALLOWED).parent.mkdir(parents=True, exist_ok=True)
    (bob / ALLOWED).write_text(text)
    (bob / ALLOWED).chmod(0o644)
    return commit(bob)


def test_allowed_repos_overlay_replaces_contrib_template_and_survives_reinstall(
    installation,
):
    bob, _, _, installed, install, checker = installation
    sha = _commit_allowlist(bob, ALLOWED_TEXT)
    # Without the overlay, Bob's committed list is not in effect: say so.
    assert install("--activate").returncode == 0
    assert (
        "WARN",
        ALLOWED_DRIFT + " — reinstall with install-global-hooks.sh "
        "--allowed-repos-ref HEAD",
    ) in checker.check(installed)[0]

    result = install("--allowed-repos-ref", "HEAD", "--activate")
    assert result.returncode == 0, result.stderr
    assert (installed / ALLOWED).read_text() == ALLOWED_TEXT
    assert git(bob, "rev-parse", "refs/agent-hooks/allowed-repos") == sha
    findings, info = checker.check(installed)
    assert findings == []
    assert info["manifest"]["allowed_repos"]["source_sha"] == sha
    # The hooks source it as a real conf and see Bob's patterns.
    patterns = subprocess.check_output(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s\\n" "${ALLOWED_PATTERNS[@]}"',
            "_",
            str(installed / ALLOWED),
        ],
        text=True,
    ).split()
    assert "ActivityWatch/activitywatch-slop" in patterns

    # Reinstall keeps the recorded SHA; a newer committed list is flagged.
    _commit_allowlist(bob, 'ALLOWED_PATTERNS=("gptme/gptme-superuser")\n')
    assert install().returncode == 0
    assert (installed / ALLOWED).read_text() == ALLOWED_TEXT
    assert any(ALLOWED_DRIFT in msg for _, msg in checker.check(installed)[0])


@pytest.mark.parametrize(
    "text, mode, message",
    [
        ("ALLOWED_PATTERNS=()\n", 0o644, "non-empty ALLOWED_PATTERNS"),
        ('exit 0\nALLOWED_PATTERNS=("x")\n', 0o644, "non-empty ALLOWED_PATTERNS"),
        ("# no array\n", 0o644, "non-empty ALLOWED_PATTERNS"),
    ],
)
def test_allowed_repos_rejects_invalid_source(installation, text, mode, message):
    bob, _, _, installed, install, _ = installation
    sha = _commit_allowlist(bob, text)
    (bob / ALLOWED).chmod(mode)
    result = install("--allowed-repos-ref", sha)
    assert result.returncode != 0
    assert message in result.stderr
    assert not installed.exists()


def _write_config(bob: Path, config: dict) -> None:
    path = bob / "config/git/global-hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config))


def test_config_chooses_overlay_source_and_ref_namespace(installation):
    bob, _, _, installed, install, checker = installation
    custom = "hooks/session-trailer"
    write(bob, custom, "#!/bin/sh\necho configured-session\n")
    _write_config(
        bob,
        {
            "ref_namespace": "refs/my-hooks",
            "overlays": {"session_hook": {"source": custom}},
        },
    )
    sha = commit(bob)
    result = install("--session-hook-ref", "HEAD", "--activate")
    assert result.returncode == 0, result.stderr
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho configured-session\n"
    assert git(bob, "rev-parse", "refs/my-hooks/session-trailer") == sha
    assert git(bob, "for-each-ref", "--format=%(refname)", RETENTION_REF) == ""
    findings, info = checker.check(installed)
    assert findings == []
    assert info["manifest"]["session_hook"]["source_path"] == custom
    # --ref-namespace overrides the config.
    result = install("--session-hook-ref", "HEAD", "--ref-namespace", "refs/cli-hooks")
    assert result.returncode == 0, result.stderr
    assert git(bob, "rev-parse", "refs/cli-hooks/session-trailer") == sha


@pytest.mark.parametrize(
    "config, message",
    [
        ({"overlays": {"other": {"source": "x"}}}, "unknown overlay kind"),
        (
            {"overlays": {"session_hook": {"source": "../escape"}}},
            "invalid config value",
        ),
        ({"overlays": {"session_hook": {"source": "/abs"}}}, "invalid config value"),
        ({"ref_namespace": "not-a-ref"}, "must start with refs/"),
    ],
)
def test_invalid_config_is_refused_before_install(installation, config, message):
    bob, _, _, installed, install, _ = installation
    _write_config(bob, config)
    result = install("--session-hook-ref", "HEAD")
    assert result.returncode != 0
    assert message in result.stderr
    assert not installed.exists()


def test_overlay_needs_a_workspace(installation):
    _, _, _, installed, install, checker = installation
    result = install("--session-hook-ref", "HEAD", workspace=None)
    assert result.returncode != 0
    assert "needs a workspace" in result.stderr
    assert not installed.exists()
    # Without overlays, no workspace is needed at all.
    result = install("--activate", workspace=None)
    assert result.returncode == 0, result.stderr
    assert checker.check(installed)[0] == []


def test_recorded_overlay_is_not_verified_without_its_workspace(
    installation, monkeypatch
):
    _, _, _, installed, install, checker = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    monkeypatch.setattr(checker, "WORKSPACE_DIR", None)
    findings, _ = checker.check(installed)
    assert any("no workspace was given" in msg for _, msg in findings)
    # A reinstall from elsewhere must not silently reattribute the overlay.
    result = install(workspace=None)
    assert result.returncode != 0
    assert "must come from this workspace" in result.stderr


def test_failed_verification_keeps_the_previous_install_live(installation, tmp_path):
    _, contrib, _, installed, install, checker = installation
    assert install("--activate").returncode == 0
    before = json.loads((installed / "manifest.json").read_text())["source_sha"]
    disarm = contrib / "scripts/hooks/disarm_auto_merge.py"
    disarm.chmod(0o644)
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    result = install()
    assert result.returncode != 0
    assert "auto-merge disarm not reachable" in result.stderr
    # The known-good tree is still the one core.hooksPath points at.
    assert json.loads((installed / "manifest.json").read_text())["source_sha"] == before
    assert os.access(installed / "scripts/hooks/disarm_auto_merge.py", os.X_OK)
    assert [p.name for p in tmp_path.iterdir() if ".new." in p.name] == []


def test_relative_install_root_passes_the_walk_up(installation, tmp_path):
    _, _, _, _, install, _ = installation
    result = install("--install-root", "./rel/hooks/")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "rel/hooks" / HOOK).is_file()


@pytest.mark.parametrize("source", ["config/git/repos.conf", "custom/repos.conf"])
def test_custom_allowlist_source_installs_at_the_hooks_destination(
    installation, source
):
    bob, _, _, installed, install, checker = installation
    write(bob, source, ALLOWED_TEXT)
    _write_config(bob, {"overlays": {"allowed_repos": {"source": source}}})
    commit(bob)
    result = install("--allowed-repos-ref", "HEAD", "--activate")
    assert result.returncode == 0, result.stderr
    assert (installed / ALLOWED).read_text() == ALLOWED_TEXT
    assert checker.check(installed)[0] == []
    result = install("--allowed-repos-ref", "HEAD", "--pin", f"{ALLOWED}=HEAD")
    assert result.returncode != 0
    assert "cannot combine" in result.stderr


@pytest.mark.parametrize("via_env", [False, True])
def test_checker_normalizes_workspace_subdirectory(installation, monkeypatch, via_env):
    bob, contrib, _, installed, install, _ = installation
    source = "custom/repos.conf"
    write(bob, source, ALLOWED_TEXT)
    _write_config(bob, {"overlays": {"allowed_repos": {"source": source}}})
    commit(bob)
    assert (
        install(
            "--session-hook-ref", "HEAD", "--allowed-repos-ref", "HEAD", "--activate"
        ).returncode
        == 0
    )
    subdir = bob / "custom"
    args = [] if via_env else ["--workspace", str(subdir)]
    if via_env:
        monkeypatch.setenv("WORKSPACE_DIR", str(subdir))
    result = subprocess.run(
        [
            "python3",
            str(ROOT / "scripts/git/check-global-hooks-drift.py"),
            "--install-root",
            str(installed),
            "--contrib-dir",
            str(contrib),
            "--json",
            *args,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_machine_identity_survives_install_and_real_commit(installation):
    bob, contrib, _, installed, install, checker = installation
    # Use the actual hook, not the fixture's placeholder: Alice's failing caller
    # is git commit with core.hooksPath pointing at the installed directory.
    precommit = "dotfiles/.config/git/hooks/pre-commit"
    write(contrib, precommit, (ROOT / precommit).read_text())
    guard = "scripts/git/guard-mass-delete.sh"
    write(contrib, guard, (ROOT / guard).read_text())
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    local = Path.home() / ".config/git/allowed-identities.conf"
    local.parent.mkdir(parents=True)
    local.write_text(
        'IDENTITY_ALLOWLIST=("alice@example.com" "alice-alt@example.com")\n'
    )
    subprocess.run(
        ["git", "config", "--global", "user.email", "alice@example.com"], check=True
    )
    result = install("--activate")
    assert result.returncode == 0, result.stderr
    dest = installed / "dotfiles/.config/git/allowed-identities.conf"
    assert dest.read_bytes() == local.read_bytes()
    assert checker.check(installed)[0] == []
    git(bob, "checkout", "-qb", "identity-smoke")
    git(bob, "config", "user.email", "alice@example.com")
    write(bob, "smoke.txt", "real hook commit\n")
    git(bob, "add", "smoke.txt")
    result = subprocess.run(
        ["git", "-C", str(bob), "commit", "-qm", "identity smoke"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert install().returncode == 0
    assert dest.read_bytes() == local.read_bytes()
    # A legitimate local update is actionable drift, not upstream staleness.
    local.write_text('IDENTITY_ALLOWLIST=("alice@example.com")\n')
    assert any("machine-local" in msg for _, msg in checker.check(installed)[0])
    assert install().returncode == 0
    assert checker.check(installed)[0] == []


@pytest.mark.parametrize(
    "text",
    [
        None,
        "IDENTITY_ALLOWLIST=()\n",
        "exit 0\n",
        'IDENTITY_ALLOWLIST=("someone-else@example.com")\n',
    ],
)
def test_unusable_identity_refuses_activation_and_preserves_install(installation, text):
    _, _, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    before = (installed / "manifest.json").read_bytes()
    subprocess.run(
        ["git", "config", "--global", "user.email", "alice@example.com"], check=True
    )
    if text is not None:
        local = Path.home() / ".config/git/allowed-identities.conf"
        local.parent.mkdir(parents=True)
        local.write_text(text)
    result = install("--activate")
    assert result.returncode != 0
    assert "identity" in result.stderr
    assert (installed / "manifest.json").read_bytes() == before


def test_reinstall_over_active_install_leaves_no_staging_directories(
    installation,
):
    """The swap is a single renameat2/renamex_np exchange inside Python, so the
    live path is never absent. A shell-level shim cannot observe that, so this
    only asserts the observable result: success and nothing left beside the root."""
    _, _, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    result = install()
    assert result.returncode == 0, result.stderr
    assert (installed / "manifest.json").is_file()
    leftovers = [
        p.name
        for p in installed.parent.iterdir()
        if ".new." in p.name or ".old." in p.name
    ]
    assert leftovers == []


def test_checker_rejects_another_active_installation(installation, tmp_path):
    import shutil

    _, _, _, installed, install, checker = installation
    assert install("--activate").returncode == 0
    other = tmp_path / "other-install"
    shutil.copytree(installed, other)
    write(other, HOOK, "#!/bin/sh\necho changed-active-hook\n")
    subprocess.run(
        ["git", "config", "--global", "core.hooksPath", str(other / HOOKS)],
        check=True,
    )
    assert any(
        level == "CRITICAL" and "different install" in message
        for level, message in checker.check(installed)[0]
    )


def test_install_freezes_ref_before_archive(installation, tmp_path, monkeypatch):
    _, contrib, _, installed, install, _ = installation
    original = git(contrib, "rev-parse", "origin/master")
    write(contrib, HOOK, "#!/bin/sh\necho later-ref\n")
    later = commit(contrib)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    import shutil

    real_git = shutil.which("git")
    assert real_git
    write(
        bin_dir,
        "git",
        f'#!/bin/bash\nfor arg in "$@"; do\n'
        f'  if [ "$arg" = archive ]; then\n'
        f'    "{real_git}" -C "{contrib}" update-ref refs/remotes/origin/master {later}\n'
        f'    break\n  fi\ndone\nexec "{real_git}" "$@"\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    result = install()
    assert result.returncode == 0, result.stderr
    manifest = json.loads((installed / "manifest.json").read_text())
    assert manifest["source_sha"] == original
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho contrib\n"


def test_manifest_escapes_install_root_and_hook_names(installation):
    _, _, _, installed, install, _ = installation
    quoted_root = installed.with_name('hooks"alice')
    assert install("--install-root", str(quoted_root), "--activate").returncode == 0
    write(quoted_root, f'{HOOKS}/custom"hook', "#!/bin/sh\nexit 0\n")
    result = install("--install-root", str(quoted_root))
    assert result.returncode == 0, result.stderr
    manifest = json.loads((quoted_root / "manifest.json").read_text())
    assert manifest["install_root"] == str(quoted_root)
    assert 'custom"hook' in manifest["unversioned"]
    assert f'{HOOKS}/custom"hook' in manifest["files"]


@pytest.mark.parametrize("name", ["pre-commit", "pre-push", "prepare-commit-msg"])
def test_checker_detects_disabled_hook(installation, name):
    _, contrib, _, installed, install, checker = installation
    rel = f"{HOOKS}/{name}"
    write(
        contrib,
        rel,
        PRE_COMMIT_TEXT + "# changed\n"
        if name == "pre-commit"
        else "#!/bin/sh\nexit 0\n",
    )
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    assert install("--activate").returncode == 0
    (installed / rel).chmod(0o644)
    assert any(
        level == "CRITICAL" and "executable" in message and name in message
        for level, message in checker.check(installed)[0]
    )


def test_checker_reports_corrupt_manifest_as_critical_json(installation):
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    (installed / "manifest.json").write_text("{")
    result = subprocess.run(
        [
            "python3",
            str(ROOT / "scripts/git/check-global-hooks-drift.py"),
            "--install-root",
            str(installed),
            "--workspace",
            str(bob),
            "--contrib-dir",
            str(contrib),
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert json.loads(result.stdout)["critical"] >= 1
    assert "manifest" in result.stdout


def test_concurrent_installer_refuses_before_mutation(installation):
    import fcntl

    _, _, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    before = (installed / "manifest.json").read_bytes()
    with Path(f"{installed}.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = install()
    assert result.returncode != 0
    assert "installer" in result.stderr
    assert (installed / "manifest.json").read_bytes() == before


def test_drift_hashes_raw_bytes(installation):
    _, contrib, _, installed, install, checker = installation
    (contrib / HOOK).write_bytes(b"#!/bin/sh\r\necho crlf\r\n\xff\n")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    assert install("--activate").returncode == 0
    assert checker.check(installed)[0] == []


def _run_checker(installed: Path, contrib: Path, bob: Path):
    """The exact invocation a timer or monitor uses: CLI, --json, exit status."""
    return subprocess.run(
        [
            "python3",
            str(ROOT / "scripts/git/check-global-hooks-drift.py"),
            "--install-root",
            str(installed),
            "--contrib-dir",
            str(contrib),
            "--workspace",
            str(bob),
            "--json",
        ],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "config_text",
    ["{not json", '{"overlays": ["x"]}', '{"overlays": {"allowed_repos": "x"}}'],
)
def test_checker_reports_unusable_workspace_config_instead_of_crashing(
    installation, config_text
):
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    config = bob / "config/git/global-hooks.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(config_text)

    result = _run_checker(installed, contrib, bob)
    assert "Traceback" not in result.stderr, result.stderr
    report = json.loads(result.stdout)
    assert result.returncode == 1  # a warning, not a crash
    assert any(
        "overlay config ignored" in f["message"] for f in report["findings"]
    ), report


@pytest.mark.parametrize(
    "mutation",
    [{"pins": [1]}, {"pins": "x"}, {"pins": ["no-equals"]}, {"files": []}],
)
def test_checker_exits_critical_on_malformed_manifest_shapes(installation, mutation):
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    manifest_path = installed / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.update(mutation)
    manifest_path.write_text(json.dumps(manifest))

    result = _run_checker(installed, contrib, bob)
    assert "Traceback" not in result.stderr, result.stderr
    report = json.loads(result.stdout)
    assert result.returncode == 2, result.stdout
    assert report["critical"] >= 1


@pytest.mark.parametrize(
    "guard",
    ["scripts/hooks/disarm_auto_merge.py", "scripts/hooks/worktree-push-guard"],
)
def test_checker_flags_a_guard_that_lost_its_execute_bit(installation, guard):
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    assert _run_checker(installed, contrib, bob).returncode == 0
    (installed / guard).chmod(0o644)  # bytes, and so the manifest hash, unchanged

    result = _run_checker(installed, contrib, bob)
    assert result.returncode == 2, result.stdout
    assert any(guard in f["message"] for f in json.loads(result.stdout)["findings"])


def test_tilde_hookspath_is_expanded_like_git_does(installation, tmp_path):
    bob, contrib, _, _, install, _ = installation
    root = tmp_path / "home/.local/share/git-hooks"
    assert install("--install-root", str(root), "--activate").returncode == 0
    subprocess.run(
        [
            "git",
            "config",
            "--global",
            "core.hooksPath",
            f"~/.local/share/git-hooks/{HOOKS}",
        ],
        check=True,
    )
    result = _run_checker(root, contrib, bob)
    assert result.returncode == 0, result.stdout

    # The installer must see the same active dir, so a hand-added hook survives.
    write(root, f"{HOOKS}/post-merge", "#!/bin/sh\necho local\n")
    again = install("--install-root", str(root))
    assert again.returncode == 0, again.stderr
    assert (root / HOOKS / "post-merge").is_file()


def test_failed_retention_ref_leaves_the_live_install_untouched(installation):
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    before = (installed / "manifest.json").read_text()
    git(bob, "branch", "feature")  # refs/heads/feature/x can no longer be created
    write(contrib, f"{HOOKS}/pre-push", "#!/bin/sh\necho changed\n")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))

    result = install(
        "--session-hook-ref", "HEAD", "--ref-namespace", "refs/heads/feature"
    )
    assert result.returncode != 0
    assert (installed / "manifest.json").read_text() == before
    assert (installed / HOOKS / "pre-push").read_text() == "#!/bin/sh\necho contrib\n"


def test_install_refuses_a_hook_that_lost_its_execute_bit_and_keeps_the_live_tree(
    installation,
):
    """git skips a non-executable hook, so activating one disables its enforcement."""
    _, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    before = json.loads((installed / "manifest.json").read_text())["source_sha"]
    (contrib / HOOK).chmod(0o644)  # mode 100755 -> 100644 in the source commit
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))

    result = install()
    assert result.returncode != 0
    assert "not executable" in result.stderr
    assert json.loads((installed / "manifest.json").read_text())["source_sha"] == before
    assert os.access(installed / HOOK, os.X_OK)


def test_failed_install_restores_retention_refs_it_already_moved(installation):
    """A later failure must not leave the live manifest's recorded SHA unreachable."""
    bob, _, first, installed, install, _ = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    assert git(bob, "rev-parse", RETENTION_REF) == first
    write(bob, SOURCE, "#!/bin/sh\necho second\n")
    commit(bob)
    # refs/agent-hooks/direct-publish can no longer be created (D/F conflict),
    # and it is written after the session-trailer ref.
    git(bob, "update-ref", f"{POLICY_REF}/blocker", first)

    result = install("--session-hook-ref", "HEAD", "--publish-policy-ref", "HEAD")
    assert result.returncode != 0
    assert git(bob, "rev-parse", RETENTION_REF) == first


def test_checker_warns_when_upstream_added_a_hook_the_install_lacks(installation):
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    assert _run_checker(installed, contrib, bob).returncode == 0
    # Every previously installed file is unchanged; only an addition lands.
    write(contrib, f"{HOOKS}/post-merge", "#!/bin/sh\necho new\n")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))

    result = _run_checker(installed, contrib, bob)
    assert result.returncode == 1, result.stdout
    assert any(
        "post-merge" in f["message"] and f["level"] == "WARN"
        for f in json.loads(result.stdout)["findings"]
    )


def test_pinned_non_executable_hook_is_refused(installation):
    """A pin written over an extracted 100755 file must not inherit its mode."""
    _, contrib, _, installed, install, _ = installation
    base = git(contrib, "rev-parse", "HEAD")
    (contrib / HOOKS / "pre-push").chmod(0o644)
    pinned = commit(contrib)
    git(contrib, "update-ref", "refs/remotes/origin/master", base)

    result = install("--pin", f"{HOOKS}/pre-push={pinned}", "--activate")
    assert result.returncode != 0
    assert "not executable" in result.stderr
    assert not installed.exists()


def test_symlinked_hook_is_refused(installation):
    _, contrib, _, installed, install, _ = installation
    (contrib / HOOKS / "commit-msg").symlink_to(contrib / HOOKS / "pre-push")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))

    result = install("--activate")
    assert result.returncode != 0
    assert "symlink" in result.stderr
    assert not installed.exists()


def test_checker_matches_upstream_files_with_unusual_names(installation):
    bob, contrib, _, installed, install, _ = installation
    write(contrib, f"{HOOKS}/café-hook", "#!/bin/sh\necho unicode\n")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    assert install("--activate").returncode == 0

    result = _run_checker(installed, contrib, bob)
    assert result.returncode == 0, result.stdout


def test_pin_never_writes_through_a_source_symlink(installation, tmp_path):
    """git archive extracts a symlink at a pinned path; the pin must not follow it."""
    _, contrib, _, installed, install, _ = installation
    pinned_ref = git(contrib, "rev-parse", "HEAD")
    outside = tmp_path / "outside-secret"
    outside.write_text("precious\n")
    (contrib / HOOKS / "pre-push").unlink()
    (contrib / HOOKS / "pre-push").symlink_to(outside)
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))

    result = install("--pin", f"{HOOKS}/pre-push={pinned_ref}", "--activate")
    assert result.returncode != 0
    assert "symlink" in result.stderr
    assert outside.read_text() == "precious\n"
    assert not installed.exists()


def test_checker_flags_an_installed_hook_swapped_for_an_identical_symlink(
    installation, tmp_path
):
    """A symlink to a byte-identical file passes a hash check but not a lstat check."""
    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    hook = installed / HOOKS / "pre-push"
    external = tmp_path / "external-copy"
    external.write_bytes(hook.read_bytes())
    external.chmod(0o755)
    hook.unlink()
    hook.symlink_to(external)

    result = _run_checker(installed, contrib, bob)
    assert result.returncode == 2, result.stdout
    assert any(
        "symlink" in f["message"] and f["level"] == "CRITICAL"
        for f in json.loads(result.stdout)["findings"]
    )


# --- gptme-contrib#3300: follow-ups from the #3285 review -------------------


def _git_wrapper(bin_dir: Path, body: str) -> None:
    """A git on PATH that runs ``body`` (bash, with $real set) around real git."""
    import shutil

    real_git = shutil.which("git")
    assert real_git
    write(bin_dir, "git", f'#!/bin/bash\nreal="{real_git}"\n{body}\n')


def test_path_check_uses_the_frozen_sha_when_the_ref_moves(
    installation, tmp_path, monkeypatch
):
    """A fetch mid-install that deletes a later source path must not abort it."""
    _, contrib, _, installed, install, _ = installation
    original = git(contrib, "rev-parse", "origin/master")
    git(contrib, "rm", "-q", "scripts/hooks/disarm_auto_merge.py")
    git(contrib, "commit", "-qm", "delete a later source path")
    later = git(contrib, "rev-parse", "HEAD")
    bin_dir = tmp_path / "bin"
    _git_wrapper(
        bin_dir,
        f'[[ " $* " == *" archive "* ]] && "$real" -C "{contrib}" '
        f"update-ref refs/remotes/origin/master {later}\n"
        'exec "$real" "$@"',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    result = install()
    assert result.returncode == 0, result.stderr
    manifest = json.loads((installed / "manifest.json").read_text())
    assert manifest["source_sha"] == original


def test_checker_compares_against_the_recorded_source_ref(installation):
    """An install from a tag must not read as stale against master forever."""
    _, contrib, _, installed, install, checker = installation
    git(contrib, "tag", "v1")
    write(contrib, f"{HOOKS}/pre-push", "#!/bin/sh\necho newer-master\n")
    git(contrib, "update-ref", "refs/remotes/origin/master", commit(contrib))
    result = install("--from-ref", "v1", "--activate")
    assert result.returncode == 0, result.stderr
    findings, _ = checker.check(installed)
    assert findings == [], findings


def test_pin_on_a_tag_install_reports_when_the_fix_lands_on_master(installation):
    """The pin check asks whether the fix reached master, not the frozen tag."""
    _, contrib, _, installed, install, checker = installation
    git(contrib, "tag", "v1")
    write(contrib, f"{HOOKS}/pre-push", "#!/bin/sh\necho fix\n")
    fix = commit(contrib)
    result = install(
        "--from-ref", "v1", "--pin", f"{HOOKS}/pre-push={fix}", "--activate"
    )
    assert result.returncode == 0, result.stderr
    findings, _ = checker.check(installed)
    assert any("pinned to unmerged" in m for _, m in findings), findings

    git(contrib, "update-ref", "refs/remotes/origin/master", fix)
    findings, _ = checker.check(installed)
    messages = [m for _, m in findings]
    assert any("pin no longer needed" in m for m in messages), messages
    assert not any("pinned to unmerged" in m for m in messages), messages
    # v1 still holds the old blob: dropping the pin and reinstalling from v1
    # would revert the fix, so the advice must say to move the install ref.
    advice = next(m for m in messages if "pin no longer needed" in m)
    assert "reinstall from origin/master, not v1" in advice, advice


def test_checker_falls_back_to_master_when_the_source_ref_is_gone(installation):
    """A deleted install branch is one warning, not a false 'removed upstream' per file."""
    _, contrib, _, installed, install, checker = installation
    git(contrib, "branch", "fix/foo")
    result = install("--from-ref", "fix/foo", "--activate")
    assert result.returncode == 0, result.stderr
    git(contrib, "branch", "-D", "fix/foo")
    findings, _ = checker.check(installed)
    assert len(findings) == 1, findings
    level, message = findings[0]
    assert level == "WARN"
    assert "fix/foo" in message and "origin/master" in message


def test_drop_session_hook_refuses_a_workspace_the_overlay_did_not_come_from(
    installation, tmp_path
):
    """Dropping from an unrelated repo would orphan the real retention ref."""
    bob, _, sha, installed, install, _ = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    result = install("--drop-session-hook", workspace=other)
    assert result.returncode != 0
    assert f"pass --workspace {bob}" in result.stderr
    assert git(bob, "rev-parse", RETENTION_REF) == sha
    assert (installed / HOOK).read_text() == "#!/bin/sh\necho committed-session\n"


def test_enclosing_worktree_only_ignores_a_repo_that_ignores_the_hooks(
    installation, tmp_path
):
    """Untracked, non-ignored hooks are still lost to `git stash -u` / `git clean`."""
    *_, checker = installation
    dotfiles = tmp_path / "dotfiles-home"
    dotfiles.mkdir()
    git(dotfiles, "init", "-q")
    hooks = dotfiles / ".local/share/git-hooks"
    write(dotfiles, ".local/share/git-hooks/pre-push", "#!/bin/sh\n")
    assert checker.enclosing_worktree(hooks) == dotfiles.resolve()  # untracked
    (dotfiles / ".gitignore").write_text(".local/\n")
    assert checker.enclosing_worktree(hooks) is None  # ignored: inert
    git(dotfiles, "add", "-f", ".")
    assert checker.enclosing_worktree(hooks) == dotfiles.resolve()  # tracked


def test_checker_flags_an_enclosing_repo_that_tracks_only_the_install_root(
    installation, tmp_path, monkeypatch
):
    """The guards and package beside hooks_dir count, not hooks_dir alone."""
    *_, checker = installation
    repo = tmp_path / "enclosing"
    root = repo / "install"
    (root / "scripts/hooks").mkdir(parents=True)
    (root / "scripts/hooks/worktree-push-guard").write_text("#!/bin/sh\n")
    (root / "hooks").mkdir()
    (repo / ".gitignore").write_text("install/hooks/\n")
    git(repo, "init", "-q")
    git(repo, "add", "-f", "install/scripts", ".gitignore")
    assert checker.enclosing_worktree(root / "hooks") is None
    assert checker.enclosing_worktree(root) == repo.resolve()


def test_drop_session_hook_accepts_a_manifest_without_a_recorded_namespace(
    installation,
):
    """Manifests written before ref_namespace was recorded must still drop."""
    bob, _, _, installed, install, _ = installation
    assert install("--session-hook-ref", "HEAD", "--activate").returncode == 0
    manifest = installed / "manifest.json"
    data = json.loads(manifest.read_text())
    del data["session_hook"]["ref_namespace"]
    manifest.write_text(json.dumps(data))
    result = install("--drop-session-hook")
    assert result.returncode == 0, result.stderr


def test_drop_session_hook_keeps_trailing_whitespace_in_the_recorded_workspace(
    installation, tmp_path
):
    """`read` must not strip a workspace path that ends in a space."""
    bob, _, _, _, install, _ = installation
    spaced = tmp_path / "bob "
    bob.rename(spaced)
    assert (
        install("--session-hook-ref", "HEAD", "--activate", workspace=spaced).returncode
        == 0
    )
    result = install("--drop-session-hook", workspace=spaced)
    assert result.returncode == 0, result.stderr


def test_drop_session_hook_refuses_a_ref_namespace_the_overlay_did_not_use(
    installation,
):
    """The retention ref lives under the install's namespace; the default misses it."""
    bob, _, sha, installed, install, _ = installation
    ns = "refs/cli-hooks"
    assert (
        install(
            "--session-hook-ref", "HEAD", "--ref-namespace", ns, "--activate"
        ).returncode
        == 0
    )
    assert git(bob, "rev-parse", f"{ns}/session-trailer") == sha
    result = install("--drop-session-hook")
    assert result.returncode != 0
    assert f"pass --ref-namespace {ns}" in result.stderr
    assert git(bob, "rev-parse", f"{ns}/session-trailer") == sha
    assert install("--drop-session-hook", "--ref-namespace", ns).returncode == 0


def test_checker_flags_an_installed_directory_swapped_for_a_symlink(
    installation, tmp_path
):
    """Identical copies behind a symlinked directory pass every per-file check."""
    import shutil

    bob, contrib, _, installed, install, _ = installation
    assert install("--activate").returncode == 0
    directory = installed / "scripts/hooks"
    copy = tmp_path / "external-hooks"
    shutil.copytree(directory, copy, symlinks=True)
    shutil.rmtree(directory)
    directory.symlink_to(copy)
    result = _run_checker(installed, contrib, bob)
    assert result.returncode == 2, result.stdout
    assert any(
        "directory above an installed file is a symlink" in f["message"]
        for f in json.loads(result.stdout)["findings"]
    )


def test_pin_takes_bytes_and_mode_from_one_commit(installation, tmp_path, monkeypatch):
    """A pin ref that advances between show and ls-tree must not mix commits."""
    _, contrib, _, installed, install, _ = installation
    base = git(contrib, "rev-parse", "HEAD")
    write(contrib, f"{HOOKS}/pre-push", "#!/bin/sh\necho pinned\n")
    git(contrib, "update-ref", "refs/heads/pin", commit(contrib))
    (contrib / HOOKS / "pre-push").chmod(0o644)
    later = commit(contrib)
    git(contrib, "update-ref", "refs/remotes/origin/master", base)
    marker = tmp_path / "moved"
    bin_dir = tmp_path / "bin"
    _git_wrapper(
        bin_dir,
        '"$real" "$@"; rc=$?\n'
        f'if [[ " $* " == *" show "* ]] && [ ! -e "{marker}" ]; then\n'
        f'  touch "{marker}"; "$real" -C "{contrib}" update-ref refs/heads/pin {later}\n'
        'fi\nexit "$rc"',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    result = install("--pin", f"{HOOKS}/pre-push=pin", "--activate")
    assert result.returncode == 0, result.stderr
    assert marker.exists()
    assert (installed / HOOKS / "pre-push").read_text() == "#!/bin/sh\necho pinned\n"
    assert os.access(installed / HOOKS / "pre-push", os.X_OK)
