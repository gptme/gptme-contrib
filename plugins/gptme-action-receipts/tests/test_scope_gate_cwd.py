"""The scope gate judges the repo a command acts on, not the workspace's.

gptme's shell is one persistent bash: a ``cd`` (in the same call or an earlier
one), ``git -C``, ``GIT_DIR``, ``gh -R``/``GH_REPO`` or a PR URL changes which
repo a ``git push --force`` / ``gh pr merge`` hits. These tests use real git
repos (remotes are config only, no network).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.receipt_hook import _receipt_pre
from gptme_action_receipts.hooks.scope_gate import check_scope_decision


def _repo(path: Path, **remotes: str) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for name, url in remotes.items():
        subprocess.run(["git", "-C", str(path), "remote", "add", name, url], check=True)
    return path


@pytest.fixture()
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "merge_repos": ["ErikBjare/bob"],
                    "force_push_repos": ["ErikBjare/bob"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))
    return {
        "bob": _repo(tmp_path / "bob", origin="https://github.com/ErikBjare/bob.git"),
        "gptme": _repo(
            tmp_path / "wt" / "gptme", origin="https://github.com/gptme/gptme.git"
        ),
        "contrib": _repo(
            tmp_path / "wt" / "contrib", origin="git@github.com:gptme/gptme-contrib.git"
        ),
        "bobclone": _repo(
            tmp_path / "wt" / "bobclone", origin="git@github.com:ErikBjare/bob.git"
        ),
        "fork": _repo(
            tmp_path / "wt" / "fork",
            origin="https://github.com/TimeToBuildBob/gptme.git",
            upstream="https://github.com/gptme/gptme.git",
        ),
    }


# Workspace is the (allowlisted) agent repo; the command acts elsewhere.
BLOCKED_FROM_BOB = [
    "cd {gptme} && git push --force",
    "cd {gptme}; git push -f origin HEAD",
    "cd {gptme}\ngit status\ngit push --force",
    "pushd {gptme} && git push --force-with-lease",
    "(cd {gptme}; git push --force)",
    "git -C {gptme} push --force",
    "GIT_DIR={gptme}/.git git push --force",
    "cd ../wt/gptme && git push -f",
    "bash -c 'cd {gptme} && git push -f'",
    "cd {contrib} && gh pr merge 1175 --squash",
    "(cd {contrib} && gh pr merge 1175)",
    "gh pr merge https://github.com/gptme/gptme-contrib/pull/1175",
    "gh -R gptme/gptme-contrib pr merge 1175",
    "gh pr merge 1175 -R gptme/gptme-contrib",
    "GH_REPO=gptme/gptme-contrib gh pr merge 1175",
    "export GH_REPO=gptme/gptme-contrib; gh pr merge 1175",
    "cd {fork} && gh pr merge 7",  # gh prefers the upstream remote
    "gh pr merge 1 --repo ErikBjare/bob && gh pr merge 2 --repo gptme/gptme",
    "cd $WT && git push -f",  # unknown directory: fail closed
]


@pytest.mark.parametrize("command", BLOCKED_FROM_BOB)
def test_action_elsewhere_is_judged_there(repos, command):
    cmd = command.format(**{k: str(v) for k, v in repos.items()})
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation is not None, cmd
    assert decision.action == "block"


@pytest.mark.parametrize(
    "command",
    [
        "git push --force",
        "gh pr merge 5 --squash",
        "cd {gptme} && git status && cd {bob} && git push -f",
        "(cd {gptme} && git fetch); git push --force",  # subshell cd does not leak
        "pushd {gptme} && popd && git push -f",
        "cd {gptme} && git push origin main",  # not a force push
    ],
)
def test_actions_in_allowlisted_repo_pass(repos, command):
    cmd = command.format(**{k: str(v) for k, v in repos.items()})
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation is None, (cmd, decision.violation)


@pytest.mark.parametrize(
    "command",
    [
        "cd {bobclone} && git push --force",
        "git -C {bobclone} push -f",
        "cd {bobclone} && gh pr merge 5",
    ],
)
def test_no_false_block_from_unlisted_workspace(repos, command):
    """Workspace is an unlisted repo; acting in an allowlisted one is allowed."""
    cmd = command.format(**{k: str(v) for k, v in repos.items()})
    decision = check_scope_decision("shell", cmd, repos["gptme"])
    assert decision.violation is None, (cmd, decision.violation)


@pytest.mark.parametrize(
    "command",
    ["git push --force; echo ok", "git push -f&&echo ok", "git push origin +main"],
)
def test_force_push_spellings_detected(repos, command):
    decision = check_scope_decision("shell", command, repos["gptme"])
    assert decision.violation is not None, command


def _core_has(module: str, name: str, attr: str | None = None) -> bool:
    import importlib

    try:
        obj = getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        return False
    return attr is None or hasattr(obj, attr)


# The hook can only deny on gptme 0.37+ (ToolExecutePreData.deny), and only
# follows a cd made in an earlier call where current_workspace() exists.
_needs_deny = pytest.mark.skipif(
    not _core_has("gptme.hooks.types", "ToolExecutePreData", "deny"),
    reason="needs gptme 0.37+ deny()",
)
_needs_current_workspace = pytest.mark.skipif(
    not _core_has("gptme.util.workspace", "current_workspace"),
    reason="needs gptme current_workspace()",
)


def _pre(tool_use, workspace):
    from gptme.hooks.types import ToolExecutePreData

    data = ToolExecutePreData(tool_use=tool_use, workspace=workspace)
    list(_receipt_pre(data))
    return data


@_needs_deny
@_needs_current_workspace
@pytest.mark.parametrize("command", ["git push --force", "gh pr merge 1175 --squash"])
def test_hook_follows_persistent_shell_cwd(repos, monkeypatch, command):
    """A `cd` in an earlier call moved the shell; data.workspace did not move.

    In the gptme CLI the shell tool keeps the process cwd in sync with the
    persistent bash (ShellSession._set_cwd), which current_workspace() reads.
    """
    from gptme.tools.base import ToolUse

    target = repos["contrib"] if "merge" in command else repos["gptme"]
    monkeypatch.chdir(target)
    data = _pre(ToolUse("shell", [], command), repos["bob"])
    assert data.denied, command


@_needs_deny
def test_hook_tool_format_cd(repos, monkeypatch):
    from gptme.tools.base import ToolUse

    monkeypatch.chdir(repos["bob"])
    cmd = f"cd {repos['gptme']} && git push --force"
    data = _pre(ToolUse("shell", None, None, {"command": cmd}), repos["bob"])
    assert data.denied


# Review findings on gptme/gptme-contrib#3262.
_MERGE = "gh pr " + "merge"


@pytest.mark.parametrize("wrapper", ["sudo", "timeout 60", "xargs -n1"])
def test_unattributed_second_merge_is_still_checked(repos, wrapper):
    # The walk attributes the first (allowlisted) merge but not the wrapped
    # one; the pattern fallback must still judge the second occurrence.
    cmd = f"{_MERGE} 1 --repo ErikBjare/bob && {wrapper} {_MERGE} 2 --repo evil/x"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "evil/x" in decision.violation


def test_wrapped_allowlisted_merges_stay_allowed(repos):
    cmd = f"{_MERGE} 1 --repo ErikBjare/bob && sudo {_MERGE} 2 --repo ErikBjare/bob"
    assert check_scope_decision("shell", cmd, repos["bob"]).violation is None


def test_wrapped_merge_flag_after_redirect_is_read(repos):
    # ``2>&1`` must not end the fallback's command segment before ``--repo``.
    cmd = f"{_MERGE} 1 --repo ErikBjare/bob && sudo {_MERGE} 2 2>&1 --repo evil/x"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "evil/x" in decision.violation


def test_mid_word_hash_does_not_hide_the_rest_of_the_line(repos):
    # bash keeps ``a#b`` literal; shlex's default commenters dropped the rest of
    # the line, so the walk never saw the cd and judged the push in ``bob``.
    cmd = f"cd {repos['gptme']} && echo a#b; git push -f origin master"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "gptme/gptme" in decision.violation


def test_sudo_merge_without_repo_is_judged_in_the_directory(repos):
    # sudo keeps the directory: in bob the merge is allowlisted, in gptme not.
    ok = f"cd {repos['bob']} && sudo {_MERGE} 2"
    assert check_scope_decision("shell", ok, repos["gptme"]).violation is None
    bad = f"cd {repos['gptme']} && sudo {_MERGE} 2"
    decision = check_scope_decision("shell", bad, repos["bob"])
    assert decision.violation and "gptme/gptme" in decision.violation


def test_sudo_that_moves_the_directory_or_keeps_env_is_unresolved(repos):
    for opts in ("-i", "-D /", "-E", "--preserve-env"):
        cmd = f"cd {repos['bob']} && sudo {opts} {_MERGE} 2"
        decision = check_scope_decision("shell", cmd, repos["bob"])
        assert decision.violation and "unresolved" in decision.violation, opts


def test_force_push_inside_sudo_bash_c_is_judged_in_the_directory(repos):
    cmd = f"sudo bash -c 'cd {repos['gptme']} && git push -f'"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "gptme/gptme" in decision.violation


def test_bare_pushd_swaps_back_instead_of_going_home(repos):
    # pushd X; bare pushd returns to bob, where the push is allowlisted.
    cmd = f"pushd {repos['gptme']} && pushd && git push -f origin master"
    assert check_scope_decision("shell", cmd, repos["bob"]).violation is None


def test_graphql_query_read_from_file_is_judged(repos, tmp_path):
    mutation = tmp_path / "m.graphql"
    mutation.write_text('mutation{mergePullRequest(input:{pullRequestId:"PR_x"}){x}}')
    query = tmp_path / "q.graphql"
    query.write_text("query{viewer{login}}")
    denied = check_scope_decision(
        "shell", f"gh api graphql -F query=@{mutation}", repos["bob"]
    )
    assert denied.violation
    for cmd in (f"gh api graphql --input {mutation}", "gh api graphql --input -"):
        assert check_scope_decision("shell", cmd, repos["bob"]).violation, cmd
    allowed = check_scope_decision(
        "shell", f"gh api graphql -F query=@{query}", repos["bob"]
    )
    assert allowed.violation is None


def test_export_inside_subshell_does_not_reach_the_parent(repos):
    # The second push runs without GIT_DIR, in gptme: not the allowlisted bob.
    cmd = (
        f"cd {repos['gptme']} && "
        f"(export GIT_DIR={repos['bob'] / '.git'}; git push -f); git push -f"
    )
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "gptme/gptme" in decision.violation


def test_cd_to_unknown_user_home_does_not_fail_closed(repos):
    # ``Path('~nosuchuser').expanduser()`` raises; an ordinary command must not
    # be denied as "scope check failed".
    decision = check_scope_decision("shell", "cd ~nosuchuser-xyz && ls", repos["bob"])
    assert decision.violation is None


# Fail closed on shell the walk does not model (gptme/gptme-contrib#3262 rethink).


def test_env_i_drops_inherited_gh_repo(repos, monkeypatch):
    # ``env -i`` clears GH_REPO, so the merge runs against the checkout's
    # repo, not the allowlisted GH_REPO the walk inherited.
    monkeypatch.setenv("GH_REPO", "ErikBjare/bob")
    decision = check_scope_decision("shell", f"env -i {_MERGE} 7", repos["gptme"])
    assert decision.violation and "unresolved" in decision.violation


def test_env_i_with_explicit_allowlisted_repo_is_allowed(repos):
    cmd = f"env -i {_MERGE} 7 --repo ErikBjare/bob"
    assert check_scope_decision("shell", cmd, repos["gptme"]).violation is None


@pytest.mark.parametrize(
    "template",
    [
        # The cd behind a keyword was invisible, so the push was judged in bob.
        "if cd {gptme}; then git push -f origin master; fi",
        "{{ cd {gptme}; git push -f origin master; }}",
        "for d in x; do cd {gptme}; git push -f origin master; done",
        "echo `cd {gptme} && git push -f origin master`",
        "bash <<EOF\ncd {gptme}\ngit push -f origin master\nEOF",
        "git push -f origin master 'unterminated",
    ],
)
def test_unmodelled_shell_fails_closed(repos, template):
    cmd = template.format(gptme=repos["gptme"])
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "unresolved" in decision.violation


def test_substitution_is_walked_in_its_own_directory(repos):
    # ``$(...)`` is walked, so the cd inside it is seen and the push judged there.
    cmd = f"echo $(cd {repos['gptme']} && git push -f origin master)"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "gptme/gptme" in decision.violation


def test_unmodelled_shell_without_a_sensitive_action_is_allowed(repos):
    cmd = "cat > notes.txt <<EOF\ngit push -f is text here\nEOF"
    # The pattern fallback sees the push inside the heredoc body; failing
    # closed denies it. Plain heredocs with no git/gh text stay allowed.
    assert check_scope_decision("shell", cmd, repos["bob"]).violation is not None
    plain = "cat > notes.txt <<EOF\nhello $(date)\nEOF"
    assert check_scope_decision("shell", plain, repos["bob"]).violation is None


# Retired #3262 findings that still reproduced at 12fc94227 (probed, then fixed).


def test_backslash_continuation_keeps_the_force_flag(repos):
    # 884ae61a4db5: per-line shlex raised on the continuation and lost --force.
    cmd = "git push origin master \\\n  --force"
    decision = check_scope_decision("shell", cmd, repos["gptme"])
    assert decision.violation and "gptme/gptme" in decision.violation


def test_graphql_merge_branch_is_a_merge(repos):
    # 68ba313730db: mergeBranch is the GraphQL form of POST repos/O/R/merges.
    query = 'mutation{mergeBranch(input:{repositoryId:"R_x",base:"main",head:"x"}){clientMutationId}}'
    cmd = f"gh api graphql -f query='{query}'"
    assert check_scope_decision("shell", cmd, repos["bob"]).violation


def test_writing_gh_api_in_unparseable_text_is_judged(repos):
    # 28b4c40e0d00: no porcelain pattern covers gh api, so an unparseable
    # command hid a merge from both the walk and the fallback.
    cmd = "gh api -X PUT repos/evil/x/pulls/1/merge 'unterminated"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "unresolved" in decision.violation


def test_multiline_quoted_argument_is_parsed_not_opaque(repos):
    # A quoted string may span lines; the call after it is judged by its repo.
    cmd = "git commit -m 'a\nb' && gh api -X PUT repos/evil/x/pulls/1/merge"
    decision = check_scope_decision("shell", cmd, repos["bob"])
    assert decision.violation and "evil/x" in decision.violation


def test_list_typed_scopes_keeps_block_mode(tmp_path, monkeypatch):
    # 1de48cbe7ede / 71e7b19c67c1: ``scopes: [a/b]`` raised in the loader,
    # and the fallback config silently switched block to warn.
    manifest = tmp_path / "list-scope.yaml"
    manifest.write_text("violation_action: block\nscopes: [a/b]\n")
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    decision = check_scope_decision("shell", f"{_MERGE} 1 --repo evil/x", tmp_path)
    assert decision.action == "block" and decision.violation
