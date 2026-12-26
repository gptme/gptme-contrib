"""The opt-in `pre-push.publicTextChecker` hook: a push to a public GitHub repo
feeds the pushed commit messages and added diff lines to the configured checker,
and a checker exit 2 blocks the push."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "dotfiles" / ".config" / "git" / "hooks" / "pre-push"
ZERO = "0" * 40
URL = "git@github.com:Some/Repo.git"


def _git_version() -> tuple[int, ...]:
    out = subprocess.run(
        ["git", "--version"], check=True, capture_output=True, text=True
    ).stdout
    # "git version 2.43.0" / "git version 2.39.3 (Apple Git-146)"
    parts = out.split()[2].split(".")
    return tuple(int(p) for p in parts[:2] if p.isdigit())


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "feature")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "core.hooksPath", "/dev/null")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "chore: base")
    return repo


def _commit(repo: Path, body: str, message: str) -> str:
    (repo / "f.txt").write_text(body)
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _checker(tmp_path: Path) -> Path:
    """Exits 2 when stdin contains BADWORD; records its argv and stdin."""
    script = tmp_path / "checker.sh"
    script.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" > "$CHECK_LOG"\n'
        'cat > "$CHECK_LOG.in"\n'
        'grep -q BADWORD "$CHECK_LOG.in" && exit 2\nexit 0\n'
    )
    script.chmod(0o755)
    return script


def _push(
    tmp_path: Path,
    repo: Path,
    sha: str,
    *,
    configure: bool = True,
    url: str = URL,
    upstream: str = "",
    remote_sha: str = ZERO,
    public_tips: dict[str, str] | None = None,
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=str(gitconfig),
        CHECK_LOG=str(tmp_path / "check.log"),
        BOB_SKIP_GLOBAL_PREPUSH="1",
        BOB_SKIP_PREPUSH_TESTS="1",
        # The worktree push guard would otherwise claim the fake branch in the
        # live coordination database.
        COORDINATION_DB=str(tmp_path / "coord.db"),
    )
    # Stub only the HTTP boundary; the real hook still selects and verifies
    # exclusions and runs its real git-log/checker path. No live GitHub calls.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HTTP_LOG"\n'
        'for arg do url="$arg"; done\n'
        'case "$url" in\n'
        "  https://api.github.com/repos/upstream/repo/git/ref/heads/master) "
        'sha="$PUBLIC_MASTER" ;;\n'
        "  https://api.github.com/repos/upstream/repo/git/ref/heads/main) "
        'sha="$PUBLIC_MAIN" ;;\n'
        "  *) exit 22 ;;\nesac\n"
        '[ -n "$sha" ] || exit 22\n'
        'printf \'{"object":{"type":"commit","sha":"%s"}}\\n\' "$sha"\n'
    )
    curl.chmod(0o755)
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        HTTP_LOG=str(tmp_path / "http.log"),
        PUBLIC_MASTER=(public_tips or {}).get("master", ""),
        PUBLIC_MAIN=(public_tips or {}).get("main", ""),
    )
    env.update(extra)
    if configure:
        subprocess.run(
            [
                "git",
                "config",
                "--file",
                str(gitconfig),
                "pre-push.publicTextChecker",
                str(_checker(tmp_path)),
            ],
            check=True,
        )
    if upstream:
        _git(
            repo,
            "config",
            "--file",
            str(gitconfig),
            "pre-push.publicUpstream",
            upstream,
        )
    return subprocess.run(
        [str(HOOK), "origin", url],
        cwd=repo,
        env=env,
        input=f"refs/heads/feature {sha} refs/heads/feature {remote_sha}\n",
        capture_output=True,
        text=True,
    )


def test_checker_exit_2_on_commit_message_blocks(tmp_path: Path):
    repo = _repo(tmp_path)
    sha = _commit(repo, "x\n", "fix: BADWORD in message")
    result = _push(tmp_path, repo, sha)
    assert result.returncode == 1, result.stderr
    assert "PUSH BLOCKED" in result.stderr
    assert (tmp_path / "check.log").read_text().strip() == "--repo Some/Repo"


def test_checker_sees_added_diff_lines(tmp_path: Path):
    repo = _repo(tmp_path)
    sha = _commit(repo, "BADWORD\n", "fix: clean message")
    assert _push(tmp_path, repo, sha).returncode == 1


def test_removed_and_context_lines_are_not_scanned(tmp_path: Path):
    repo = _repo(tmp_path)
    (repo / "f.txt").write_text("BADWORD\nkeep\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "f.txt").write_text("keep\nnew\n")
    _git(repo, "commit", "-q", "-am", "chore: drop it")
    sha = _git(repo, "rev-parse", "HEAD")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("")
    _git(
        repo,
        "config",
        "--file",
        str(gitconfig),
        "pre-push.publicTextChecker",
        str(_checker(tmp_path)),
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=str(gitconfig),
        CHECK_LOG=str(tmp_path / "check.log"),
        BOB_SKIP_GLOBAL_PREPUSH="1",
        BOB_SKIP_PREPUSH_TESTS="1",
        # The worktree push guard would otherwise claim the fake branch in the
        # live coordination database.
        COORDINATION_DB=str(tmp_path / "coord.db"),
    )
    result = subprocess.run(
        [str(HOOK), "origin", URL],
        cwd=repo,
        env=env,
        input=f"refs/heads/feature {sha} refs/heads/feature {base}\n",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    scanned = (tmp_path / "check.log.in").read_text()
    assert "new" in scanned and "BADWORD" not in scanned


@pytest.mark.skipif(
    _git_version() < (2, 36),
    reason="--diff-merges=remerge needs git >= 2.36; older git falls back to "
    "the plain patch, which omits conflict resolutions",
)
def test_merge_conflict_resolution_is_scanned(tmp_path: Path):
    """Both parents and every message are clean; only the conflict
    resolution adds BADWORD. `git log -p` alone omits merge diffs."""
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "other")
    _commit(repo, "theirs\n", "chore: theirs")
    _git(repo, "checkout", "-q", "feature")
    _commit(repo, "ours\n", "chore: ours")
    merge = subprocess.run(
        ["git", "merge", "-q", "other"], cwd=repo, capture_output=True, text=True
    )
    assert merge.returncode != 0  # conflict on f.txt
    (repo / "f.txt").write_text("ours\ntheirs\nBADWORD\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "--no-edit", "-m", "Merge branch 'other'")
    sha = _git(repo, "rev-parse", "HEAD")
    result = _push(tmp_path, repo, sha)
    assert result.returncode == 1, result.stderr
    assert "PUSH BLOCKED" in result.stderr


def test_new_branch_scans_commits_only_other_remotes_have(tmp_path: Path):
    """Commits on a different remote's tracking ref are not published to the
    destination, so they must still be scanned."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    bad = _commit(repo, "x\n", "fix: BADWORD")
    sha = _commit(repo, "y\n", "fix: fine")
    _git(repo, "update-ref", "refs/remotes/private/feature", bad)
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    assert _push(tmp_path, repo, sha).returncode == 1


def test_new_branch_skips_commits_the_destination_already_has(tmp_path: Path):
    repo = _repo(tmp_path)
    bad = _commit(repo, "x\n", "fix: BADWORD")
    sha = _commit(repo, "y\n", "fix: fine")
    _git(repo, "update-ref", "refs/remotes/origin/main", bad)
    assert _push(tmp_path, repo, sha).returncode == 0


def _merged_upstream(repo: Path, url: str) -> tuple[str, str]:
    """A branch on a fork that merges upstream's master, which has BADWORD.

    Returns the branch tip before the merge and the merge commit."""
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "theirs")
    (repo / "theirs.txt").write_text("BADWORD\n")
    _git(repo, "add", "theirs.txt")
    _git(repo, "commit", "-q", "-m", "feat: upstream work")
    _git(repo, "remote", "add", "up", url)
    _git(repo, "update-ref", "refs/remotes/up/master", "HEAD")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "reset", "-q", "--hard", base)
    tip = _commit(repo, "mine\n", "fix: my own work")
    _git(repo, "merge", "-q", "--no-edit", "refs/remotes/up/master")
    return tip, _git(repo, "rev-parse", "HEAD")


UPSTREAM = "git@github.com:Upstream/Repo.git"


@pytest.mark.parametrize("new_branch", [True, False])
def test_public_upstream_history_is_not_scanned(tmp_path: Path, new_branch: bool):
    repo = _repo(tmp_path)
    tip, sha = _merged_upstream(repo, UPSTREAM)
    remote_sha = ZERO if new_branch else tip
    assert _push(tmp_path, repo, sha, remote_sha=remote_sha).returncode == 1
    result = _push(
        tmp_path,
        repo,
        sha,
        remote_sha=remote_sha,
        upstream="upstream/repo",
        public_tips={"master": _git(repo, "rev-parse", "refs/remotes/up/master")},
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("new_branch", [True, False])
@pytest.mark.parametrize("branch", ["master", "main"])
def test_only_live_public_tip_is_excluded(
    tmp_path: Path, new_branch: bool, branch: str
):
    repo = _repo(tmp_path)
    published = _git(repo, "rev-parse", "HEAD")
    tip, sha = _merged_upstream(repo, UPSTREAM)
    # The local tracking ref contains unpublished text, although its configured
    # URL claims the globally approved public repository. The server does not.
    result = _push(
        tmp_path,
        repo,
        sha,
        upstream="Upstream/Repo",
        remote_sha=ZERO if new_branch else tip,
        public_tips={branch: published},
    )
    assert result.returncode == 1, result.stderr
    assert "BADWORD" in (tmp_path / "check.log.in").read_text()


def test_upstream_lookup_failure_does_not_skip_history(tmp_path: Path):
    repo = _repo(tmp_path)
    _, sha = _merged_upstream(repo, UPSTREAM)
    assert _push(tmp_path, repo, sha, upstream="Upstream/Repo").returncode == 1


def test_public_tip_need_not_have_a_local_tracking_ref(tmp_path: Path):
    repo = _repo(tmp_path)
    _, sha = _merged_upstream(repo, "https://example.com/not-trusted.git")
    published = _git(repo, "rev-parse", "refs/remotes/up/master")
    _git(repo, "update-ref", "-d", "refs/remotes/up/master")
    result = _push(
        tmp_path,
        repo,
        sha,
        upstream="Upstream/Repo",
        public_tips={"main": published},
    )
    assert result.returncode == 0, result.stderr
    assert (
        "https://api.github.com/repos/upstream/repo/git/ref/heads/main"
        in (tmp_path / "http.log").read_text()
    )


@pytest.mark.parametrize("override", ["replace", "graft"])
def test_public_exclusions_ignore_local_replacement_ancestry(
    tmp_path: Path, override: str
):
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    private = _commit(repo, "BADWORD\n", "fix: unpublished work")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    public = _git(repo, "commit-tree", tree, "-p", base, "-m", "public side branch")
    replacement = _git(repo, "commit-tree", tree, "-p", private, "-m", "local ancestry")
    if override == "replace":
        _git(repo, "replace", public, replacement)
    else:
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "grafts").write_text(f"{public} {private}\n")
    result = _push(
        tmp_path,
        repo,
        private,
        upstream="Upstream/Repo",
        public_tips={"master": public},
    )
    assert result.returncode == 1, result.stderr
    assert "BADWORD" in (tmp_path / "check.log.in").read_text()


def test_partial_clone_scans_promised_blob_contents(tmp_path: Path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = _repo(source_dir)
    sha = _commit(source, "BADWORD\n", "fix: clean message")
    blob = _git(source, "rev-parse", "HEAD:f.txt")
    _git(source, "config", "uploadpack.allowFilter", "true")
    repo = tmp_path / "repo"
    subprocess.run(
        [
            "git",
            "clone",
            "--no-checkout",
            "--filter=blob:none",
            source.as_uri(),
            str(repo),
        ],
        check=True,
        capture_output=True,
    )
    assert (
        subprocess.run(
            ["git", "cat-file", "-e", blob],
            cwd=repo,
            env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
            capture_output=True,
        ).returncode
        != 0
    )
    _git(repo, "branch", "--unset-upstream")
    _git(repo, "update-ref", "-d", "refs/remotes/origin/feature")
    _git(repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    result = _push(tmp_path, repo, sha, upstream="Upstream/Repo")
    assert result.returncode == 1, result.stderr
    assert "BADWORD" in (tmp_path / "check.log.in").read_text()


def test_api_parser_never_imports_repository_python(tmp_path: Path):
    repo = _repo(tmp_path)
    marker = tmp_path / "imported"
    (repo / "json.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "raise RuntimeError('repository module imported')\n"
    )
    _, sha = _merged_upstream(repo, UPSTREAM)
    public = _git(repo, "rev-parse", "refs/remotes/up/master")
    result = _push(
        tmp_path, repo, sha, upstream="Upstream/Repo", public_tips={"master": public}
    )
    assert not marker.exists(), result.stderr
    assert result.returncode == 0, result.stderr


def test_own_commits_on_top_of_public_upstream_are_scanned(tmp_path: Path):
    repo = _repo(tmp_path)
    _merged_upstream(repo, UPSTREAM)
    published = _git(repo, "rev-parse", "refs/remotes/up/master")
    sha = _commit(repo, "BADWORD\n", "fix: clean message")
    assert (
        _push(
            tmp_path,
            repo,
            sha,
            upstream="Upstream/Repo",
            public_tips={"master": published},
        ).returncode
        == 1
    )


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:Upstream/Repo-ghsa-1234.git",
        "git@github.com:Other/Upstream/Repo.git",
        "https://example.com/Upstream/Repo.git",
    ],
)
def test_only_the_named_repository_counts_as_public(tmp_path: Path, url: str):
    repo = _repo(tmp_path)
    _, sha = _merged_upstream(repo, url)
    assert _push(tmp_path, repo, sha, upstream="Upstream/Repo").returncode == 1


def test_other_branches_of_the_upstream_are_scanned(tmp_path: Path):
    repo = _repo(tmp_path)
    _, sha = _merged_upstream(repo, UPSTREAM)
    _git(repo, "update-ref", "refs/remotes/up/topic", "refs/remotes/up/master")
    _git(repo, "update-ref", "-d", "refs/remotes/up/master")
    assert _push(tmp_path, repo, sha, upstream="Upstream/Repo").returncode == 1


def test_clean_push_passes(tmp_path: Path):
    repo = _repo(tmp_path)
    sha = _commit(repo, "hello\n", "fix: fine")
    assert _push(tmp_path, repo, sha).returncode == 0


def test_unset_config_is_a_noop(tmp_path: Path):
    repo = _repo(tmp_path)
    sha = _commit(repo, "x\n", "fix: BADWORD")
    assert _push(tmp_path, repo, sha, configure=False).returncode == 0
    assert not (tmp_path / "check.log").exists()


def test_skip_env_bypasses(tmp_path: Path):
    repo = _repo(tmp_path)
    sha = _commit(repo, "x\n", "fix: BADWORD")
    assert _push(tmp_path, repo, sha, SKIP_PUBLIC_TEXT_CHECK="1").returncode == 0


def test_non_github_url_is_not_checked(tmp_path: Path):
    repo = _repo(tmp_path)
    sha = _commit(repo, "x\n", "fix: BADWORD")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("")
    _git(
        repo,
        "config",
        "--file",
        str(gitconfig),
        "pre-push.publicTextChecker",
        str(_checker(tmp_path)),
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=str(gitconfig),
        CHECK_LOG=str(tmp_path / "check.log"),
        BOB_SKIP_GLOBAL_PREPUSH="1",
        BOB_SKIP_PREPUSH_TESTS="1",
        # The worktree push guard would otherwise claim the fake branch in the
        # live coordination database.
        COORDINATION_DB=str(tmp_path / "coord.db"),
    )
    result = subprocess.run(
        [str(HOOK), "origin", "https://example.com/r.git"],
        cwd=repo,
        env=env,
        input=f"refs/heads/feature {sha} refs/heads/feature {ZERO}\n",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "check.log").exists()


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("git@github.com:Some/Repo.git", "Some/Repo"),
        ("https://github.com/Some/Repo.git", "Some/Repo"),
        ("https://GitHub.com/Some/Repo", "Some/Repo"),
        ("ssh://git@ssh.github.com:443/Some/Repo.git", "Some/Repo"),
        ("ssh://git@github.com:22/Some/Repo.git", "Some/Repo"),
        ("git@GITHUB.COM:Some/Repo.git", "Some/Repo"),
        ("https://user:tok@github.com/Some/Repo/", "Some/Repo"),
    ],
)
def test_remote_url_forms_resolve_to_owner_repo(tmp_path: Path, url: str, slug: str):
    repo = _repo(tmp_path)
    sha = _commit(repo, "x\n", "fix: BADWORD in message")
    result = _push(tmp_path, repo, sha, url=url)
    assert result.returncode == 1, result.stderr
    assert (tmp_path / "check.log").read_text().strip() == f"--repo {slug}"


@pytest.mark.parametrize(
    "url",
    [
        "git@gitlab.com:Some/Repo.git",
        "https://git.internal.example/vendor/mirror.github.com/repo.git",
        "ssh://git@git.internal.example/vendor/git@github.com:Some/Repo.git",
        "https://github.com.evil.example/Some/Repo.git",
        "https://github.com@evil.example/Some/Repo.git",
        "git@git.internal.example:vendor/git@github.com:Some/Repo.git",
        "/tmp/mirror.github.com:Some/Repo.git",
    ],
)
def test_non_github_remote_skips_checker(tmp_path: Path, url: str):
    repo = _repo(tmp_path)
    sha = _commit(repo, "x\n", "fix: BADWORD in message")
    result = _push(tmp_path, repo, sha, url=url)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "check.log").exists()


def test_color_config_does_not_hide_added_lines(tmp_path: Path):
    repo = _repo(tmp_path)
    _git(repo, "config", "color.ui", "always")
    sha = _commit(repo, "BADWORD\n", "fix: clean message")
    assert _push(tmp_path, repo, sha).returncode == 1


def test_textconv_cannot_hide_raw_added_lines(tmp_path: Path):
    repo = _repo(tmp_path)
    converter = tmp_path / "textconv.sh"
    marker = tmp_path / "textconv-ran"
    converter.write_text(f'#!/bin/sh\ntouch "{marker}"\nprintf "clean\\n"\n')
    converter.chmod(0o755)
    _git(repo, "config", "diff.hidden.textconv", str(converter))
    (repo / ".gitattributes").write_text("f.txt diff=hidden\n")
    _git(repo, "add", ".gitattributes")
    sha = _commit(repo, "BADWORD\n", "fix: clean message")
    # Prove this driver really runs under git log's default and hides the text.
    converted = _git(repo, "log", "-1", "--format=", "-p", "--", "f.txt")
    assert marker.exists() and "BADWORD" not in converted
    marker.unlink()
    result = _push(tmp_path, repo, sha)
    assert result.returncode == 1, result.stderr
    assert "BADWORD" in (tmp_path / "check.log.in").read_text()
    assert not marker.exists()
