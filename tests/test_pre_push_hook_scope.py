"""The pre-push hook's origin-scoping and range-limit override must mean what they say.

Two defects our own AI reviewer found on gptme/gptme-contrib#1380
(ErikBjare/bob#1122), both of the same shape: a documented behaviour that the
code does not actually implement.

* The force-reset guard was scoped to origin by wrapping *only* the ``git fetch``
  in a remote-name check. The reflog comparison after it still read
  ``refs/remotes/origin/$branch`` unconditionally, so pushing to a mirror was
  still blocked by an origin force-reset.
* The skip message tells you to set ``MASS_DELETE_COMMIT_RANGE_LIMIT=0`` to force
  the full scan, but the comparison was ``count -gt limit`` — so 0 made *every*
  non-empty range take the skip branch and disabled the guard entirely.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "dotfiles" / ".config" / "git" / "hooks" / "pre-push"

ZERO = "0" * 40
FORCE_RESET_ERROR = "was force-reset"
SKIP_MESSAGE = "skipping per-commit mass-delete scan"


def _git(repo: Path, *args: str) -> str:
    # `--no-verify` on fixture commits: Bob's global core.hooksPath points at the
    # real hook set, which these temp repos cannot satisfy.
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _init(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    # A dead origin URL: the hook's `git fetch origin` fails harmlessly (it is
    # `|| true`), which keeps the reflog we plant below under our control.
    _git(repo, "remote", "add", "origin", str(tmp_path / "nonexistent.git"))
    # A genuine mirror: a real remote at a DIFFERENT url.
    _git(repo, "remote", "add", "mirror", str(tmp_path / "mirror.git"))
    _git(repo, "remote", "add", "forgejo", str(tmp_path / "forgejo.git"))
    _git(repo, "remote", "add", "backup", str(tmp_path / "backup.git"))
    # An ALIAS of origin: a different name pointing at origin's own url.
    _git(repo, "remote", "add", "upstream", str(tmp_path / "nonexistent.git"))
    return repo


def _commit(repo: Path, name: str, body: str = "x\n") -> str:
    (repo / name).write_text(body)
    _git(repo, "add", name)
    _git(repo, "commit", "--no-verify", "-qm", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


def _run_hook(
    repo: Path, stdin: str, *argv: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    # The real worktree push guard runs from this checkout: keep its claims and
    # ledger rows out of the live agent workspace.
    full_env = {
        **os.environ,
        "COORDINATION_DB": str(repo.parent / "coord.db"),
        "AGENT_WORKSPACE": str(repo.parent),
        # Remote aliases point at real hosts (github.com, ssh.github.com), and
        # the hook's ls-remote and unbounded `git fetch origin` both reach them
        # (merge-group run 50383641139 timed out). Fail every transport at once:
        # bound ls-remote, ssh exits non-zero, https hits a closed proxy port (no
        # NO_PROXY bypass), no prompts. No `insteadOf`: it alters `git remote get-url`.
        "MASS_DELETE_LS_REMOTE_TIMEOUT": "2",
        "GIT_SSH_COMMAND": "false",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.proxy",
        "GIT_CONFIG_VALUE_0": "http://127.0.0.1:9",
        "NO_PROXY": "",
        "no_proxy": "",
        **(env or {}),
    }
    return subprocess.run(
        [str(HOOK), *argv],
        cwd=repo,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        env=full_env,
    )


# ---------------------------------------------------------------------------
# Force-reset guard: scoped to origin, in full.
# ---------------------------------------------------------------------------


def _repo_with_force_reset_reflog(tmp_path: Path) -> tuple[Path, str]:
    """A repo whose origin/master reflog holds a non-fast-forward transition."""
    repo = _init(tmp_path)
    base = _commit(repo, "README")
    _git(repo, "checkout", "-q", "-b", "sideline", base)
    diverged = _commit(repo, "sideline.txt")
    _git(repo, "checkout", "-q", "-")

    # Two reflog entries where the older is NOT an ancestor of the newer —
    # exactly what a human force-resetting origin/master leaves behind.
    _git(repo, "update-ref", "refs/remotes/origin/master", diverged)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)

    head = _commit(repo, "local.txt")
    return repo, head


def test_force_reset_guard_fires_when_pushing_to_origin(tmp_path: Path) -> None:
    """The guard itself must still work — otherwise the fix just disables it."""
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "origin",
        "git@github.com:o/r.git",
    )
    assert FORCE_RESET_ERROR in proc.stderr, proc.stderr
    assert proc.returncode == 1


@pytest.mark.parametrize("remote", ["mirror", "forgejo", "backup"])
def test_force_reset_guard_does_not_block_a_non_origin_push(
    tmp_path: Path, remote: str
) -> None:
    """The regression: a stale origin reflog must not block a mirror push.

    Skipping only the fetch left the reflog comparison in place, so this still
    exited 1 with an error about a remote the user was not pushing to.
    """
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        remote,
        f"git@example.com:o/{remote}.git",
    )
    assert FORCE_RESET_ERROR not in proc.stderr, proc.stderr


def test_force_reset_guard_still_applies_when_invoked_outside_git(
    tmp_path: Path,
) -> None:
    """No remote name (direct invocation) keeps the old, protective behaviour."""
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    proc = _run_hook(repo, f"refs/heads/master {head} refs/heads/master {head}\n")
    assert FORCE_RESET_ERROR in proc.stderr, proc.stderr
    assert proc.returncode == 1


# ---------------------------------------------------------------------------
# MASS_DELETE_COMMIT_RANGE_LIMIT: 0 means "no limit", as documented.
# ---------------------------------------------------------------------------


def _repo_with_mass_deletion(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose tip commit deletes more files than MASS_DELETE_THRESHOLD=1."""
    repo = _init(tmp_path)
    for name in ("a.txt", "b.txt", "c.txt"):
        (repo / name).write_text("x\n")
    _git(repo, "add", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "seed")
    base = _git(repo, "rev-parse", "HEAD")

    _git(repo, "rm", "-q", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "delete everything")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def test_range_limit_zero_forces_the_full_scan(tmp_path: Path) -> None:
    """The regression: 0 is the documented "force the scan" value.

    With `count -gt 0`, every non-empty range satisfied the skip condition, so
    the override silently disabled the guard it claimed to force on.
    """
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        "git@github.com:o/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    # The scan ran, and the mass deletion it exists to catch was caught.
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_range_limit_above_the_range_still_scans(tmp_path: Path) -> None:
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        "git@github.com:o/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "500", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1


def test_commits_already_on_another_remote_are_not_rescanned(tmp_path: Path) -> None:
    """A fork rebase must not re-check upstream's own landed mass deletion.

    The fork's branch sits at ``base``; upstream master already contains the
    deletion commit; the rebased branch adds one commit on top. Only that new
    commit is ours to check.
    """
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/upstream/master", head)
    tip = _commit(repo, "new.txt")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {base}\n",
        "fork",
        "git@github.com:me/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


@pytest.mark.parametrize(
    "new_branch,remote", [(False, "upstream"), (True, "upstream"), (True, "mirror")]
)
def test_pruned_exclusion_ref_does_not_disable_mass_delete_scan(
    tmp_path: Path, new_branch: bool, remote: str
) -> None:
    """Prune after enumeration, before rev-list, without a timing-dependent fetch."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    ref = f"refs/remotes/{remote}/main"
    _git(repo, "update-ref", ref, base)
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = for-each-ref ]; then\n'
        '    output=$("$REAL_GIT" "$@") || exit $?\n'
        '    case "$output" in\n'
        '        *"$PRUNE_REF "*) "$REAL_GIT" update-ref -d "$PRUNE_REF" ;;\n'
        "    esac\n"
        '    printf "%s\\n" "$output"\n'
        "else\n"
        '    exec "$REAL_GIT" "$@"\n'
        "fi\n"
    )
    wrapper.chmod(0o755)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "mirror",
        _git(repo, "remote", "get-url", "mirror"),
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "REAL_GIT": real_git,
            "PRUNE_REF": ref,
            "MASS_DELETE_COMMIT_RANGE_LIMIT": "0",
            "MASS_DELETE_THRESHOLD": "1",
        },
    )
    assert not _git(repo, "for-each-ref", "--format=%(refname)", ref)
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


def test_stale_destination_tracking_ref_does_not_bypass_guard(tmp_path: Path) -> None:
    """A stale origin tracking ref must not let a destructive commit skip the scan.

    Scenario: someone force-reset ``origin/topic`` to ``base`` (deletion's parent).
    Our local ``refs/remotes/origin/topic`` still points to ``head`` (the deletion
    commit). Git passes ``remote_sha=base``. The guard must scan ``head``; only the
    destination remote's stale ref caused the problem, and we must not exclude it.
    """
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    # Stale: our local tracking ref still points to the deletion commit.
    _git(repo, "update-ref", "refs/remotes/origin/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        "git@github.com:me/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_stale_dest_tracking_ref_does_not_bypass_guard_on_new_branch(
    tmp_path: Path,
) -> None:
    """Stale destination tracking ref must not bypass the guard for a new-branch push.

    Scenario: ``origin/topic`` was deleted remotely but the clone still has
    ``refs/remotes/origin/topic`` pointing to the destructive commit. Git
    supplies ``remote_sha=ZERO`` (new branch). The old ``--remotes`` range
    would exclude ``origin/topic=D``, hiding D from the scan; the fix uses
    ``_other_remotes`` (which excludes only non-destination remotes).
    """
    repo, _base, head = _repo_with_mass_deletion(tmp_path)
    # Clone retains a stale tracking ref on the push destination.
    _git(repo, "update-ref", "refs/remotes/origin/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "origin",
        "git@github.com:me/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_backup_remote_fetching_same_repo_is_not_excluded(tmp_path: Path) -> None:
    """A remote that fetches from the destination must not hide destructive commits.

    The exclusion list is built from push URLs, but tracking refs describe what
    was *fetched*. A 'backup' remote configured to fetch from the same repository
    as origin but push to a different forge can retain a stale tracking ref
    pointing to a destructive commit. That ref must not exclude the commit from
    the scan when we push to origin.
    """
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    origin_url = _git(repo, "remote", "get-url", "origin").strip()
    # backup fetches from the same place as origin (same URL) but pushes elsewhere.
    _git(repo, "remote", "set-url", "backup", origin_url)
    _git(repo, "remote", "set-url", "--push", "backup", str(tmp_path / "backup.git"))
    # Stale tracking ref on backup pointing to the deletion commit.
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        origin_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, (
        "guard should fire: backup's stale ref points to the deletion commit "
        f"but must not exclude it\nstdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    )


@pytest.mark.parametrize("new_branch", [False, True])
def test_range_limit_smaller_than_range_blocks(
    tmp_path: Path, new_branch: bool
) -> None:
    """An over-limit range needs an explicit full scan or deliberate override."""
    repo = _init(tmp_path)
    base = _commit(repo, "README")
    for i in range(3):
        _commit(repo, f"f{i}.txt")
    head = _git(repo, "rev-parse", "HEAD")
    remote_sha = ZERO if new_branch else base
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {remote_sha}\n",
        "origin",
        "git@github.com:o/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: mass-delete scan range exceeds limit" in proc.stderr
    assert "MASS_DELETE_COMMIT_RANGE_LIMIT=0" in proc.stderr
    assert "ALLOW_MASS_DELETE=1" in proc.stderr
    assert SKIP_MESSAGE not in proc.stderr


def test_non_numeric_range_limit_falls_back_to_the_default(tmp_path: Path) -> None:
    """A typo must not error out or disable the guard."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        "git@github.com:o/r.git",
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "lots", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert "integer expression expected" not in proc.stderr, proc.stderr
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1


@pytest.mark.parametrize(
    ("origin_url", "alias_url"),
    [
        ("https://github.com/Org/Repo.git", "https://github.com/org/repo"),
        ("git@github.com:Org/Repo.git", "ssh://git@GITHUB.com/org/repo"),
        ("https://github.com/org/repo.git/", "git@github.com:org/repo.git"),
        # Explicit SSH port 22 (default) is still origin — the port must be stripped.
        ("git@github.com:org/repo.git", "ssh://git@github.com:22/org/repo.git"),
        # Explicit HTTPS port 443 (default) is still origin — well-known port stripped.
        ("https://github.com/org/repo.git", "https://github.com:443/org/repo.git"),
        # GitHub's alternative SSH host (port 443 for firewall traversal) is still origin.
        ("git@github.com:org/repo.git", "ssh://git@ssh.github.com:443/org/repo.git"),
    ],
)
def test_force_reset_guard_still_applies_to_a_remote_aliasing_origin(
    tmp_path: Path, origin_url: str, alias_url: str
) -> None:
    """Equivalent URL spellings still identify origin, not a mirror."""
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    _git(repo, "remote", "set-url", "origin", origin_url)
    _git(repo, "remote", "set-url", "upstream", alias_url)
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "upstream",
        alias_url,
    )
    assert FORCE_RESET_ERROR in proc.stderr, proc.stderr
    assert proc.returncode == 1


def test_force_reset_guard_does_not_block_push_to_non_standard_port(
    tmp_path: Path,
) -> None:
    """A non-standard port produces a distinct canonical identity — not origin.

    origin is https://github.com/org/repo.git (port 443 implicit).
    A mirror on port 8443 of the same host must not be treated as origin — it is
    a genuinely different endpoint. The port-strip rule must only strip well-known
    defaults (22 for SSH, 443 for HTTPS), not all numeric ports.
    """
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    _git(repo, "remote", "set-url", "origin", "https://github.com/org/repo.git")
    _git(repo, "remote", "add", "mirror8443", "https://github.com:8443/org/repo.git")
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "mirror8443",
        "https://github.com:8443/org/repo.git",
    )
    assert FORCE_RESET_ERROR not in proc.stderr, proc.stderr


def test_force_reset_guard_applies_to_a_remote_whose_pushurl_is_origin(
    tmp_path: Path,
) -> None:
    """A push lands at `pushurl`, not `url` — the guard must follow it.

    `git remote add upstream <other>` + `git remote set-url --push upstream
    <origin>` is a real fork workflow: fetch from one place, push to another.
    Comparing fetch URLs made this remote look like a mirror and skipped the
    guard, even though the push rewrites origin's own history.
    """
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    origin_url = _git(repo, "remote", "get-url", "origin").strip()
    _git(repo, "remote", "set-url", "upstream", "https://example.invalid/o/x.git")
    _git(repo, "remote", "set-url", "--push", "upstream", origin_url)
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "upstream",
        origin_url,
    )
    assert FORCE_RESET_ERROR in proc.stderr, proc.stderr
    assert proc.returncode == 1


def test_mirror_push_is_still_skipped_when_pushurl_differs(tmp_path: Path) -> None:
    """The converse: a genuine mirror (pushurl elsewhere) still skips the guard."""
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    _git(repo, "remote", "set-url", "mirror", "https://example.invalid/o/x.git")
    _git(
        repo, "remote", "set-url", "--push", "mirror", "https://example.invalid/o/y.git"
    )
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "mirror",
        "https://example.invalid/o/y.git",
    )
    assert FORCE_RESET_ERROR not in proc.stderr, proc.stderr


def test_force_reset_guard_applies_when_the_remote_cannot_be_resolved(
    tmp_path: Path,
) -> None:
    """An unrecognised remote name is not evidence of a mirror. Fail closed."""
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "never-configured",
        "git@example.com:o/x.git",
    )
    assert FORCE_RESET_ERROR in proc.stderr, proc.stderr


def test_force_reset_guard_fails_closed_when_origin_pushurl_differs(
    tmp_path: Path,
) -> None:
    """Guard exits 1 when origin.pushurl points somewhere different from origin.url.

    git fetch origin reads from the fetch URL and updates refs/remotes/origin/...
    for that endpoint. If origin.pushurl is a different repository, a force-reset
    on the push target is invisible to the reflog check — the guard would fail open.
    The fix: fail closed rather than silently using a stale reflog snapshot.
    """
    repo = _init(tmp_path)
    _git(repo, "remote", "set-url", "origin", "https://github.com/org/fetch-repo.git")
    _git(
        repo,
        "remote",
        "set-url",
        "--push",
        "origin",
        "https://github.com/org/push-repo.git",
    )
    head = _commit(repo, "README")
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "origin",
        "https://github.com/org/push-repo.git",
    )
    assert (
        proc.returncode == 1
    ), f"expected exit 1 (fail closed), got {proc.returncode}\n{proc.stderr}"
    assert "pushurl" in proc.stderr or "push" in proc.stderr.lower(), proc.stderr


def test_force_reset_guard_runs_when_origin_pushurl_matches_fetchurl(
    tmp_path: Path,
) -> None:
    """Guard still applies when pushurl and fetchurl resolve to the same repository.

    A common configuration is an explicit pushurl that is just an alternate
    spelling of the same repo (e.g. SSH push URL vs HTTPS fetch URL). The guard
    must still run in this case — skipping it would defeat the protection for
    normal single-remote setups that configure both spellings.
    """
    repo, head = _repo_with_force_reset_reflog(tmp_path)
    # Same repo, different URL spellings — canonically identical.
    _git(repo, "remote", "set-url", "origin", "https://github.com/org/repo.git")
    _git(repo, "remote", "set-url", "--push", "origin", "git@github.com:org/repo.git")
    proc = _run_hook(
        repo,
        f"refs/heads/master {head} refs/heads/master {head}\n",
        "origin",
        "git@github.com:org/repo.git",
    )
    assert FORCE_RESET_ERROR in proc.stderr, proc.stderr
    assert proc.returncode == 1


def test_single_remote_new_branch_over_limit_blocks_without_cached_baseline(
    tmp_path: Path,
) -> None:
    """A single-remote first push must block rather than trust cached history."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "remote", "add", "origin", str(tmp_path / "nonexistent.git"))

    # Seed files so the deletion commit exceeds the threshold.
    for name in ("a.txt", "b.txt", "c.txt"):
        (repo / name).write_text("x\n")
    _git(repo, "add", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "seed")
    base = _git(repo, "rev-parse", "HEAD")
    # origin/master already published the seed commit.
    _git(repo, "update-ref", "refs/remotes/origin/master", base)

    # New topic branch: one mass-deletion on top of base.
    _git(repo, "rm", "-q", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "delete everything")
    head = _git(repo, "rev-parse", "HEAD")

    # Both commits remain in range: the cached ancestor may have been reset.
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "origin",
        _git(repo, "remote", "get-url", "origin"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_bare_url_push_cannot_use_cached_destination_baseline(
    tmp_path: Path,
) -> None:
    """Bare-URL pushes protect destination aliases but cannot trust their cache."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    origin_url = str(tmp_path / "nonexistent.git")
    _git(repo, "remote", "add", "origin", origin_url)

    for name in ("a.txt", "b.txt", "c.txt"):
        (repo / name).write_text("x\n")
    _git(repo, "add", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "seed")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", base)

    _git(repo, "rm", "-q", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "delete everything")
    head = _git(repo, "rev-parse", "HEAD")

    # Pass origin_url as argv[1] (the remote "name") and again as argv[2] (URL),
    # simulating `git push <url> topic` with no configured remote name.
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        origin_url,  # argv[1]: URL as remote name
        origin_url,  # argv[2]: URL
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_relative_remote_url_matches_absolute_destination(tmp_path: Path) -> None:
    """Relative-URL origin is recognised as the push destination.

    When origin is configured with a relative path (../nonexistent.git) and the
    push is made to the equivalent absolute URL, the hook must treat them as the
    same repository.  Before this fix, _canonical_remote_url left the paths
    distinct so origin entered _other_remotes; a stale refs/remotes/origin/topic
    at the destructive commit D was then excluded from the scan via
    ``--remotes=origin``, silently permitting the destructive re-push.
    """
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    # repo is at tmp_path/repo; ../nonexistent.git resolves to tmp_path/nonexistent.git
    dest_abs = str(tmp_path / "nonexistent.git")
    _git(repo, "remote", "set-url", "origin", "../nonexistent.git")
    # Stale tracking ref at the destructive commit on the push destination.
    _git(repo, "update-ref", "refs/remotes/origin/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        dest_abs,
        dest_abs,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, (
        "Guard must fire even when origin uses a relative-path URL alias.\n"
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )


@pytest.mark.parametrize("remote_sha", [ZERO, "base"])
def test_bare_relative_alias_does_not_hide_destination_commit(
    tmp_path: Path, remote_sha: str
) -> None:
    """A plain relative path is a local URL too, even without ./ or ../."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = str(repo / "destination.git")
    _git(repo, "remote", "set-url", "origin", destination)
    _git(repo, "remote", "set-url", "backup", "destination.git")
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    advertised = base if remote_sha == "base" else remote_sha
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {advertised}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("remote_sha", [ZERO, "base"])
@pytest.mark.parametrize("file_url_destination", [False, True])
@pytest.mark.parametrize("filename", ["Destination.git", "My Repo%20:Name.git"])
def test_file_url_alias_does_not_hide_destination_commit(
    tmp_path: Path, remote_sha: str, file_url_destination: bool, filename: str
) -> None:
    """Local paths and file:// URLs must identify the same destination."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    local_path = tmp_path / filename
    file_url = local_path.as_uri()
    configured, destination = (
        (str(local_path), file_url)
        if file_url_destination
        else (file_url, str(local_path))
    )
    _git(repo, "remote", "set-url", "origin", configured)
    _git(repo, "update-ref", "refs/remotes/origin/topic", head)
    advertised = base if remote_sha == "base" else remote_sha
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {advertised}\n",
        destination,
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("remote_sha", [ZERO, "base"])
def test_secondary_push_url_alias_does_not_hide_destination_commit(
    tmp_path: Path, remote_sha: str
) -> None:
    """Every configured push destination participates in alias protection."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = _git(repo, "remote", "get-url", "origin")
    mirror = _git(repo, "remote", "get-url", "backup")
    _git(repo, "remote", "set-url", "--add", "--push", "backup", mirror)
    _git(repo, "remote", "set-url", "--add", "--push", "backup", destination)
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    advertised = base if remote_sha == "base" else remote_sha
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {advertised}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


def test_head_prefixed_destination_branch_cannot_scope_new_branch(
    tmp_path: Path,
) -> None:
    """No destination branch, including HEAD-feature, can establish freshness."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/HEAD-feature", base)
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: mass-delete scan range exceeds limit" in proc.stderr


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://FORGE.example/team/Repo.git", "forge.example/team/Repo"),
        ("git@FORGE.example:team/Repo.git", "scp-home:git@forge.example/team/Repo"),
        ("other@FORGE.example:team/Repo.git", "scp-home:other@forge.example/team/Repo"),
        ("git@FORGE.example:/team/Repo.git", "forge.example/team/Repo"),
        ("ssh://git@FORGE.example/team/Repo.git", "forge.example/team/Repo"),
        ("https://GITHUB.com/Team/Repo.git", "github.com/team/repo"),
    ],
)
def test_network_identity_preserves_case_sensitive_repository_paths(
    url: str, expected: str
) -> None:
    """Only GitHub is known to have case-insensitive repository paths."""
    functions = HOOK.read_text().split(
        "# Read stdin before any subprocess consumes it."
    )[0]
    proc = subprocess.run(
        ["bash", "-c", functions + '\n_canonical_remote_url "$1"', "hook", url],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == expected


@pytest.mark.parametrize("scheme", ["https", "ssh"])
def test_case_sensitive_push_alias_does_not_borrow_wrong_tracking_baseline(
    tmp_path: Path, scheme: str
) -> None:
    """A fetch-only alias must not become the new-branch push baseline."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    prefix = "https://forge.example/" if scheme == "https" else "git@forge.example:"
    destination = f"{prefix}team/repo.git"
    _git(repo, "remote", "add", "alpha", destination)
    _git(repo, "remote", "set-url", "--push", "alpha", f"{prefix}team/Repo.git")
    _git(repo, "remote", "add", "beta", destination)
    _git(repo, "update-ref", "refs/remotes/alpha/master", head)
    _git(repo, "update-ref", "refs/remotes/beta/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        destination,
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("nested_alias", [False, True])
def test_new_branch_does_not_borrow_nested_remote_baseline(
    tmp_path: Path, nested_alias: bool
) -> None:
    """for-each-ref's recursive prefix is not an exact remote namespace."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = _git(repo, "remote", "get-url", "origin")
    _git(repo, "remote", "add", "team", destination)
    nested_url = destination if nested_alias else str(tmp_path / "nested.git")
    # Newer git (2.55 on CI) refuses `remote add` for a nested name, but older
    # git and hand-edited config still produce one; write the config directly.
    _git(repo, "config", "remote.team/fork.url", nested_url)
    _git(
        repo,
        "config",
        "remote.team/fork.fetch",
        "+refs/heads/*:refs/remotes/team/fork/*",
    )
    # Neither the destination ancestor nor the nested stale topic proves what
    # the server still contains. An unlimited scan must inspect the deletion.
    _git(repo, "update-ref", "refs/remotes/team/master", base)
    _git(repo, "update-ref", "refs/remotes/team/fork/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "team",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    # The global pass conservatively protects nested namespaces under the
    # destination prefix, even when their URLs differ.
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_absolute_ssh_alias_retains_destination_commits(
    tmp_path: Path, new_branch: bool, reverse: bool
) -> None:
    """SCP absolute paths and ssh:// paths describe the same destination."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination, alias = "ssh://git@host/srv/r.git", "git@host:/srv/r.git"
    if reverse:
        destination, alias = alias, destination
    _git(repo, "remote", "set-url", "origin", destination)
    _git(repo, "remote", "set-url", "backup", alias)
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("exact", [False, True])
def test_destination_custom_fetch_namespace_is_not_another_remote(
    tmp_path: Path, new_branch: bool, exact: bool
) -> None:
    """A remote name does not establish ownership of its tracking namespace."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = _git(repo, "remote", "get-url", "origin")
    _git(repo, "remote", "add", "cache", str(tmp_path / "cache.git"))
    refspec = (
        "+refs/heads/topic:refs/remotes/cache/topic"
        if exact
        else "+refs/heads/*:refs/remotes/cache/*"
    )
    _git(repo, "config", "--add", "remote.origin.fetch", refspec)
    _git(repo, "update-ref", "refs/remotes/cache/topic", head)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("named", [False, True])
def test_push_only_alias_cannot_supply_new_branch_baseline(
    tmp_path: Path, named: bool
) -> None:
    """Tracking history from A is not a baseline for a push to B."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = str(tmp_path / "destination.git")
    _git(repo, "remote", "add", "alpha", str(tmp_path / "source.git"))
    _git(repo, "config", "remote.alpha.pushurl", destination)
    _git(repo, "update-ref", "refs/remotes/alpha/master", head)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "alpha" if named else destination,
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("wildcard", [False, True])
def test_renamed_fetch_tracking_ref_is_not_new_branch_baseline(
    tmp_path: Path, wildcard: bool
) -> None:
    """A deleted branch's stale tracking ref can have a different local name."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = _git(repo, "remote", "get-url", "mirror")
    spec = (
        "+refs/heads/*:refs/remotes/mirror/cache-*"
        if wildcard
        else "+refs/heads/topic:refs/remotes/mirror/cache"
    )
    _git(repo, "config", "--replace-all", "remote.mirror.fetch", spec)
    tracking = "cache-topic" if wildcard else "cache"
    _git(repo, "update-ref", f"refs/remotes/mirror/{tracking}", head)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "mirror",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("wildcard", [False, True])
def test_other_remote_fetch_mapping_is_not_destination_baseline(
    tmp_path: Path, wildcard: bool
) -> None:
    """A fetch destination's prefix does not prove its repository of origin."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = _git(repo, "remote", "get-url", "mirror")
    _git(repo, "remote", "add", "cache", str(tmp_path / "cache.git"))
    spec = (
        "+refs/heads/*:refs/remotes/mirror/cache-*"
        if wildcard
        else "+refs/heads/main:refs/remotes/mirror/cache-topic"
    )
    _git(repo, "config", "--replace-all", "remote.cache.fetch", spec)
    _git(repo, "update-ref", "refs/remotes/mirror/cache-topic", head)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "mirror",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


def test_empty_fetch_destination_does_not_abort_ordinary_push(tmp_path: Path) -> None:
    """A FETCH_HEAD-only refspec must not leak false status under set -e."""
    repo = _init(tmp_path)
    base = _commit(repo, "seed.txt")
    head = _commit(repo, "topic.txt")
    _git(repo, "config", "--add", "remote.mirror.fetch", "refs/heads/main:")
    destination = _git(repo, "remote", "get-url", "mirror")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "mirror",
        destination,
    )
    assert proc.returncode == 0, proc.stderr


def test_ssh_home_relative_remote_is_not_root_absolute_baseline(tmp_path: Path) -> None:
    """Protect the relative remote from the other-history exemption to isolate aliasing."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = "git@host:/repo.git"
    _git(repo, "remote", "add", "alpha", "git@host:repo.git")
    # A secondary push URL protects alpha's refs from the deliberate exemption
    # for other repositories; its different fetch endpoint cannot supply history.
    _git(repo, "config", "--add", "remote.alpha.pushurl", "git@host:repo.git")
    _git(repo, "config", "--add", "remote.alpha.pushurl", destination)
    _git(repo, "update-ref", "refs/remotes/alpha/master", head)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        destination,
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("namespace", ["refs/remotes/vendor", "refs/vendor"])
@pytest.mark.parametrize("wildcard", [False, True])
def test_other_remote_custom_fetch_history_is_excluded(
    tmp_path: Path, namespace: str, wildcard: bool
) -> None:
    """Published upstream history is exempt even outside refs/remotes/<name>."""
    repo, base, deletion = _repo_with_mass_deletion(tmp_path)
    _git(repo, "remote", "set-url", "upstream", str(tmp_path / "upstream.git"))
    source = "*" if wildcard else "master"
    _git(
        repo,
        "config",
        "--replace-all",
        "remote.upstream.fetch",
        f"+refs/heads/{source}:{namespace}/{source}",
    )
    _git(repo, "update-ref", f"{namespace}/master", deletion)
    head = _commit(repo, "local.txt")
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "PUSH BLOCKED: commit" not in proc.stderr, proc.stderr


@pytest.mark.parametrize("namespace", ["refs/remotes/cache", "refs/cache"])
@pytest.mark.parametrize("wildcard", [False, True])
def test_destination_custom_fetch_history_cannot_scope_new_branch_range(
    tmp_path: Path, namespace: str, wildcard: bool
) -> None:
    """Even a custom destination mapping cannot prove a cached ancestor is fresh."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    source = "*" if wildcard else "master"
    _git(
        repo,
        "config",
        "--replace-all",
        "remote.origin.fetch",
        f"+refs/heads/{source}:{namespace}/{source}",
    )
    _git(repo, "update-ref", f"{namespace}/master", base)
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: mass-delete scan range exceeds limit" in proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
def test_custom_fetch_outside_remotes_retains_stale_destination(
    tmp_path: Path, new_branch: bool
) -> None:
    """Widening enumeration must not exempt mapped destination history."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(
        repo,
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/*:refs/cache/*",
    )
    _git(repo, "update-ref", "refs/cache/topic", head)
    _git(repo, "update-ref", "refs/cache/master", base)
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


def test_unmapped_local_refs_are_not_new_branch_baselines(tmp_path: Path) -> None:
    """A wider ref walk cannot turn ordinary local branches/tags into history."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    _git(repo, "update-ref", "refs/tags/destructive", head)
    _git(repo, "update-ref", "refs/cache/unowned", head)
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_gitlab_ssh_https_alias_retains_destination_commits(
    tmp_path: Path, new_branch: bool, reverse: bool
) -> None:
    """GitLab's hosted SSH paths identify the same repo as HTTPS paths."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination, alias = (
        "https://gitlab.com/team/Repo.git",
        "git@gitlab.com:team/Repo.git",
    )
    if reverse:
        destination, alias = alias, destination
    _git(repo, "remote", "set-url", "origin", destination)
    _git(repo, "remote", "set-url", "backup", alias)
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    remote_sha = ZERO if new_branch else base
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {remote_sha}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("alias_name", ["HEAD", "alias", "nested/alias"])
@pytest.mark.parametrize("chained", [False, True])
def test_symbolic_custom_tracking_ref_cannot_hide_pushed_branch(
    tmp_path: Path, alias_name: str, chained: bool
) -> None:
    """Symbolic aliases of a stale destination tip cannot hide a deletion."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(
        repo,
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/*:refs/cache/*",
    )
    _git(repo, "update-ref", "refs/cache/master", base)
    _git(repo, "update-ref", "refs/cache/topic", head)
    target = "refs/cache/topic"
    if chained:
        _git(repo, "symbolic-ref", "refs/aliases/intermediate", target)
        target = "refs/aliases/intermediate"
    _git(repo, "symbolic-ref", f"refs/cache/{alias_name}", target)
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("namespace", ["refs/remotes/upstream", "refs/vendor"])
@pytest.mark.parametrize("chained", [False, True])
def test_other_remote_symbolic_ref_cannot_hide_destination_commit(
    tmp_path: Path, new_branch: bool, namespace: str, chained: bool
) -> None:
    """An upstream-named alias is not independent published upstream history."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "remote", "set-url", "upstream", str(tmp_path / "upstream.git"))
    _git(
        repo,
        "config",
        "--replace-all",
        "remote.upstream.fetch",
        f"+refs/heads/*:{namespace}/*",
    )
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    _git(repo, "update-ref", "refs/remotes/origin/topic", head)
    target = "refs/remotes/origin/topic"
    if chained:
        _git(repo, "symbolic-ref", "refs/aliases/intermediate", target)
        target = "refs/aliases/intermediate"
    _git(repo, "symbolic-ref", f"{namespace}/HEAD", target)
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("branch", ["topic&more", "nested/topic&more"])
@pytest.mark.parametrize("range_limit", ["0", "3"])
def test_ampersand_in_mapped_branch_cannot_hide_stale_tip(
    tmp_path: Path, branch: str, range_limit: str
) -> None:
    """Mapped destination refs with literal ampersands cannot hide stale history."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(
        repo,
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/*:refs/cache/cache-*",
    )
    _git(repo, "update-ref", "refs/cache/cache-master", base)
    _git(repo, "update-ref", f"refs/cache/cache-{branch}", head)
    # A harmless child ensures an ancestor, not just an equal tip, stays in the
    # scan. The bounded case covers all three commits without cached baselines.
    tip = _commit(repo, "harmless-child.txt")
    destination = _git(repo, "remote", "get-url", "origin")
    proc = _run_hook(
        repo,
        f"refs/heads/{branch} {tip} refs/heads/{branch} {ZERO}\n",
        "origin",
        destination,
        env={
            "MASS_DELETE_COMMIT_RANGE_LIMIT": range_limit,
            "MASS_DELETE_THRESHOLD": "1",
            "BASHOPTS": "patsub_replacement",
        },
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("bare", [False, True])
def test_implicit_git_suffix_is_same_destination(
    tmp_path: Path, new_branch: bool, reverse: bool, bare: bool
) -> None:
    """Git accepts a missing path when the repository exists at path.git."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = tmp_path / "destination.git"
    _git(repo, "init", "-q", *(["--bare"] if bare else []), str(destination))
    _git(destination, "fetch", str(repo), f"{base}:refs/heads/published")
    short_path = tmp_path / "destination"
    assert not short_path.exists()
    # Exercise Git's actual transport lookup, not just our normalization helper.
    assert _git(repo, "ls-remote", str(short_path)) == _git(
        repo, "ls-remote", str(destination)
    )
    urls = [str(destination), str(short_path)]
    if reverse:
        urls.reverse()
    _git(repo, "remote", "set-url", "origin", urls[0])
    _git(repo, "remote", "set-url", "backup", urls[1])
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        urls[0],
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_worktree_and_git_directory_are_same_destination(
    tmp_path: Path, new_branch: bool, reverse: bool
) -> None:
    """A local repository's worktree and .git paths cannot hide its stale tip."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = tmp_path / "destination"
    _git(repo, "init", "-q", str(destination))
    urls = [str(destination), str(destination / ".git")]
    if reverse:
        urls.reverse()
    _git(repo, "remote", "set-url", "origin", urls[0])
    _git(repo, "remote", "set-url", "backup", urls[1])
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        urls[0],
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("linked_path", ["worktree", "gitfile", "gitdir"])
def test_linked_worktrees_are_same_destination(
    tmp_path: Path, new_branch: bool, reverse: bool, linked_path: str
) -> None:
    """Shared branch refs must have one identity despite private Git directories."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    destination = tmp_path / "destination"
    _git(repo, "clone", "-q", str(repo), str(destination))
    linked = tmp_path / "linked"
    _git(destination, "worktree", "add", "-q", "--detach", str(linked))
    alias = linked
    if linked_path == "gitfile":
        alias = linked / ".git"
    elif linked_path == "gitdir":
        alias = Path(_git(linked, "rev-parse", "--absolute-git-dir"))
    urls = [str(destination), str(alias)]
    if reverse:
        urls.reverse()
    _git(repo, "remote", "set-url", "origin", urls[0])
    _git(repo, "remote", "set-url", "backup", urls[1])
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    _git(repo, "update-ref", "refs/remotes/backup/topic", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        urls[0],
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
def test_many_exclusions_use_bounded_revision_arguments(
    tmp_path: Path, new_branch: bool
) -> None:
    """Simulate a low exec argument budget without tens of thousands of refs."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "remote", "set-url", "upstream", str(tmp_path / "upstream.git"))
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "--stdin"],
        input="".join(
            f"create refs/remotes/upstream/branch-{i} {base}\n" for i in range(100)
        ),
        text=True,
        capture_output=True,
        check=True,
    )
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = rev-list ] && [ "$#" -gt 64 ]; then\n'
        '    echo "simulated exec argument limit" >&2\n'
        "    exit 126\n"
        "fi\n"
        'exec "$REAL_GIT" "$@"\n'
    )
    wrapper.chmod(0o755)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "origin",
        _git(repo, "remote", "get-url", "origin"),
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "REAL_GIT": real_git,
            "MASS_DELETE_COMMIT_RANGE_LIMIT": "0",
            "MASS_DELETE_THRESHOLD": "1",
        },
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("failure_phase", ["count", "commits"])
def test_revision_enumeration_failure_blocks_push(
    tmp_path: Path, failure_phase: str
) -> None:
    """A failed count or walk must not masquerade as a safe empty range."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = rev-list ]; then\n'
        '    if { [ "$FAILURE_PHASE" = count ] && [ "${2:-}" = --count ]; } ||\n'
        '       { [ "$FAILURE_PHASE" = commits ] && [ "${2:-}" != --count ]; }; then\n'
        '        echo "simulated revision failure" >&2\n'
        "        exit 128\n"
        "    fi\n"
        "fi\n"
        'exec "$REAL_GIT" "$@"\n'
    )
    wrapper.chmod(0o755)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {base}\n",
        "origin",
        _git(repo, "remote", "get-url", "origin"),
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "REAL_GIT": real_git,
            "FAILURE_PHASE": failure_phase,
            "MASS_DELETE_COMMIT_RANGE_LIMIT": "0",
            "MASS_DELETE_THRESHOLD": "1",
        },
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: cannot enumerate mass-delete scan" in proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("namespace", ["heads", "tags"])
@pytest.mark.parametrize("wildcard", [False, True])
def test_fetch_mapping_cannot_publish_local_branches_or_tags(
    tmp_path: Path, new_branch: bool, namespace: str, wildcard: bool
) -> None:
    """A mirror fetch mapping is not evidence a locally writable ref was fetched."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", f"refs/{namespace}/topic", head)
    spec = "+refs/*:refs/*" if wildcard else f"+refs/heads/topic:refs/{namespace}/topic"
    _git(repo, "config", "--replace-all", "remote.origin.fetch", spec)
    destination = _git(repo, "remote", "get-url", "mirror")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO if new_branch else base}\n",
        "mirror",
        destination,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


@pytest.mark.parametrize("namespace", ["heads", "tags"])
@pytest.mark.parametrize("wildcard", [False, True])
def test_destination_fetch_mapping_cannot_borrow_local_baseline(
    tmp_path: Path, namespace: str, wildcard: bool
) -> None:
    """The new-branch baseline must reject locally writable refs too."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", f"refs/{namespace}/local", head)
    spec = "+refs/*:refs/*" if wildcard else f"+refs/heads/main:refs/{namespace}/local"
    _git(repo, "config", "--replace-all", "remote.mirror.fetch", spec)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "mirror",
        _git(repo, "remote", "get-url", "mirror"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


def test_stale_other_destination_branch_is_not_new_branch_baseline(
    tmp_path: Path,
) -> None:
    """A stale destination branch at the pushed tip must not empty the new-branch scan.

    Scenario: origin/master already holds base B. A stale ``mirror/main`` still
    points at destructive commit D after that branch was reset remotely.
    Creating ``mirror/topic`` at D used to add ``mirror/main=D`` to
    ``_dest_other_excl``, producing ``D --not D`` and a silent pass. A destination
    tracking ref cannot prove freshness, so D itself stays in the scan.
    """
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    _git(repo, "update-ref", "refs/remotes/mirror/main", head)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "mirror",
        _git(repo, "remote", "get-url", "mirror"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, (
        "stale dest branch at the pushed tip must not empty the scan "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    assert "PUSH BLOCKED: commit" in proc.stderr, proc.stderr


def test_destination_ancestor_cannot_scope_new_branch_range(
    tmp_path: Path,
) -> None:
    """A cached ancestor is not freshness evidence; block the unscoped range."""
    repo, _base, head = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/mirror/main", _base)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {head} refs/heads/topic {ZERO}\n",
        "mirror",
        _git(repo, "remote", "get-url", "mirror"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert SKIP_MESSAGE not in proc.stderr, proc.stderr
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "PUSH BLOCKED: mass-delete scan range exceeds limit" in proc.stderr


@pytest.mark.parametrize(
    "tracking_ref", ["refs/remotes/mirror/main", "refs/cache/main"]
)
def test_stale_destination_ancestor_cannot_hide_deletion(
    tmp_path: Path, tracking_ref: str
) -> None:
    """B -> deletion D -> harmless C must scan D despite cached destination D."""
    repo, base, deletion = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    if tracking_ref.startswith("refs/cache/"):
        _git(repo, "config", "remote.mirror.fetch", "+refs/heads/*:refs/cache/*")
    _git(repo, "update-ref", tracking_ref, deletion)
    tip = _commit(repo, "harmless.txt")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "mirror",
        _git(repo, "remote", "get-url", "mirror"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "0", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 1, proc.stderr
    assert "PUSH BLOCKED: commit" in proc.stderr
    assert _git(repo, "rev-parse", "--short", deletion) in proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
@pytest.mark.parametrize("override", ["0", "1", "yes"])
def test_over_limit_requires_exact_deliberate_override(
    tmp_path: Path, new_branch: bool, override: str
) -> None:
    """Only the documented ALLOW_MASS_DELETE=1 bypass permits an over-limit push."""
    repo, base, head = _repo_with_mass_deletion(tmp_path)
    tip = _commit(repo, "harmless.txt")
    remote_sha = ZERO if new_branch else base
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {remote_sha}\n",
        "origin",
        _git(repo, "remote", "get-url", "origin"),
        env={
            "MASS_DELETE_COMMIT_RANGE_LIMIT": "1",
            "MASS_DELETE_THRESHOLD": "1",
            "ALLOW_MASS_DELETE": override,
        },
    )
    assert proc.returncode == (0 if override == "1" else 1), proc.stderr
    if override != "1":
        assert "PUSH BLOCKED: mass-delete scan range exceeds limit" in proc.stderr


@pytest.mark.parametrize("new_branch", [False, True])
def test_other_remote_still_scopes_fork_rebase_under_tight_limit(
    tmp_path: Path, new_branch: bool
) -> None:
    """Keep the original upstream-migration exemption for both push shapes."""
    repo, base, deletion = _repo_with_mass_deletion(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/master", deletion)
    tip = _commit(repo, "local.txt")
    remote_sha = ZERO if new_branch else base
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {remote_sha}\n",
        "mirror",
        _git(repo, "remote", "get-url", "mirror"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "PUSH BLOCKED" not in proc.stderr


@pytest.mark.parametrize(
    ("scenario", "expected_code", "diagnostic"),
    [
        ("safe", 0, ""),
        ("destructive", 1, "deletes 3 files"),
        ("override", 0, ""),
        ("over-limit", 1, "scan range exceeds limit"),
        ("other-remote", 0, ""),
    ],
)
def test_unfetched_advertised_old_sha_uses_conservative_scan(
    tmp_path: Path, scenario: str, expected_code: int, diagnostic: str
) -> None:
    """Pre-push advertises the server's old tip without downloading its object."""
    repo, _base, deletion = _repo_with_mass_deletion(tmp_path)
    if scenario == "safe":
        _git(repo, "checkout", "-q", "HEAD~1")
    tip = _commit(repo, "local.txt")
    server_root = tmp_path / "server"
    server_root.mkdir()
    server = _init(server_root)
    advertised = _commit(server, "server-only.txt")
    assert (
        subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", advertised], capture_output=True
        ).returncode
        != 0
    )
    _git(repo, "remote", "set-url", "mirror", str(server))
    if scenario == "other-remote":
        _git(repo, "update-ref", "refs/remotes/origin/master", deletion)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {advertised}\n",
        "mirror",
        str(server),
        env={
            "MASS_DELETE_THRESHOLD": "1",
            "MASS_DELETE_COMMIT_RANGE_LIMIT": (
                "1" if scenario in {"over-limit", "other-remote"} else "0"
            ),
            "ALLOW_MASS_DELETE": "1" if scenario == "override" else "0",
        },
    )
    assert proc.returncode == expected_code, proc.stderr
    assert "cannot enumerate mass-delete scan" not in proc.stderr, proc.stderr
    if diagnostic:
        assert diagnostic in proc.stderr, proc.stderr


def test_existing_branch_uses_advertised_old_sha_under_tight_limit(
    tmp_path: Path,
) -> None:
    """Git's live old SHA, unlike cached destination refs, still scopes the scan."""
    repo, _base, deletion = _repo_with_mass_deletion(tmp_path)
    tip = _commit(repo, "local.txt")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {deletion}\n",
        "origin",
        _git(repo, "remote", "get-url", "origin"),
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "1", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# Live default-branch baseline for new-branch pushes.
#
# A cached tracking ref cannot prove the server still has its history
# (gptme/gptme-contrib#1950), so a single-remote repo's first push of a new
# branch scanned the whole history and blocked. The hook now asks the push
# destination for its live master/main tips via ls-remote; only those, never a
# cached ref, may scope the new branch's range.
# ---------------------------------------------------------------------------

MASS_DELETE_BLOCKED = "deletes 3 files"
RANGE_BLOCKED = "PUSH BLOCKED: mass-delete scan range exceeds limit"


def _repo_with_live_server(tmp_path: Path, history: int = 5) -> tuple[Path, str, str]:
    """A single-remote clone whose bare origin's master holds ``history`` commits.

    Returns (repo, server_url, published_tip).
    """
    server = tmp_path / "server.git"
    subprocess.run(["git", "init", "-q", "--bare", str(server)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "remote", "add", "origin", str(server))
    for name in ("a.txt", "b.txt", "c.txt"):
        (repo / name).write_text("x\n")
    _git(repo, "add", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "seed")
    for i in range(history - 1):
        _commit(repo, f"hist{i}.txt")
    published = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "--no-verify", "-q", "origin", "master")
    return repo, str(server), published


def test_new_branch_on_live_tip_scans_only_new_commits(tmp_path: Path) -> None:
    """Five published commits + one new one fit a limit of 2 via the live tip."""
    repo, server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    tip = _commit(repo, "new.txt")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        server_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert RANGE_BLOCKED not in proc.stderr, proc.stderr
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_new_branch_deletion_on_live_tip_still_blocks(tmp_path: Path) -> None:
    """The live baseline narrows the scan; it does not skip the new commits."""
    repo, server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    _git(repo, "rm", "-q", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "delete everything")
    tip = _git(repo, "rev-parse", "HEAD")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        server_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert MASS_DELETE_BLOCKED in proc.stderr, proc.stderr
    assert proc.returncode == 1


def test_stale_cached_tracking_ref_is_not_trusted_over_live_tip(
    tmp_path: Path,
) -> None:
    """The server was reset behind the clone: only its live tip may scope the range.

    The cached ``origin/master`` still points past a deletion commit the server
    no longer has. Trusting the cache would hide that deletion; the live tip
    (the older published commit) keeps it in the scan.
    """
    repo, server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "rm", "-q", "a.txt", "b.txt", "c.txt")
    _git(repo, "commit", "--no-verify", "-qm", "delete everything")
    deletion = _git(repo, "rev-parse", "HEAD")
    # The clone believes origin/master already contains the deletion.
    _git(repo, "update-ref", "refs/remotes/origin/master", deletion)
    _git(repo, "checkout", "-q", "-b", "topic")
    tip = _commit(repo, "new.txt")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        server_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert MASS_DELETE_BLOCKED in proc.stderr, proc.stderr
    assert proc.returncode == 1


def test_ls_remote_failure_falls_back_to_range_block(tmp_path: Path) -> None:
    """An unreachable destination yields no baseline: over-limit still blocks."""
    repo, _server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    tip = _commit(repo, "new.txt")
    unreachable = str(tmp_path / "gone.git")
    _git(repo, "remote", "set-url", "origin", unreachable)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        unreachable,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert RANGE_BLOCKED in proc.stderr, proc.stderr
    assert "No live destination master/main tip" in proc.stderr
    assert proc.returncode == 1


def test_live_tip_missing_locally_falls_back_to_range_block(tmp_path: Path) -> None:
    """A server tip this clone never fetched proves nothing about local history."""
    repo, server_url, _published = _repo_with_live_server(tmp_path)
    # Someone else advances the server's master; this clone does not fetch it.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", server_url, str(other)], check=True)
    _git(other, "config", "user.email", "t@t")
    _git(other, "config", "user.name", "t")
    _commit(other, "elsewhere.txt")
    _git(other, "push", "--no-verify", "-q", "origin", "master")
    # Rewrite local history so no local commit is on the server any more.
    _git(repo, "checkout", "-q", "--orphan", "topic")
    for i in range(4):
        _commit(repo, f"orphan{i}.txt")
    tip = _git(repo, "rev-parse", "HEAD")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        server_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert RANGE_BLOCKED in proc.stderr, proc.stderr
    assert proc.returncode == 1


def _rebased_existing_branch(
    tmp_path: Path, *, delete: bool
) -> tuple[Path, str, str, str]:
    """A published topic branch, force-pushed after rebasing onto newer master.

    Returns (repo, server_url, old_topic_tip, new_topic_tip).
    """
    repo, server_url, _published = _repo_with_live_server(tmp_path, history=1)
    _git(repo, "checkout", "-q", "-b", "topic")
    old_tip = _commit(repo, "topic.txt")
    _git(repo, "push", "--no-verify", "-q", "origin", "topic")
    # Master moves on by five commits, published to the server.
    _git(repo, "checkout", "-q", "master")
    for i in range(5):
        _commit(repo, f"later{i}.txt")
    _git(repo, "push", "--no-verify", "-q", "origin", "master")
    _git(repo, "checkout", "-q", "topic")
    _git(repo, "rebase", "-q", "master")
    if delete:
        _git(repo, "rm", "-q", "a.txt", "b.txt", "c.txt")
        _git(repo, "commit", "--no-verify", "-qm", "delete everything")
    return repo, server_url, old_tip, _git(repo, "rev-parse", "HEAD")


def test_rebased_existing_branch_on_live_tip_scans_only_its_commits(
    tmp_path: Path,
) -> None:
    """A PR branch rebased onto master must not rescan master's published commits."""
    repo, server_url, old_tip, tip = _rebased_existing_branch(tmp_path, delete=False)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {old_tip}\n",
        "origin",
        server_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert RANGE_BLOCKED not in proc.stderr, proc.stderr
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_rebased_existing_branch_deletion_still_blocks(tmp_path: Path) -> None:
    """The live baseline narrows an existing branch's scan; it does not skip it."""
    repo, server_url, old_tip, tip = _rebased_existing_branch(tmp_path, delete=True)
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {old_tip}\n",
        "origin",
        server_url,
        env={"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"},
    )
    assert MASS_DELETE_BLOCKED in proc.stderr, proc.stderr
    assert proc.returncode == 1


def _fake_ssh(bin_dir: Path, name: str, log: Path) -> Path:
    """An ssh stand-in that records its argv and fails like an unreachable host."""
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / name
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{log}'\nexit 255\n")
    fake.chmod(0o755)
    return fake


@pytest.mark.parametrize(
    ("client", "source", "batch"),
    [
        ("ssh", "path", True),
        ("ssh", "env", True),
        ("ssh", "config", True),
        ("plink", "env", False),
    ],
    ids=["plain-ssh", "git-ssh-command", "core-sshcommand", "plink-untouched"],
)
def test_live_tip_lookup_never_prompts_over_ssh(
    tmp_path: Path, client: str, source: str, batch: bool
) -> None:
    """The ls-remote lookup must not prompt: OpenSSH reads /dev/tty, not stdin.

    gptme-contrib#3283 review: a key passphrase or host-key prompt could stall
    the hook. OpenSSH gets BatchMode and a connect timeout layered on the
    command git would use; other clients are left alone.
    """
    repo, _server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    tip = _commit(repo, "new.txt")
    bin_dir = tmp_path / "bin"
    log = tmp_path / "ssh-args.log"
    fake = _fake_ssh(bin_dir, client, log)
    url = "ssh://git@example.invalid/repo.git"
    env = {
        "MASS_DELETE_COMMIT_RANGE_LIMIT": "2",
        "MASS_DELETE_THRESHOLD": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        # A host /etc/gitconfig core.sshCommand would bypass the fake ssh.
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_SSH_COMMAND": "",
        "GIT_SSH": "",
        "GIT_SSH_VARIANT": "",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    }
    if source == "env":
        env["GIT_SSH_COMMAND"] = f"{fake} -o IdentitiesOnly=yes"
    elif source == "config":
        _git(repo, "config", "core.sshCommand", f"{fake} -o IdentitiesOnly=yes")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        url,
        env=env,
    )
    # The fake host is unreachable, so the scan falls back to the range block.
    assert RANGE_BLOCKED in proc.stderr, proc.stderr
    args = log.read_text().splitlines()
    assert ("BatchMode=yes" in args) is batch, args
    assert any(a.startswith("ConnectTimeout=") for a in args) is batch, args
    if source != "path":
        assert "IdentitiesOnly=yes" in args, args


@pytest.mark.parametrize(
    "source", ["env", "config"], ids=["git-ssh-command", "core-sshcommand"]
)
def test_live_tip_lookup_options_beat_conflicting_user_options(
    tmp_path: Path, source: str
) -> None:
    """OpenSSH keeps the first value of an option: ours must come first.

    gptme-contrib#3298 review: a configured `-o BatchMode=no` or a long
    `-o ConnectTimeout` after our appended options would win and re-enable the
    prompt or the hang.
    """
    repo, _server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    tip = _commit(repo, "new.txt")
    bin_dir = tmp_path / "bin"
    log = tmp_path / "ssh-args.log"
    fake = _fake_ssh(bin_dir, "ssh", log)
    user_opts = "-o BatchMode=no -o ConnectTimeout=999 -o ServerAliveInterval=999"
    env = {
        "MASS_DELETE_COMMIT_RANGE_LIMIT": "2",
        "MASS_DELETE_THRESHOLD": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        # A host /etc/gitconfig core.sshCommand would bypass the fake ssh.
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_SSH_COMMAND": "",
        "GIT_SSH": "",
        "GIT_SSH_VARIANT": "",
        "MASS_DELETE_LS_REMOTE_TIMEOUT": "7",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    }
    if source == "env":
        env["GIT_SSH_COMMAND"] = f"{fake} {user_opts}"
    else:
        _git(repo, "config", "core.sshCommand", f"{fake} {user_opts}")
    proc = _run_hook(
        repo,
        f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n",
        "origin",
        "ssh://git@example.invalid/repo.git",
        env=env,
    )
    assert RANGE_BLOCKED in proc.stderr, proc.stderr
    args = log.read_text().splitlines()
    for ours in ("BatchMode=yes", "ConnectTimeout=7", "ServerAliveInterval=7"):
        name = ours.split("=")[0]
        first = next(a for a in args if a.startswith(name + "="))
        assert first == ours, (name, args)


def test_live_tip_lookup_is_bounded_without_timeout(tmp_path: Path) -> None:
    """No timeout(1) (stock macOS): a watchdog still ends a hung lookup.

    gptme-contrib#3299 review: sshd answers keepalives, so they miss a hung upload-pack.
    """
    repo, _server_url, _published = _repo_with_live_server(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    tip = _commit(repo, "new.txt")
    bin_dir = tmp_path / "bin"  # the host PATH, minus timeout(1)
    bin_dir.mkdir()
    for directory in filter(os.path.isdir, os.environ["PATH"].split(os.pathsep)):
        for name in set(os.listdir(directory)) - {"timeout", "ssh"}:
            if not (bin_dir / name).is_symlink():
                (bin_dir / name).symlink_to(Path(directory) / name)
    (bin_dir / "ssh").write_text("#!/bin/sh\nexec sleep 40\n")
    (bin_dir / "ssh").chmod(0o755)
    env = {"MASS_DELETE_COMMIT_RANGE_LIMIT": "2", "MASS_DELETE_THRESHOLD": "1"}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    env |= {"PATH": str(bin_dir)}
    env |= {"GIT_SSH_COMMAND": "", "GIT_SSH": "", "MASS_DELETE_LS_REMOTE_TIMEOUT": "2"}
    started = time.monotonic()
    stdin = f"refs/heads/topic {tip} refs/heads/topic {ZERO}\n"
    url = "ssh://git@example.invalid/repo.git"
    proc = _run_hook(repo, stdin, "origin", url, env=env)
    assert time.monotonic() - started < 20, proc.stderr
    assert RANGE_BLOCKED in proc.stderr, proc.stderr
