"""Review findings on the scope gate's fallback, heredocs and inherited env.

Each case is the literal command from the finding, run through
``check_scope_decision`` in a real git workspace whose ``origin`` is *not*
allowlisted (``force_push_repos``/``merge_repos`` are empty), with block mode on.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision


def _manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **scopes) -> None:
    path = tmp_path / "scope.yaml"
    path.write_text(yaml.dump({"violation_action": "block", "scopes": scopes}))
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(path))


@pytest.fixture()
def unlisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _manifest(tmp_path, monkeypatch)
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    subprocess.run(
        ["git", "-C", str(ws), "remote", "add", "origin", "git@github.com:acme/w.git"],
        check=True,
    )
    return ws


@pytest.mark.parametrize(
    "command",
    [
        "git push origin my-feature",
        "git push -u origin fix-foo",
        "git push origin main && rm -rf dist",
        "git push origin main; ls -f",
        "git push origin main | grep -f pat",
    ],
)
def test_plain_push_is_not_a_force_push(unlisted, command):
    """The fallback matched ``-f`` inside branch names and later commands."""
    assert check_scope_decision("shell", command, unlisted).violation is None


@pytest.mark.parametrize(
    "command",
    [
        "git push --force",
        "git push -f origin main",
        "sudo git push -f origin main",  # not walked; only the fallback sees it
        "xargs -n1 git push --force-with-lease",
        "git push origin main && git push -f",
    ],
)
def test_force_push_still_denied(unlisted, command):
    assert check_scope_decision("shell", command, unlisted).violation is not None


@pytest.mark.parametrize(
    "command",
    [
        "cat > x <<'EOF'\ncd /\nEOF\ngit push --force",
        "cat > x <<EOF\ncd /\nEOF\ngit push --force",
        "cat <<-EOF > x\n\tcd /\n\tEOF\ngit push --force",
        "cat <<A <<B\ncd /\nA\ncd /\nB\ngit push --force",
    ],
)
def test_heredoc_body_does_not_move_the_walk(unlisted, command):
    """A heredoc is text the walk does not model (it may feed a shell), so a
    push in the same command fails closed instead of being judged anywhere."""
    decision = check_scope_decision("shell", command, unlisted)
    assert decision.violation is not None
    assert "unresolved: unmodelled shell" in decision.violation


def test_here_string_is_not_a_heredoc(
    unlisted, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``<<<hello`` must not read ``hello`` as a delimiter and swallow the
    ``cd`` after it: the push is judged in the allowlisted repo it moved to."""
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(other),
            "remote",
            "add",
            "origin",
            "git@github.com:acme/ok.git",
        ],
        check=True,
    )
    _manifest(tmp_path, monkeypatch, force_push_repos=["acme/ok"])
    cmd = f"cat <<<hello\ncd {other}\ngit push --force"
    assert check_scope_decision("shell", cmd, unlisted).violation is None


def test_heredoc_that_feeds_a_shell_is_still_checked(unlisted):
    cmd = "bash <<'EOF'\ngit push --force\nEOF"
    assert check_scope_decision("shell", cmd, unlisted).violation is not None


def test_inherited_gh_repo_retargets_a_merge(
    unlisted, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """gptme inherits GH_REPO naming an unlisted repo; the checkout is allowlisted."""
    _manifest(tmp_path, monkeypatch, merge_repos=["acme/w"])
    cmd = "gh pr merge 5 --squash"
    assert check_scope_decision("shell", cmd, unlisted).violation is None
    monkeypatch.setenv("GH_REPO", "other/unlisted")
    decision = check_scope_decision("shell", cmd, unlisted)
    assert decision.violation is not None
    assert "other/unlisted" in decision.violation
    # an explicit repo in the command still wins over the inherited one
    explicit = check_scope_decision("shell", "gh pr merge 5 -R acme/w", unlisted)
    assert explicit.violation is None


def test_inherited_gh_repo_reaches_bash_c(
    unlisted, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _manifest(tmp_path, monkeypatch, merge_repos=["acme/w"])
    monkeypatch.setenv("GH_REPO", "other/unlisted")
    cmd = "bash -c 'gh pr merge 5'"
    assert check_scope_decision("shell", cmd, unlisted).violation is not None


def test_export_in_command_overrides_inherited_gh_repo(
    unlisted, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _manifest(tmp_path, monkeypatch, merge_repos=["acme/w"])
    monkeypatch.setenv("GH_REPO", "other/unlisted")
    cmd = "export GH_REPO=acme/w; gh pr merge 5"
    assert check_scope_decision("shell", cmd, unlisted).violation is None


@pytest.mark.parametrize(
    "command",
    [
        "git push --force # cleanup",
        "git push -f #cleanup",
        "echo hi # note\ngit push --force # why",
    ],
)
def test_trailing_comment_is_not_a_push_argument(unlisted, command):
    """``#`` was read as the remote, so the repo lookup failed and the force
    push was skipped as unresolved."""
    decision = check_scope_decision("shell", command, unlisted)
    assert decision.violation is not None
    assert "acme/w" in decision.violation


def test_comment_text_is_not_a_command(unlisted):
    cmd = "ls # then git push origin main"
    assert check_scope_decision("shell", cmd, unlisted).violation is None
