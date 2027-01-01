#!/usr/bin/env python3
"""
Integration tests for git hooks.

Tests the hooks in dotfiles/.config/git/hooks/ to ensure they:
1. Properly handle stdin (git provides ref info via stdin)
2. Block pushes to master/main for non-allowed repos
3. Allow pushes to master for allowed repos (agent workspaces)
4. Pass worktree tracking validation

Run with: pytest tests/integration/test_git_hooks.py -v
Or: python tests/integration/test_git_hooks.py (standalone)

Requirements:
- Git installed
- Write access to /tmp for test repos
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

# Path to hooks (relative to gptme-contrib root)
HOOKS_DIR = (
    Path(__file__).parent.parent.parent / "dotfiles" / ".config" / "git" / "hooks"
)


def _clean_git_env() -> dict:
    """Return a copy of the environment with all GIT_* variables stripped.

    When tests run inside an autonomous session, GIT_DIR may point at the host
    repo's .git directory.  Any ``git config`` call that inherits that env will
    write into the *host* repo instead of the freshly-initialised test repo,
    silently leaking test identity into production git config.

    We strip *all* GIT_* variables (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE,
    GIT_OBJECT_DIRECTORY, GIT_ALTERNATE_OBJECT_DIRECTORIES, …) for maximum
    isolation — any inherited git-env var can cause subtle misdirection.
    """
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("GIT_"):
            del env[key]
    return env


@pytest.fixture
def temp_repo():
    """Create a temporary git repository for testing."""
    temp_dir = tempfile.mkdtemp(prefix="git_hook_test_")
    repo_path = Path(temp_dir) / "test-repo"
    repo_path.mkdir()

    clean_env = _clean_git_env()

    # Initialize git repo
    subprocess.run(
        ["git", "init"], cwd=repo_path, check=True, capture_output=True, env=clean_env
    )
    # Use --local so config writes stay inside the temp repo even if GIT_DIR
    # leaks in from an outer context.  The renamed identity makes any accidental
    # leak immediately obvious in ``git log`` output.
    subprocess.run(
        ["git", "config", "--local", "user.email", "test-automation@example.com"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )
    subprocess.run(
        ["git", "config", "--local", "user.name", "Test Automation"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )
    # Disable global hooks so the host machine's pre-commit setup doesn't
    # interfere with the test repo's commit operations.
    subprocess.run(
        ["git", "config", "--local", "core.hooksPath", "/dev/null"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )

    # Create initial commit (--no-verify to skip pre-commit hooks during test setup)
    (repo_path / "README.md").write_text("# Test Repo")
    subprocess.run(
        ["git", "add", "."],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "Initial commit"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )

    yield repo_path

    # Cleanup
    shutil.rmtree(temp_dir)


@pytest.fixture
def hook_env(temp_repo):
    """Set up environment for running hooks."""
    # Copy hooks to test repo
    hooks_target = temp_repo / ".git" / "hooks"
    hooks_target.mkdir(exist_ok=True)

    # Copy pre-push and its dependencies
    for hook_file in HOOKS_DIR.iterdir():
        if hook_file.is_file():
            dest = hooks_target / hook_file.name
            shutil.copy(hook_file, dest)
            dest.chmod(0o755)

    # Copy allowed-repos.conf if it exists
    allowed_conf = HOOKS_DIR.parent / "allowed-repos.conf"
    if allowed_conf.exists():
        shutil.copy(allowed_conf, hooks_target.parent / "allowed-repos.conf")

    return temp_repo


def run_pre_push_hook(
    repo_path: Path,
    remote_url: str = "https://github.com/test/repo",
    ref_info: str = "refs/heads/feature abc123 refs/heads/feature def456",
) -> subprocess.CompletedProcess:
    """Run the pre-push hook with given stdin (ref info)."""
    hook_path = repo_path / ".git" / "hooks" / "pre-push"

    if not hook_path.exists():
        pytest.skip("pre-push hook not found")

    clean_env = _clean_git_env()

    # Set up fake remote (ignore error if already added from a previous call)
    subprocess.run(
        ["git", "remote", "add", "origin", remote_url],
        cwd=repo_path,
        capture_output=True,
        env=clean_env,
    )

    # Run hook with stdin — env must be clean so the hook's own git calls
    # don't accidentally operate on the host repo via an inherited GIT_DIR.
    result = subprocess.run(
        [str(hook_path), "origin", remote_url],
        cwd=repo_path,
        input=ref_info,
        text=True,
        capture_output=True,
        env=clean_env,
    )

    return result


class TestPrePushStdinHandling:
    """Test that pre-push hook properly handles stdin."""

    def test_stdin_preserved_for_feature_branch(self, hook_env):
        """Stdin should be read and passed to worktree validation."""
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/test/repo",
            ref_info="refs/heads/feature abc123 refs/heads/feature def456",
        )
        # Feature branch push should succeed (not blocked)
        # Even if worktree validation warns, it shouldn't fail
        # Exit 0 = success, Exit 1 = blocked
        assert result.returncode == 0, f"Hook failed: {result.stderr}"

    def test_stdin_available_for_master_check(self, hook_env):
        """Stdin should be readable for master/main detection."""
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/test/repo",  # Non-allowed repo
            ref_info="refs/heads/feature abc123 refs/heads/master def456",
        )
        # Should be blocked (trying to push to master)
        assert result.returncode == 1
        assert "master" in result.stdout.lower() or "blocked" in result.stdout.lower()


class TestMasterMainProtection:
    """Test that pushes to master/main are blocked for non-allowed repos."""

    def test_blocks_push_to_master(self, hook_env):
        """Push to refs/heads/master should be blocked."""
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/random/repo",
            ref_info="refs/heads/feature abc123 refs/heads/master def456",
        )
        assert result.returncode == 1
        assert "blocked" in result.stdout.lower() or "error" in result.stdout.lower()

    def test_blocks_push_to_main(self, hook_env):
        """Push to refs/heads/main should be blocked."""
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/random/repo",
            ref_info="refs/heads/feature abc123 refs/heads/main def456",
        )
        assert result.returncode == 1
        assert "blocked" in result.stdout.lower() or "error" in result.stdout.lower()

    def test_empty_allowlist_still_blocks_master(self, hook_env):
        """A fresh install has an empty list; the hook must reach its own verdict."""
        (hook_env / ".git" / "allowed-repos.conf").write_text("ALLOWED_PATTERNS=()\n")
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/random/repo",
            ref_info="refs/heads/feature abc123 refs/heads/master def456",
        )
        assert result.returncode == 1
        assert "unbound variable" not in result.stderr
        assert "blocked" in result.stdout.lower() or "error" in result.stdout.lower()

    @pytest.mark.parametrize("hook", ["pre-commit", "pre-push"])
    def test_missing_allowlist_is_quiet_and_still_blocks_master(self, hook_env, hook):
        """allowed-repos.conf is optional: without it the hook must block master
        on its own verdict and print no shell error."""
        (hook_env / ".git" / "allowed-repos.conf").unlink(missing_ok=True)
        if hook == "pre-push":
            result = run_pre_push_hook(
                hook_env,
                remote_url="https://github.com/random/repo",
                ref_info="refs/heads/feature abc123 refs/heads/master def456",
            )
        else:
            env = _clean_git_env()
            env["ALLOW_GIT_IDENTITY"] = "1"
            for args in (
                ["git", "checkout", "-q", "-B", "master"],
                ["git", "remote", "add", "origin", "https://github.com/random/repo"],
            ):
                subprocess.run(
                    args, cwd=hook_env, check=True, capture_output=True, env=env
                )
            result = subprocess.run(
                [str(hook_env / ".git" / "hooks" / "pre-commit")],
                cwd=hook_env,
                capture_output=True,
                text=True,
                env=env,
            )
        assert result.returncode == 1, result.stdout + result.stderr
        assert "No such file or directory" not in result.stderr
        assert "master" in result.stdout.lower()

    @pytest.mark.parametrize("hook", ["pre-commit", "pre-push"])
    def test_allowlist_loop_accepts_an_empty_list_on_bash_3(self, hook):
        """macOS ships bash 3.2, where a bare "${A[@]}" on an empty array is an
        unbound variable under `set -u`. Newer bash accepts it, so running the
        hook here cannot catch a return to the bare form."""
        loops = [
            line
            for line in (HOOKS_DIR / hook).read_text().splitlines()
            if line.lstrip().startswith("for ") and "ALLOWED_PATTERNS[@]" in line
        ]
        assert loops
        assert all("${ALLOWED_PATTERNS[@]+" in line for line in loops)

    def test_conf_with_exit_cannot_disable_master_protection(self, hook_env):
        """A conf containing `exit 0` must not turn the pre-push guard off."""
        (hook_env / ".git" / "allowed-repos.conf").write_text(
            'ALLOWED_PATTERNS=(\n    "other/repo"\n)\nexit 0\n'
        )
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/random/repo",
            ref_info="refs/heads/feature abc123 refs/heads/master def456",
        )
        assert result.returncode == 1
        assert "blocked" in result.stdout.lower() or "error" in result.stdout.lower()

    def test_allows_push_to_feature_branch(self, hook_env):
        """Push to feature branches should be allowed."""
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/random/repo",
            ref_info="refs/heads/feature abc123 refs/heads/feature def456",
        )
        # Should succeed (exit 0)
        assert result.returncode == 0


class TestAllowedReposBypass:
    """Test that allowed repos can push to master."""

    def test_gptme_agent_template_allowed(self, hook_env):
        """gptme-agent-template should be allowed to push to master."""
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/gptme/gptme-agent-template",
            ref_info="refs/heads/feature abc123 refs/heads/master def456",
        )
        # Should succeed (allowed repo)
        assert result.returncode == 0

    def test_agent_workspace_auto_allowed(self, hook_env):
        """Repos with gptme.toml [agent] section should be auto-allowed."""
        # Create gptme.toml with [agent] section
        gptme_toml = hook_env / "gptme.toml"
        gptme_toml.write_text('[agent]\nname = "test-agent"\n')

        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/test/my-agent",
            ref_info="refs/heads/feature abc123 refs/heads/master def456",
        )
        # Should succeed (auto-detected agent workspace)
        assert result.returncode == 0


class TestWorktreeValidation:
    """Test worktree tracking validation integration."""

    def test_validation_script_receives_stdin(self, hook_env):
        """validate-worktree-tracking.sh should receive stdin from pre-push."""
        # This test verifies the stdin piping fix (PR #111)
        # The validation script needs stdin to detect new branch pushes
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/test/repo",
            ref_info="refs/heads/feature abc123 refs/heads/feature 0000000000000000000000000000000000000000",
        )
        # New branch (remote sha is zeros) should trigger validation
        # Even if it warns, it should not fail (exit 0)
        # The key is that it receives the stdin and processes it
        assert result.returncode == 0

    def test_detached_head_skips_validation(self, hook_env):
        """Detached HEAD (submodules, rebases) should skip worktree validation."""
        clean_env = _clean_git_env()

        # Detach HEAD by checking out a specific commit
        subprocess.run(
            ["git", "checkout", "--detach", "HEAD"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=clean_env,
        )

        # Push from detached HEAD should succeed (validation skipped)
        result = run_pre_push_hook(
            hook_env,
            remote_url="https://github.com/test/repo",
            ref_info=(
                "(delete) 0000000000000000000000000000000000000000"
                " refs/heads/old-branch abc123"
            ),
        )
        assert result.returncode == 0, f"Hook failed on detached HEAD: {result.stderr}"


def run_validate_worktree_tracking(
    repo_path: Path,
    ref_info: str,
) -> subprocess.CompletedProcess:
    """Invoke validate-worktree-tracking.sh directly with the given stdin.

    Calling the validator directly (rather than through pre-push) isolates the
    tracking rules from the master/main-protection and mass-delete stanzas, which
    would otherwise mask which check actually fired.
    """
    script = repo_path / ".git" / "hooks" / "validate-worktree-tracking.sh"
    if not script.exists():
        pytest.skip("validate-worktree-tracking.sh not found")

    # A remote must exist for `git branch --set-upstream-to=origin/...` in the
    # upstream tests; harmless for the rest. Ignore failure if already added.
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/test/repo"],
        cwd=repo_path,
        capture_output=True,
        env=_clean_git_env(),
    )

    return subprocess.run(
        ["bash", str(script), "origin", "https://github.com/test/repo"],
        cwd=repo_path,
        input=ref_info,
        text=True,
        capture_output=True,
        env=_clean_git_env(),
    )


def _checkout_branch(repo_path: Path, name: str) -> None:
    subprocess.run(
        ["git", "checkout", "-q", "-b", name],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=_clean_git_env(),
    )


class TestNoUpstreamTracking:
    """Rules applied when the current branch has no upstream.

    Regression coverage for the false block that hit every PR worker checking a
    PR out under a local name differing from the PR's remote branch (gptme#3468).
    The guard's real purpose is preventing a push from landing on master/main
    unintentionally, which is a property of the *destination* — git resolves
    refspecs before the hook runs, so the destination is always known here.
    """

    def test_allows_explicit_refspec_to_differently_named_feature_branch(
        self, hook_env
    ):
        """The #3468 shape: local `pr-3468` -> remote `fix-3440-server-e2e`.

        Destination is explicit and is not master/main, so it must be allowed.
        """
        _checkout_branch(hook_env, "pr-3468")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/pr-3468 abc123 refs/heads/fix-3440-server-e2e "
            "0000000000000000000000000000000000000000",
        )
        assert result.returncode == 0, (
            f"Explicit refspec to a feature branch was blocked: "
            f"{result.stdout}{result.stderr}"
        )
        # Must not be a silent downgrade — the allowed destination is named.
        assert "fix-3440-server-e2e" in result.stdout

    def test_blocks_push_to_master_with_no_upstream(self, hook_env):
        """No upstream + destination master is the real hazard — still blocked."""
        _checkout_branch(hook_env, "some-feature")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/some-feature abc123 refs/heads/master def456",
        )
        assert result.returncode == 1
        assert "master" in result.stdout.lower()

    def test_blocks_push_to_main_with_no_upstream(self, hook_env):
        """Same for `main`-default repos."""
        _checkout_branch(hook_env, "some-feature")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/some-feature abc123 refs/heads/main def456",
        )
        assert result.returncode == 1

    def test_allows_same_name_new_branch_push(self, hook_env):
        """The pre-existing allowance (same-named new branch) must keep working."""
        _checkout_branch(hook_env, "my-feature")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/my-feature abc123 refs/heads/my-feature "
            "0000000000000000000000000000000000000000",
        )
        assert result.returncode == 0

    def test_allows_branch_deletion(self, hook_env):
        """Deletions carry a zero local sha and touch nothing we protect."""
        _checkout_branch(hook_env, "my-feature")
        result = run_validate_worktree_tracking(
            hook_env,
            "(delete) 0000000000000000000000000000000000000000 "
            "refs/heads/old-branch abc123",
        )
        assert result.returncode == 0

    def test_allows_empty_stdin(self, hook_env):
        """An up-to-date push invokes the hook with nothing to validate."""
        _checkout_branch(hook_env, "my-feature")
        result = run_validate_worktree_tracking(hook_env, "")
        assert result.returncode == 0

    def test_allows_blank_line_stdin(self, hook_env):
        """A forwarded single empty line must not read as a real ref."""
        _checkout_branch(hook_env, "my-feature")
        result = run_validate_worktree_tracking(hook_env, "\n")
        assert result.returncode == 0

    def test_mixed_push_with_master_destination_is_blocked(self, hook_env):
        """A feature destination must not launder a master destination beside it."""
        _checkout_branch(hook_env, "pr-999")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/pr-999 abc123 refs/heads/some-feature def456\n"
            "refs/heads/pr-999 abc123 refs/heads/master def456",
        )
        assert result.returncode == 1


class TestUpstreamTracksDefaultBranch:
    """The `worktree add -b feat origin/master` trap: upstream IS origin/master."""

    def _set_upstream_to_master(self, repo_path: Path, branch: str) -> None:
        clean_env = _clean_git_env()
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/test/repo"],
            cwd=repo_path,
            capture_output=True,
            env=clean_env,
        )
        # Fabricate a remote-tracking ref so `@{u}` resolves without a network.
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True,
            env=clean_env,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/master", head],
            cwd=repo_path,
            check=True,
            capture_output=True,
            env=clean_env,
        )
        subprocess.run(
            ["git", "branch", "--set-upstream-to=origin/master", branch],
            cwd=repo_path,
            check=True,
            capture_output=True,
            env=clean_env,
        )

    def test_blocks_when_upstream_is_master_and_destination_is_master(self, hook_env):
        """The original hazard — must stay blocked."""
        _checkout_branch(hook_env, "trap-branch")
        self._set_upstream_to_master(hook_env, "trap-branch")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/trap-branch abc123 refs/heads/master def456",
        )
        assert result.returncode == 1
        assert "trap-branch" in result.stdout

    def test_allows_when_upstream_is_master_but_destination_is_feature(self, hook_env):
        """Explicit feature-branch push is safe even with a bad upstream."""
        _checkout_branch(hook_env, "trap-branch")
        self._set_upstream_to_master(hook_env, "trap-branch")
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/trap-branch abc123 refs/heads/trap-branch def456",
        )
        assert result.returncode == 0

    @pytest.mark.parametrize("checkout", ["master", "other", "--detach"])
    def test_blocks_pushed_branch_tracking_master_from_other_checkout(
        self, hook_env, checkout
    ):
        """gptme/gptme-contrib#3666: the check follows the pushed branch, not HEAD."""
        _checkout_branch(hook_env, "trap-branch")
        self._set_upstream_to_master(hook_env, "trap-branch")
        args = (
            ["git", "checkout", "--detach"]
            if checkout == "--detach"
            else ["git", "checkout", "-B", checkout]
        )
        subprocess.run(
            args, cwd=hook_env, check=True, capture_output=True, env=_clean_git_env()
        )
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/trap-branch abc123 refs/heads/master def456",
        )
        assert result.returncode == 1, result.stdout
        assert "Branch 'trap-branch' tracks 'origin/master'" in result.stdout

    def test_allows_master_checkout_pushing_tracked_branch_to_itself(self, hook_env):
        _checkout_branch(hook_env, "trap-branch")
        self._set_upstream_to_master(hook_env, "trap-branch")
        subprocess.run(
            ["git", "checkout", "-B", "master"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=_clean_git_env(),
        )
        result = run_validate_worktree_tracking(
            hook_env,
            "refs/heads/trap-branch abc123 refs/heads/trap-branch def456",
        )
        assert result.returncode == 0, result.stdout


class TestUpstreamOnFork:
    """A fork-PR branch tracks the fork; pushing it to origin misses the PR.

    gptme/gptme#4946: the branch tracked TimeToBuildBob/<branch>, a follow-up
    commit was pushed to origin instead, and the PR kept running CI on the old
    head while a stray branch appeared upstream.
    """

    FORK_URL = "git@github.com:Fork/repo.git"
    ORIGIN_URL = "https://github.com/test/repo"

    def _track_fork(self, repo_path: Path, branch: str) -> None:
        env = _clean_git_env()
        _checkout_branch(repo_path, branch)
        for name, url in (("origin", self.ORIGIN_URL), ("fork", self.FORK_URL)):
            subprocess.run(
                ["git", "remote", "add", name, url],
                cwd=repo_path,
                capture_output=True,
                env=env,
            )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-ref", f"refs/remotes/fork/{branch}", head],
            cwd=repo_path,
            check=True,
            capture_output=True,
            env=env,
        )
        subprocess.run(
            ["git", "branch", f"--set-upstream-to=fork/{branch}", branch],
            cwd=repo_path,
            check=True,
            capture_output=True,
            env=env,
        )

    def _run(self, repo_path: Path, remote: str, url: str, stdin: str, **env_extra):
        script = repo_path / ".git" / "hooks" / "validate-worktree-tracking.sh"
        if not script.exists():
            pytest.skip("validate-worktree-tracking.sh not found")
        return subprocess.run(
            ["bash", str(script), remote, url],
            cwd=repo_path,
            input=stdin,
            text=True,
            capture_output=True,
            env={**_clean_git_env(), **env_extra},
        )

    def test_blocks_tracked_branch_pushed_to_other_repo(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "origin",
            self.ORIGIN_URL,
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == 1
        assert "git push fork feat-x" in result.stdout

    @pytest.mark.parametrize("branch", ["foo.bar", "v1.0", "release/v1.0"])
    def test_dotted_branch_tracking_is_checked(self, hook_env, branch):
        self._track_fork(hook_env, branch)
        remote = subprocess.run(
            ["git", "config", "--get", f"branch.{branch}.remote"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            text=True,
            env=_clean_git_env(),
        )
        assert remote.stdout.strip() == "fork"
        for destination, expected in ((self.ORIGIN_URL, 1), (self.FORK_URL, 0)):
            result = self._run(
                hook_env,
                "destination",
                destination,
                f"refs/heads/{branch} abc123 refs/heads/{branch} 0000",
            )
            assert result.returncode == expected, result.stdout + result.stderr

    @pytest.mark.parametrize("upstream_is_alias", [False, True])
    def test_allows_github_scp_ssh_endpoint_alias(self, hook_env, upstream_is_alias):
        self._track_fork(hook_env, "feat-x")
        alias = "git@SSH.GITHUB.COM:Fork/repo.git"
        if upstream_is_alias:
            subprocess.run(
                ["git", "remote", "set-url", "fork", alias],
                cwd=hook_env,
                check=True,
                capture_output=True,
                env=_clean_git_env(),
            )
        result = self._run(
            hook_env,
            "alias",
            self.FORK_URL if upstream_is_alias else alias,
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_allows_push_to_tracked_fork_without_origin_warning(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "fork",
            # Same repository spelled as https: slugs must still match.
            "https://github.com/fork/repo",
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == 0, result.stdout
        assert "origin/feat-x" not in result.stdout

    def test_allows_other_branch_name_to_other_repo(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "origin",
            self.ORIGIN_URL,
            "refs/heads/feat-x abc123 refs/heads/feat-x-copy 0000",
        )
        assert result.returncode == 0

    @pytest.mark.parametrize("checkout", ["master", "other", "--detach"])
    def test_checks_pushed_branch_not_checkout(self, hook_env, checkout):
        self._track_fork(hook_env, "feat-x")
        args = (
            ["git", "checkout", "--detach"]
            if checkout == "--detach"
            else ["git", "checkout", "-B", checkout]
        )
        subprocess.run(
            args, cwd=hook_env, check=True, capture_output=True, env=_clean_git_env()
        )
        result = self._run(
            hook_env,
            "origin",
            self.ORIGIN_URL,
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == 1, result.stdout
        assert "Branch 'feat-x'" in result.stdout

    def test_mixed_deletion_does_not_use_checkout_tracking(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "origin",
            self.ORIGIN_URL,
            "(delete) " + "0" * 40 + " refs/heads/feat-x abc123\n"
            "refs/heads/other abc123 refs/heads/other 0000\n",
        )
        assert result.returncode == 0, result.stdout

    @pytest.mark.parametrize(
        "url",
        [
            "ssh://git@github.com:22/fork/repo.git",
            "ssh://git@ssh.github.com:443/fork/repo.git",
            "https://github.com/fork/repo.git/",
        ],
    )
    def test_allows_port_and_trailing_slash_aliases(self, hook_env, url):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "alias",
            url,
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == 0, result.stdout

    def test_blocks_same_path_on_another_host(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "other-host",
            "https://gitlab.com/fork/repo.git",
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == 1, result.stdout

    @pytest.mark.parametrize(
        ("destination", "expected"),
        [
            ("https://GIT.EXAMPLE/Group/Repo.git", 0),
            ("ssh://git@git.example:22/Group/Repo.git", 0),
            ("git@git.example:Group/Repo.git", 0),
            ("https://git.example/group/repo.git", 1),
            ("ssh://git@git.example/Group/repo.git", 1),
            ("git@git.example:group/Repo.git", 1),
            ("ssh://git@git.example:2222/Group/Repo.git", 1),
        ],
    )
    def test_preserves_non_github_path_and_port_identity(
        self, hook_env, destination, expected
    ):
        self._track_fork(hook_env, "feat-x")
        subprocess.run(
            ["git", "remote", "set-url", "fork", "https://git.example/Group/Repo.git"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=_clean_git_env(),
        )
        result = self._run(
            hook_env,
            "alias",
            destination,
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        assert result.returncode == expected, result.stdout + result.stderr

    def test_advice_names_tracked_destination(self, hook_env):
        self._track_fork(hook_env, "pr-local")
        subprocess.run(
            ["git", "config", "branch.pr-local.merge", "refs/heads/pr-head"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=_clean_git_env(),
        )
        result = self._run(
            hook_env,
            "origin",
            self.ORIGIN_URL,
            "refs/heads/pr-local abc123 refs/heads/pr-head 0000",
        )
        assert result.returncode == 1, result.stdout
        assert "git push fork pr-local:refs/heads/pr-head" in result.stdout

    def test_blocks_when_tracked_remote_cannot_be_resolved(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        # Keep branch tracking intact while removing the remote it names.
        subprocess.run(
            ["git", "config", "--remove-section", "remote.fork"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=_clean_git_env(),
        )
        for override, expected in (({}, 1), ({"GIT_ALLOW_PUSH_OFF_UPSTREAM": "1"}, 0)):
            result = self._run(
                hook_env,
                "origin",
                self.ORIGIN_URL,
                "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
                **override,
            )
            assert result.returncode == expected, result.stdout + result.stderr
            if not override:
                assert "Cannot resolve push URL" in result.stdout
                assert "fork" in result.stdout
                assert "GIT_ALLOW_PUSH_OFF_UPSTREAM=1" in result.stdout

    def test_override_env_allows_off_upstream_push(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        result = self._run(
            hook_env,
            "origin",
            self.ORIGIN_URL,
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
            GIT_ALLOW_PUSH_OFF_UPSTREAM="1",
        )
        assert result.returncode == 0

    def test_allows_every_push_url_of_tracked_remote(self, hook_env):
        # git runs pre-push once per push URL; a mirror URL must not be refused.
        self._track_fork(hook_env, "feat-x")
        mirror = "git@gitlab.com:fork/mirror.git"
        for url in (self.FORK_URL, mirror):
            subprocess.run(
                ["git", "remote", "set-url", "--add", "--push", "fork", url],
                cwd=hook_env,
                check=True,
                capture_output=True,
                env=_clean_git_env(),
            )
        stdin = "refs/heads/feat-x abc123 refs/heads/feat-x 0000"
        for url in (self.FORK_URL, mirror):
            result = self._run(hook_env, "fork", url, stdin)
            assert result.returncode == 0, result.stdout + result.stderr
        result = self._run(hook_env, "origin", self.ORIGIN_URL, stdin)
        assert result.returncode == 1, result.stdout

    def test_error_does_not_echo_credentialed_urls(self, hook_env):
        self._track_fork(hook_env, "feat-x")
        token = "ghp_notarealtoken_leakcheck_1234567890"
        subprocess.run(
            [
                "git",
                "remote",
                "set-url",
                "--push",
                "fork",
                f"https://user:{token}@github.com/Fork/repo.git",
            ],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=_clean_git_env(),
        )
        result = self._run(
            hook_env,
            "origin",
            f"https://x-access-token:{token}@github.com/test/repo.git",
            "refs/heads/feat-x abc123 refs/heads/feat-x 0000",
        )
        combined = result.stdout + result.stderr
        assert result.returncode == 1, combined
        assert token not in combined
        assert f"user:{token}" not in combined
        assert "github.com/fork/repo" in combined.lower()
        assert "github.com/test/repo" in combined.lower()


def test_hooks_exist():
    """Verify that required hook files exist."""
    assert HOOKS_DIR.exists(), f"Hooks directory not found: {HOOKS_DIR}"
    assert (HOOKS_DIR / "pre-push").exists(), "pre-push hook not found"
    assert (
        HOOKS_DIR / "validate-worktree-tracking.sh"
    ).exists(), "validate-worktree-tracking.sh not found"
    assert (HOOKS_DIR / "pre-commit").exists(), "pre-commit hook not found"


def _install_symlinked_hooks(repo_path: Path) -> Path:
    """Mimic install.sh: make .git/hooks a symlink to the shared hooks dir."""
    hooks_dir = repo_path / ".git" / "hooks"
    if hooks_dir.is_symlink() or hooks_dir.exists():
        shutil.rmtree(hooks_dir)
    hooks_dir.symlink_to(HOOKS_DIR)
    return hooks_dir


def run_pre_commit_hook(repo_path: Path, email: str) -> subprocess.CompletedProcess:
    """Stage a change and invoke the pre-commit hook directly with a given
    committing identity. Runs the hook script directly (the fixture disables
    core.hooksPath) so we exercise the hook logic, not git's dispatch."""
    hook_path = repo_path / ".git" / "hooks" / "pre-commit"
    if not hook_path.exists():
        pytest.skip("pre-commit hook not found")

    clean_env = _clean_git_env()
    # Put the repo on a feature branch so the master-commit guard is not the
    # thing that aborts (we want to isolate the identity check).
    subprocess.run(
        ["git", "checkout", "-q", "-b", "feature-identity-test"],
        cwd=repo_path,
        capture_output=True,
        env=clean_env,
    )
    subprocess.run(
        ["git", "config", "--local", "user.email", email],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )
    # Without a real remote, a repo in the temp folder is a throwaway one.
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/test/repo"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )
    (repo_path / "change.txt").write_text("content")
    subprocess.run(
        ["git", "add", "change.txt"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        env=clean_env,
    )
    return subprocess.run(
        ["bash", str(hook_path)],
        cwd=repo_path,
        capture_output=True,
        text=True,
        env=clean_env,
    )


class TestGitIdentityValidation:
    """Part 0.5 of the pre-commit hook: block non-allowlisted commit identities."""

    def test_disallowed_email_is_blocked(self, hook_env):
        """A typo-blend / wrong identity (the historical corruption) must abort."""
        result = run_pre_commit_hook(hook_env, "timetolearnbob@gmail.com")
        assert result.returncode != 0
        assert "NOT an allowed identity" in (result.stdout + result.stderr)

    def test_allowed_email_passes_identity_check(self, hook_env):
        """A canonical Bob identity must NOT trip the identity guard."""
        result = run_pre_commit_hook(hook_env, "bob@superuserlabs.org")
        # The hook may exit non-zero for unrelated later parts (e.g. no prek),
        # but the identity guard specifically must not fire.
        assert "NOT an allowed identity" not in (result.stdout + result.stderr)
        assert "user.email is not set" not in (result.stdout + result.stderr)

    def test_allowed_identities_conf_allows_a_forked_identity(self, hook_env):
        """install.sh writes this file; without it a fork cannot commit at all."""
        (hook_env / ".git" / "allowed-identities.conf").write_text(
            'IDENTITY_ALLOWLIST=(\n    "agent@example.com"\n)\n'
        )
        result = run_pre_commit_hook(hook_env, "agent@example.com")
        assert "NOT an allowed identity" not in (result.stdout + result.stderr)

    def test_allowed_identities_conf_replaces_builtin_defaults(self, hook_env):
        """The conf overrides rather than extends: built-in defaults no longer pass."""
        (hook_env / ".git" / "allowed-identities.conf").write_text(
            'IDENTITY_ALLOWLIST=(\n    "agent@example.com"\n)\n'
        )
        result = run_pre_commit_hook(hook_env, "bob@superuserlabs.org")
        assert result.returncode != 0
        assert "NOT an allowed identity" in (result.stdout + result.stderr)

    def test_refusal_hint_names_the_agents_own_identity(self, hook_env):
        """The error text must not tell a non-Bob agent to adopt Bob's address."""
        (hook_env / ".git" / "allowed-identities.conf").write_text(
            'IDENTITY_ALLOWLIST=(\n    "agent@example.com"\n)\n'
        )
        result = run_pre_commit_hook(hook_env, "someone-else@example.com")
        output = result.stdout + result.stderr
        assert result.returncode != 0
        assert "agent@example.com" in output
        assert "bob@superuserlabs.org" not in output

    def test_unparsable_conf_fails_closed(self, hook_env):
        """A broken override must not silently fall back to the built-ins."""
        (hook_env / ".git" / "allowed-identities.conf").write_text(
            'IDENTITY_ALLOWLIST=(\n    "unterminated\n'
        )
        result = run_pre_commit_hook(hook_env, "bob@superuserlabs.org")
        assert result.returncode != 0
        assert "could not be sourced" in (result.stdout + result.stderr)

    def test_conf_with_exit_cannot_switch_the_hook_off(self, hook_env):
        """A conf containing `exit 0` must not make the whole hook exit 0.

        The conf is sourced into the hook's own shell, so an `exit` there used
        to skip the identity guard, the master guard and everything else, while
        git saw a successful pre-commit. It must fail closed instead.
        """
        (hook_env / ".git" / "allowed-identities.conf").write_text(
            'IDENTITY_ALLOWLIST=(\n    "other@example.com"\n)\nexit 0\n'
        )
        result = run_pre_commit_hook(hook_env, "agent@example.com")
        assert result.returncode != 0
        assert "could not be sourced" in (result.stdout + result.stderr)

    def test_conf_is_found_through_an_installed_hooks_symlink(self, temp_repo):
        """install.sh symlinks the hooks dir into the shared checkout.

        "$HOOK_DIR/.." is then resolved by the kernel against the link target,
        so a conf written next to the *installed* hooks dir was unreachable and
        every installed agent fell back to the built-in defaults.
        """
        _install_symlinked_hooks(temp_repo)
        (temp_repo / ".git" / "allowed-identities.conf").write_text(
            'IDENTITY_ALLOWLIST=(\n    "agent@example.com"\n)\n'
        )
        result = run_pre_commit_hook(temp_repo, "agent@example.com")
        assert "NOT an allowed identity" not in (result.stdout + result.stderr)

    def test_allowed_repos_conf_is_found_through_a_hooks_symlink(self, temp_repo):
        """Same resolution for allowed-repos.conf: the agent's own allowlist
        must win over the shared checkout's template copy, in both directions."""
        clean_env = _clean_git_env()
        # The identity guard must not be what decides this test.
        clean_env["ALLOW_GIT_IDENTITY"] = "1"
        for args in (
            ["git", "checkout", "-q", "-B", "master"],
            [
                "git",
                "remote",
                "add",
                "origin",
                "https://github.com/example/agent-repo.git",
            ],
        ):
            subprocess.run(
                args, cwd=temp_repo, check=True, capture_output=True, env=clean_env
            )
        hooks_dir = _install_symlinked_hooks(temp_repo)
        (temp_repo / ".git" / "allowed-repos.conf").write_text(
            'ALLOWED_PATTERNS=(\n    "example/agent-repo"\n)\n'
        )
        (temp_repo / "x.txt").write_text("x")
        subprocess.run(
            ["git", "add", "x.txt"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            env=clean_env,
        )

        def run_hook() -> str:
            result = subprocess.run(
                ["bash", str(hooks_dir / "pre-commit")],
                cwd=temp_repo,
                capture_output=True,
                text=True,
                env=clean_env,
            )
            return result.stdout + result.stderr

        assert "Cannot commit directly" not in run_hook()

        # A repo the agent's conf does NOT list is still blocked — proving the
        # conf was read from the installed dir, not the shared template copy.
        subprocess.run(
            ["git", "remote", "set-url", "origin", "https://github.com/other/repo.git"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            env=clean_env,
        )
        assert "Cannot commit directly" in run_hook()

    def test_bypass_env_skips_identity_check(self, hook_env):
        """ALLOW_GIT_IDENTITY=1 skips the guard for deliberate exceptions."""
        hook_path = hook_env / ".git" / "hooks" / "pre-commit"
        clean_env = _clean_git_env()
        clean_env["ALLOW_GIT_IDENTITY"] = "1"
        subprocess.run(
            ["git", "checkout", "-q", "-b", "feature-bypass-test"],
            cwd=hook_env,
            capture_output=True,
            env=clean_env,
        )
        subprocess.run(
            ["git", "config", "--local", "user.email", "timetolearnbob@gmail.com"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=clean_env,
        )
        (hook_env / "b.txt").write_text("x")
        subprocess.run(
            ["git", "add", "b.txt"],
            cwd=hook_env,
            check=True,
            capture_output=True,
            env=clean_env,
        )
        result = subprocess.run(
            ["bash", str(hook_path)],
            cwd=hook_env,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        assert "NOT an allowed identity" not in (result.stdout + result.stderr)


if __name__ == "__main__":
    # Allow running as standalone script
    pytest.main([__file__, "-v"])


def test_hooks_avoid_bash4_case_modification():
    """macOS ships bash 3.2, which fails ``${var,,}``/``${var^^}`` at runtime
    with "bad substitution" (``bash -n`` does not catch it)."""
    import re

    pattern = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(,,?|\^\^?)\}")
    offenders = [
        f"{hook.name}:{lineno}"
        for hook in sorted(HOOKS_DIR.iterdir())
        if hook.is_file()
        for lineno, line in enumerate(hook.read_text().splitlines(), 1)
        if not line.lstrip().startswith("#") and pattern.search(line)
    ]
    assert offenders == []
