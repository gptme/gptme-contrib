"""Verify the installed hook with synthetic histories and local Git remotes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "dotfiles/.config/git/hooks"
ALLOWED = "git@code.example.org:team/private.git"
UNLISTED = "https://code.example.org/team/public.git"
ROOT_KEY = "push.protectedHistoryRoot"
URL_KEY = "push.protectedHistoryAllowedUrl"
ZERO = "0" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in _git(tmp_path, "rev-parse", "--local-env-vars").splitlines():
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha1")
    hooks = tmp_path / "hooks"
    shutil.copytree(HOOKS, hooks)
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.name", "Fixture")
    _git(work, "config", "user.email", "fixture@example.org")
    _git(work, "commit", "--allow-empty", "-qm", "root")
    root = _git(work, "rev-parse", "HEAD")
    _git(work, "commit", "--allow-empty", "-qm", "tip")
    _git(work, "config", "--global", "--add", ROOT_KEY, root)
    _git(work, "config", "--global", "--add", URL_KEY, ALLOWED)
    _git(work, "config", "core.hooksPath", str(hooks))
    return work


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    ).stdout.strip()


def _push_line(oid: str, ref: str = "refs/heads/topic") -> str:
    return f"{ref} {oid} {ref} {ZERO}\n"


def _run_hook(
    repo: Path,
    stdin: str,
    destination: str = UNLISTED,
    remote: str = "public",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(repo.parent / "hooks/pre-push"), remote, destination],
        cwd=repo,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_refused_for_actual_pushurl(repo: Path) -> None:
    # The name and fetch URL look allowed, but Git supplies the pushurl.
    _git(repo, "remote", "add", "origin", ALLOWED)
    _git(repo, "remote", "set-url", "--push", "origin", UNLISTED)
    url = _git(repo, "remote", "get-url", "--push", "origin")
    result = _run_hook(repo, _push_line(_git(repo, "rev-parse", "HEAD")), url, "origin")
    assert result.returncode == 1
    assert "refs/heads/topic carries protected history" in result.stderr
    assert UNLISTED in result.stderr


def test_explicit_urls_and_exact_allowlist(repo: Path) -> None:
    line = _push_line(_git(repo, "rev-parse", "HEAD"))
    result = _run_hook(repo, line, ALLOWED, ALLOWED)
    assert result.returncode == 0, result.stderr

    https_url = "https://code.example.org/team/private.git"
    refused = _run_hook(repo, line, https_url, https_url)
    assert refused.returncode == 1
    _git(repo, "config", "--global", "--add", URL_KEY, https_url)
    result = _run_hook(repo, line, https_url, https_url)
    assert result.returncode == 0, result.stderr


def test_unrelated_history_in_same_object_store_can_push(repo: Path) -> None:
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    unrelated = _git(repo, "commit-tree", tree, "-m", "unrelated root")
    result = _run_hook(repo, _push_line(unrelated))
    assert result.returncode == 0, result.stderr

    _git(repo, "tag", "-am", "release", "release")
    tag = _git(repo, "rev-parse", "refs/tags/release")
    mixed = _push_line(unrelated) + _push_line(tag, "refs/tags/release")
    refused = _run_hook(repo, mixed)
    assert refused.returncode == 1
    assert "refs/tags/release carries protected history" in refused.stderr


def test_missing_root_in_complete_repository_can_push(repo: Path) -> None:
    _git(repo, "config", "--global", "--replace-all", ROOT_KEY, "f" * 40)
    result = _run_hook(repo, _push_line(_git(repo, "rev-parse", "HEAD")))
    assert result.returncode == 0, result.stderr


def test_tags_without_commit_targets_can_push(repo: Path) -> None:
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    _git(repo, "tag", "lightweight-tree", tree)
    _git(repo, "tag", "-am", "release tree", "annotated-tree", tree)
    lines = "".join(
        _push_line(_git(repo, "rev-parse", ref), ref)
        for ref in ("refs/tags/lightweight-tree", "refs/tags/annotated-tree")
    )
    result = _run_hook(repo, lines)
    assert result.returncode == 0, result.stderr


def test_unconfigured_hook_leaves_pushes_alone(repo: Path) -> None:
    _git(repo, "config", "--global", "--unset-all", ROOT_KEY)
    result = _run_hook(repo, _push_line(_git(repo, "rev-parse", "HEAD")))
    assert result.returncode == 0, result.stderr


def test_shallow_history_blocks_push_except_to_allowed_url(repo: Path) -> None:
    shallow = repo.parent / "shallow"
    _git(repo, "clone", "-q", "--depth=1", "--no-local", str(repo), str(shallow))
    assert _git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    line = _push_line(_git(shallow, "rev-parse", "HEAD"))
    refused = _run_hook(shallow, line)
    assert refused.returncode == 1
    assert "cannot verify protected history" in refused.stderr
    assert "shallow clone" in refused.stderr

    allowed = _run_hook(shallow, line, ALLOWED)
    assert allowed.returncode == 0, allowed.stderr
    deleted = _run_hook(shallow, f"(delete) {ZERO} refs/heads/topic {'a' * 40}\n")
    assert deleted.returncode == 0, deleted.stderr


def test_ancestry_error_refuses(repo: Path) -> None:
    refused = _run_hook(repo, _push_line("f" * 40))
    assert refused.returncode == 1
    assert "could not check protected history" in refused.stderr


def test_local_graft_cannot_hide_protected_history(repo: Path) -> None:
    tip = _git(repo, "rev-parse", "HEAD")
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/grafts").write_text(f"{tip}\n")  # tip without parents
    result = _run_hook(repo, _push_line(tip))
    assert result.returncode == 1
    assert "carries protected history" in result.stderr


def test_malformed_root_refuses(repo: Path) -> None:
    _git(repo, "config", "--global", "--replace-all", ROOT_KEY, "bad-root")
    refused = _run_hook(repo, _push_line(_git(repo, "rev-parse", "HEAD")))
    assert refused.returncode == 1
    assert "requires a full lowercase commit ID" in refused.stderr


def test_real_local_push_obeys_policy(repo: Path) -> None:
    remote = repo.parent / "receive.git"
    _git(repo, "init", "-q", "--bare", str(remote))
    refspec = "HEAD:refs/heads/topic"
    refused = subprocess.run(
        ["git", "-C", str(repo), "push", str(remote), refspec],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert refused.returncode == 1
    assert "carries protected history" in refused.stderr
    assert _git(remote, "for-each-ref") == ""

    _git(repo, "config", "--global", "--add", URL_KEY, str(remote))
    _git(repo, "push", str(remote), refspec)
    assert _git(remote, "rev-parse", "refs/heads/topic") == _git(
        repo, "rev-parse", "HEAD"
    )
