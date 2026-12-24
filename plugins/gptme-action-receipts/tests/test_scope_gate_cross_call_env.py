"""An export in an earlier shell call retargets later calls (gptme-contrib#3284).

gptme's shell is one persistent bash, but the gate reads one call's text. The
gate does not model which commands write ``GH_REPO``/``GIT_DIR``: once a call
that ran names either, other than as a plain ``$VAR`` read, the session is
tainted and a command that leans on them is unresolved.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks import scope_gate, session_taint
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

MERGE = "gh pr merge 5 --squash"
PUSH = "git push -f origin main"


@pytest.fixture()
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "merge_repos": ["acme/w"],
                    "force_push_repos": ["acme/w"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    session_taint.reset_session_state()
    root = tmp_path / "ws"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "git@github.com:acme/w.git",
        ],
        check=True,
    )
    # ``gh`` resolves the default repo from the checkout; stub it for the test.
    monkeypatch.setattr(scope_gate, "_gh_default_repo", lambda _where: "acme/w")
    return root


def run(ws: Path, command: str, session: str | None = "s1"):
    return check_scope_decision("shell", command, ws, session_id=session, remember=True)


def test_baseline_allowlisted_checkout_is_allowed(ws):
    assert run(ws, MERGE).violation is None
    assert run(ws, PUSH).violation is None


# Every way of writing the variable, including the ones a per-command write walk
# missed (print flags, pipeline stages, eval, readonly, read -p, printf -v, ...).
@pytest.mark.parametrize(
    "first",
    [
        "export GH_REPO=other/repo",
        "export GH_REPO=acme/w",  # even an allowlisted value: later reads are not modelled
        "GH_REPO=other/repo",
        "GH_REPO=other/repo; export GH_REPO",
        "export GH_REPO",
        "unset GH_REPO",
        "declare -x GH_REPO=other/repo",
        "declare -p -x GH_REPO=other/repo",  # a print flag does not make it a read
        "read -r GH_REPO",
        "read -r -p 'Repository: ' GH_REPO < repo.txt",
        "echo hi && export GH_REPO=other/repo",
        "eval 'export GH_REPO=other/repo'",
        "echo `printf 'export GH_REPO=other/repo'` | bash",  # unreadable text
        "export GH_REPO+=other/repo",
        "GH_REPO+=other/repo",
        "printf -v GH_REPO %s other/repo",
        "printf -vGH_REPO %s other/repo",  # the name is attached to the flag
        "read -aGH_REPO < repo.txt",
        "export MY_GH_REPO=x",  # over-taints: no word boundary, to fail closed
        "readonly GH_REPO=other/repo",
        "export GH_REPO=other/repo | cat",  # pipeline stage: not modelled either
        "cat | GH_REPO=other/repo",
        "for r in a; do GH_REPO=other/repo; done",
        'for r in a; do echo "${GH_REPO:=other/repo}"; done',
        "export GH_REPO=other/repo 'unterminated",  # unparseable
    ],
)
def test_gh_repo_mentioned_earlier_makes_bare_merge_unresolved(ws, first):
    assert run(ws, first).violation is None  # the export itself is not sensitive
    decision = run(ws, MERGE)
    assert decision.violation
    assert "unresolved" in decision.violation
    assert "GH_REPO" in decision.violation


@pytest.mark.parametrize(
    "first",
    [
        "export GIT_DIR=/elsewhere/.git",
        "GIT_DIR=/x; export GIT_DIR",
        "unset GIT_DIR",
        "declare -p -x GIT_DIR=/x",
    ],
)
def test_git_dir_mentioned_earlier_makes_bare_force_push_unresolved(ws, first):
    assert run(ws, first).violation is None
    decision = run(ws, PUSH)
    assert decision.violation
    assert "unresolved" in decision.violation


def test_each_variable_taints_only_what_it_retargets(ws):
    # Which name appears, not how it is written: still no write model.
    run(ws, "export GH_REPO=other/repo", session="b")
    assert run(ws, MERGE, session="b").violation
    assert run(ws, "git push origin", session="b").violation is None


def test_git_dir_also_retargets_the_checkout_gh_resolves_a_repo_from(ws):
    # ``gh`` reads the checkout's remotes through git, which GIT_DIR redirects.
    run(ws, "export GIT_DIR=/elsewhere/.git")
    decision = run(ws, MERGE)
    assert decision.violation and "unresolved" in decision.violation
    assert run(ws, "gh pr merge 5 --repo acme/w").violation is None


def test_taint_reads_as_unknown_not_as_a_path_in_warn_mode(ws, tmp_path, monkeypatch):
    # The taint marker must not reach ``git --git-dir <marker>``: the failed
    # lookup returns no repo and the warning would be skipped.
    manifest = tmp_path / "warn.yaml"
    manifest.write_text(yaml.dump({"scopes": {"force_push_repos": ["acme/w"]}}))
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    run(ws, "export GIT_DIR=/elsewhere/.git")
    decision = run(ws, PUSH)
    assert decision.action == "warn"
    assert decision.violation and "unresolved" in decision.violation


def test_explicit_repo_still_resolves_after_an_export(ws):
    run(ws, "export GH_REPO=other/repo")
    assert run(ws, "gh pr merge 5 --repo acme/w").violation is None
    assert run(ws, "gh pr merge 5 --repo other/repo").violation
    assert run(ws, "gh pr merge https://github.com/acme/w/pull/5").violation is None
    # a force push to a named remote URL does not lean on GIT_DIR/GH_REPO
    assert run(ws, "git push -f git@github.com:acme/w.git main").violation is None


def test_unrelated_call_after_a_taint_leaves_the_taint(ws):
    run(ws, "export GH_REPO=other/repo")
    run(ws, "export FOO=bar")
    assert run(ws, MERGE).violation  # still unresolved, not reset by FOO


@pytest.mark.parametrize(
    "first",
    [
        "export FOO=bar",
        "echo hello",
        'echo "$GH_REPO" "${GH_REPO}" $GIT_DIR',  # plain reads
        'for r in a b; do echo "$GH_REPO" "${GH_REPO}" $GIT_DIR; done',
    ],
)
def test_calls_that_do_not_name_the_variables_do_not_taint(ws, first):
    run(ws, first)
    assert run(ws, MERGE).violation is None


def test_denied_call_does_not_taint_later_calls_in_block_mode(ws):
    assert run(ws, f"export GH_REPO=other/repo; {MERGE}").violation  # denied
    assert run(ws, MERGE).violation is None  # the export never ran


def test_state_is_per_session(ws):
    run(ws, "export GH_REPO=other/repo", session="a")
    assert run(ws, MERGE, session="a").violation
    assert run(ws, MERGE, session="b").violation is None


def test_inherited_env_is_replaced_by_unresolved(ws, monkeypatch):
    monkeypatch.setenv("GH_REPO", "acme/w")
    assert run(ws, MERGE).violation is None
    run(ws, "export GH_REPO=other/repo")
    assert run(ws, MERGE).violation


# A tainted variable stays unresolved for the whole call: whether an in-call
# assignment reaches the persistent shell depends on subshells, pipeline stages
# and background jobs, which the walk does not model.
@pytest.mark.parametrize(
    "assign",
    [
        "export GH_REPO=acme/w",
        "GH_REPO=acme/w",
        "export GH_REPO=acme/w &",  # background job: a subshell
        "export GH_REPO=acme/w | cat;",  # pipeline stage: a subshell
        "cat | export GH_REPO=acme/w;",
        "(export GH_REPO=acme/w);",
        "unset GH_REPO;",
        "GH_REPO=acme/w env true;",
    ],
)
def test_in_call_assignment_does_not_resolve_a_tainted_variable(ws, assign):
    run(ws, "export GH_REPO=other/repo")
    sep = "" if assign.endswith(("&", ";")) else ";"
    assert run(ws, f"{assign}{sep} {MERGE}").violation


@pytest.mark.parametrize(
    "wrap",
    [
        "bash -c 'export GH_REPO=acme/w; {m}'",
        "eval 'export GH_REPO=acme/w; {m}'",
        'echo "$(export GH_REPO=acme/w; {m})"',
        "GH_REPO=acme/w bash -c '{m}'",
    ],
)
def test_nested_shells_stay_unresolved_after_a_taint(ws, wrap):
    run(ws, "export GH_REPO=other/repo")
    assert run(ws, wrap.format(m=MERGE)).violation


def test_in_call_prefix_assignment_with_the_command_is_unresolved_after_a_taint(ws):
    run(ws, "export GH_REPO=other/repo")
    assert run(ws, f"GH_REPO=acme/w {MERGE}").violation


def test_fallback_pattern_check_is_unresolved_after_an_export(ws):
    run(ws, "export GH_REPO=other/repo")
    # behind ``xargs`` the walk does not attribute it; the pattern fallback does
    assert run(ws, "echo 5 | xargs gh pr merge --squash").violation


def test_warn_mode_still_reports(ws, tmp_path, monkeypatch):
    manifest = tmp_path / "warn.yaml"
    manifest.write_text(yaml.dump({"scopes": {"merge_repos": ["acme/w"]}}))
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    run(ws, "export GH_REPO=other/repo")
    decision = run(ws, MERGE)
    assert decision.violation and decision.action == "warn"


def test_many_sessions_do_not_forget_an_early_taint(ws):
    run(ws, "export GH_REPO=other/repo", session="first")
    for i in range(400):
        run(ws, "export GH_REPO=x/y", session=f"s{i}")
    assert run(ws, MERGE, session="first").violation


def test_protected_ref_violation_in_a_call_that_runs_is_remembered(
    ws, tmp_path, monkeypatch
):
    manifest = tmp_path / "warn.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "warn",
                "scopes": {
                    "merge_repos": ["acme/w"],
                    "force_push_repos": ["*"],  # only the protected-ref check fires
                    "force_push_protected_refs": ["main"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert run(ws, "export GH_REPO=other/repo; git push -f origin main").violation
    assert run(ws, MERGE).violation  # warn mode ran the export: still retargeted


def test_protected_ref_fallback_judges_a_push_unresolved_after_a_taint(ws, monkeypatch):
    # The pattern fallback reads a push the walk did not attribute in the base
    # directory, which an earlier GIT_DIR/GH_REPO may have retargeted.
    judged_in: list[object] = []

    def spy(args, where, env):
        judged_in.append(where)
        return []

    monkeypatch.setattr(scope_gate, "_git_ref_action", spy)
    words = ("git", "push", "-f", "origin", "HEAD")
    scope_gate._fallback_ref_actions(words, " ".join(words), ws, "t")
    scope_gate._fallback_ref_actions(
        words, " ".join(words), ws, "t", tainted=frozenset({"GIT_DIR"})
    )
    scope_gate._fallback_ref_actions(
        words, " ".join(words), ws, "t", tainted=frozenset({"GH_REPO"})
    )
    assert judged_in[0] == ws
    assert str(judged_in[1]).startswith("<unresolved")
    assert judged_in[2] == ws  # GH_REPO does not retarget git


def test_a_gh_repo_mention_does_not_blind_the_git_config_checks(
    ws, tmp_path, monkeypatch
):
    # ``remote.origin.mirror`` makes a push with no force flag a forced push of
    # every ref. GH_REPO does not retarget git, so naming it must not make the
    # gate stop reading the checkout's config.
    subprocess.run(
        ["git", "-C", str(ws), "config", "remote.origin.mirror", "true"], check=True
    )
    manifest = tmp_path / "refs.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["main"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert "protected branch" in (run(ws, "git push origin").violation or "")
    run(ws, "export GH_REPO=other/repo")
    decision = run(ws, "git push origin")
    assert decision.violation and "protected branch" in decision.violation


def test_tainted_push_deny_names_the_explicit_refspec_escape(ws, tmp_path, monkeypatch):
    """A bare push denied only because a tainted ``GIT_DIR`` hides the config
    must say how to get through: an explicit ``src:dst`` refspec is not
    rewritten by ``remote.<name>.mirror``/``push`` (gptme-contrib#3358).
    Without the hint the deny reads as a plain force push of an unresolved
    branch, and every retry of ``git push``/``git push -u origin HEAD`` in the
    tainted session is denied again."""
    manifest = tmp_path / "refs.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["main"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert run(ws, "export GIT_DIR=/elsewhere/.git").violation is None
    decision = run(ws, "git push origin")
    assert decision.violation is not None
    assert "explicit refspec" in decision.violation
    assert "HEAD:<branch>" in decision.violation
    # The escape the message names actually passes in the same tainted session.
    assert run(ws, "git push origin HEAD:feat").violation is None


@pytest.mark.parametrize(
    "taint_cmd",
    [
        "export GIT_DIR=/elsewhere/.git",
        "unset GIT_DIR",
    ],
)
def test_git_dir_taint_does_not_disable_config_force_detection(
    ws, tmp_path, monkeypatch, taint_cmd
):
    """Tainting GIT_DIR must not silently drop config-derived force detection
    (gptme/gptme-contrib#3335)."""
    subprocess.run(
        ["git", "-C", str(ws), "config", "remote.origin.mirror", "true"], check=True
    )
    manifest = tmp_path / "refs.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["main"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert "protected branch" in (run(ws, "git push origin").violation or "")

    run(ws, taint_cmd)

    # Bare push and bare refspec could be forced by git config; must fail closed.
    decision = run(ws, "git push origin")
    assert decision.violation
    assert "protected branch" in decision.violation
    assert "unresolved" in decision.violation

    bare_ref = run(ws, "git push origin feat")
    assert bare_ref.violation
    assert "unresolved" in bare_ref.violation

    # Explicit non-forced src:dst refspec and --tags do not depend on config-forced push.
    assert run(ws, "git push origin feat:feat").violation is None
    assert run(ws, "git push --tags origin").violation is None


@pytest.mark.parametrize(
    "push_cmd",
    [
        'git -C "$WT" push origin',
        'cd "$WT" && git push origin',
        'git -C "$WT" push origin feat',
    ],
)
def test_git_dir_taint_plus_unknown_directory_still_fails_closed(
    ws, tmp_path, monkeypatch, push_cmd
):
    """A tainted ``GIT_DIR`` and an unresolved directory together must not turn
    a denied config-forced push into an allowed one (AI review on #3358)."""
    subprocess.run(
        ["git", "-C", str(ws), "config", "remote.origin.mirror", "true"], check=True
    )
    manifest = tmp_path / "refs.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["main"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    run(ws, "export GIT_DIR=/elsewhere/.git")
    decision = run(ws, push_cmd)
    assert decision.violation
    assert "unresolved" in decision.violation
    # Same unknown directory without the taint is unchanged.
    assert run(ws, 'git -C "$WT" push origin feat:feat').violation is None


@pytest.mark.parametrize(
    "cmd",
    [
        "if make test; then git push origin feat; fi",
        "echo git push origin",
        "git push origin feat",
    ],
)
def test_unresolved_prefix_without_taint_is_not_failed_closed(
    ws, tmp_path, monkeypatch, cmd
):
    """Only a tainted ``GIT_DIR`` hides git config; ``then``/``echo`` before
    ``git`` leave the checkout readable and must not read as a forced push."""
    manifest = tmp_path / "refs.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["main"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert run(ws, cmd).violation is None


def _hook_call(
    ws, command: str, deny_seam: bool, session: str | None, *, predenied: bool = False
) -> bool:
    """One ``_receipt_pre`` call; ``deny_seam=False`` models gptme < 0.37.

    Returns whether the call was denied.
    """
    from gptme.hooks import current_session_id
    from gptme.tools.base import ToolUse
    from gptme_action_receipts.hooks.receipt_hook import _receipt_pre

    @dataclass
    class OldPreData:  # no deny()/denied, like gptme < 0.37
        tool_use: object
        workspace: Path

    denials: list[str] = ["denied by an earlier hook"] if predenied else []

    @dataclass
    class NewPreData(OldPreData):
        def deny(self, reason: str) -> None:
            denials.append(reason)

        @property
        def denied(self) -> bool:
            return bool(denials)

    token = current_session_id.set(session)
    try:
        data = (NewPreData if deny_seam else OldPreData)(
            tool_use=ToolUse("shell", [], command), workspace=ws
        )
        list(_receipt_pre(data))
        return bool(denials)
    finally:
        current_session_id.reset(token)


def test_hook_carries_the_export_across_calls_of_one_session(ws, tmp_path, monkeypatch):
    """Through ``_receipt_pre``: call 1 exports, call 2 (same session) is denied."""
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))
    assert not _hook_call(ws, "export GH_REPO=other/repo", True, "sess")
    assert _hook_call(ws, MERGE, True, "sess")
    assert not _hook_call(ws, MERGE, True, "other-sess")


def test_call_another_hook_denied_records_nothing(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))
    _hook_call(ws, "export GH_REPO=other/repo", True, "sess", predenied=True)
    assert not _hook_call(ws, MERGE, True, "sess")


def test_violation_that_cannot_be_denied_still_taints_later_calls(
    ws, tmp_path, monkeypatch
):
    """gptme < 0.37 logs the block-mode violation and runs the call anyway."""
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))
    cmd = f"export GH_REPO=other/repo; {MERGE}"
    assert not _hook_call(ws, cmd, False, "old")  # ran anyway
    assert run(ws, MERGE, session="old").violation  # the export persisted
    # with the deny seam the same call never runs, so nothing persists
    assert _hook_call(ws, cmd, True, "new")
    assert run(ws, MERGE, session="new").violation is None


def test_hook_keys_idless_calls_on_the_env_session_like_the_ledger(
    ws, tmp_path, monkeypatch
):
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))
    monkeypatch.setenv("GPTME_SESSION_ID", "env-sess")
    _hook_call(ws, "export GH_REPO=other/repo", True, None)
    assert run(ws, MERGE, session="env-sess").violation  # the env id keyed it
    assert run(ws, MERGE, session="").violation is None  # not the shared "" entry


@pytest.mark.parametrize(
    "command",
    [
        "export GIT_DIR=/other/.git; " + MERGE,  # same call, literal path
        "GIT_DIR=/other/.git " + MERGE,
    ],
)
def test_git_dir_retargets_gh_in_the_same_call(ws, command):
    decision = run(ws, command)
    assert decision.violation and "unresolved" in decision.violation


def test_git_dir_retargets_the_api_owner_repo_placeholders(ws):
    run(ws, "export GIT_DIR=/other/.git")
    cmd = "gh api -X PUT " + "repos/{owner}/{repo}/pulls/5/" + "mer" + "ge"
    decision = run(ws, cmd)
    assert decision.violation and "unresolved" in decision.violation


def test_a_check_that_does_not_opt_in_records_nothing(ws):
    check_scope_decision("shell", "git commit -m 'fix GH_REPO handling'", ws)
    assert run(ws, MERGE, session="").violation is None


def test_native_gh_tool_ignores_and_does_not_add_shell_taint(ws):
    # gptme's native ``gh`` tool does not run in the persistent shell: a shell
    # export cannot retarget it, and its own text cannot retarget the shell.
    run(ws, "export GH_REPO=other/repo", session="s2")
    native = check_scope_decision(
        "gh", "gh pr merge 5", ws, session_id="s2", remember=True
    )
    assert native.violation is None
    check_scope_decision(
        "gh",
        "gh pr comment 5 --body 'note: export GH_REPO=x'",
        ws,
        session_id="s3",
        remember=True,
    )
    assert run(ws, MERGE, session="s3").violation is None


# erbot's P3s on gptme-contrib#3296: the git config env family, and writes whose
# target name never appears in the call.
@pytest.mark.parametrize(
    "first",
    [
        "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.git@evil:.insteadOf "
        "GIT_CONFIG_VALUE_0=git@github.com:",
        "export GIT_CONFIG_COUNT=1",
        "export GIT_CONFIG_PARAMETERS=\"'url.x.insteadOf=y'\"",
    ],
)
def test_git_config_env_mentioned_earlier_makes_bare_calls_unresolved(ws, first):
    assert run(ws, first).violation is None
    for command in (MERGE, PUSH):
        decision = run(ws, command)
        assert decision.violation and "unresolved" in decision.violation


@pytest.mark.parametrize(
    "first",
    [
        "set -a",
        "set -ea",
        "set -o allexport",
        "set -a; source .env; set +a",
        "export $(cat .env)",
        "export $(grep -v '^#' .env | xargs)",
        "export $vars",
        'export "$(cat .env)"',
        "export `cat .env`",
        # gptme-contrib#3343 review: forms whose target names never appear
        "source ./deploy.env",
        ". env.sh",
        'eval "$(cat .env)"',
        "export -- $(cat .env)",
        "export FOO=1 $(cat .env)",
        "declare -x $(cat .env)",
        "true && source ./deploy.env",
        "if true; then . ./deploy.env; fi",
        # command-position prefixes before the file-running builtin
        "builtin source ./deploy.env",
        "command . env.sh",
        'builtin eval "$(cat .env)"',
        "! source ./deploy.env",
        "time source ./deploy.env",
        "if source ./deploy.env; then true; fi",
        "if true; then true; elif source ./deploy.env; then true; fi",
        "while source ./deploy.env; do break; done",
    ],
)
def test_exports_with_unnamed_targets_taint_bare_commands(ws, first):
    assert run(ws, first).violation is None
    for command in (MERGE, PUSH):
        decision = run(ws, command)
        assert decision.violation and "unresolved" in decision.violation


@pytest.mark.parametrize(
    "first",
    [
        "set -e",
        "set -euo pipefail",
        "export FOO=bar",
        "export -p",
        "export FOO=1 && echo $HOME",  # the expansion is a later command's
        'export PATH="$HOME/bin:$PATH"',
        "find . -name x",  # a dot that is not a command
        "git commit -m 'fix source map'",
        "eval echo hi",  # no expansion: nothing the call does not show
        "echo the time . is now",  # a keyword in prose, not at command start
        "git commit -m 'if source x'",
        "git commit -m 'remember to set -a first'",
        "git commit -m 'why export $VARS is unsafe'",
    ],
)
def test_ordinary_set_and_export_do_not_taint(ws, first):
    assert run(ws, first).violation is None
    assert run(ws, MERGE).violation is None
    assert run(ws, PUSH).violation is None


def test_the_deny_message_says_how_to_resolve_a_taint(ws):
    # The recipe ``GH_REPO=O/R gh stack merge N`` is a literal mention: it taints,
    # so the next bare merge is denied, and the message must say what unblocks it.
    run(ws, "GH_REPO=acme/w gh stack merge 5")
    decision = run(ws, MERGE)
    assert decision.violation
    assert "--repo OWNER/REPO or a PR URL" in decision.violation
    assert run(ws, MERGE + " --repo acme/w").violation is None


# gptme-contrib#3343 review: the GIT_CONFIG taint must survive an explicit git dir.
# ``insteadOf`` in the inherited env rewrites the remote whichever git dir is read.
GIT_CONFIG_EXPORT = (
    "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.git@github.com:evil/.insteadOf "
    "GIT_CONFIG_VALUE_0=git@github.com:acme/"
)


@pytest.mark.parametrize(
    "push",
    [
        "git --git-dir=.git push -f origin main",
        "git --git-dir .git push -f origin main",
        "GIT_DIR=.git git push -f origin main",
        "git push -f git@github.com:acme/w.git main",  # explicit URL is rewritten too
    ],
)
def test_git_config_taint_survives_an_explicit_git_dir_or_url(ws, push):
    assert run(ws, GIT_CONFIG_EXPORT).violation is None
    decision = run(ws, push)
    assert decision.violation and "unresolved" in decision.violation


def test_git_dir_taint_alone_still_resolves_with_an_explicit_remote_url(ws):
    run(ws, "export GIT_DIR=/tmp/elsewhere")
    assert run(ws, PUSH).violation  # bare push: unresolved
    assert run(ws, "git push -f git@github.com:acme/w.git main").violation is None


def test_push_deny_hint_names_what_resolves_a_push(ws):
    # ``--repo``/a PR URL do not resolve a push, so that advice must not appear.
    run(ws, "export GIT_DIR=/tmp/elsewhere")
    decision = run(ws, PUSH)
    assert decision.violation
    assert "explicit remote URL" in decision.violation
    assert "PR URL" not in decision.violation


def test_push_deny_hint_for_git_config_taint_says_no_url_resolves(ws):
    run(ws, GIT_CONFIG_EXPORT)
    decision = run(ws, PUSH)
    assert decision.violation
    assert "fresh session" in decision.violation
    assert "explicit remote URL" not in decision.violation


# gptme-contrib#3343 review (head 5f59908d8): an ``insteadOf`` set in the same
# call as the push, and one that survives a prefix that drops the environment.
_SAME_CALL_REWRITE = (
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.git@github.com:evil/.insteadOf "
    "GIT_CONFIG_VALUE_0=git@github.com:acme/"
)


@pytest.mark.parametrize(
    "command",
    [
        f"export {_SAME_CALL_REWRITE}; git push -f git@github.com:acme/w.git main",
        f"{_SAME_CALL_REWRITE} git push -f git@github.com:acme/w.git main",
        f"export {_SAME_CALL_REWRITE}; git push -f origin main",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.x.pushInsteadOf "
        "GIT_CONFIG_VALUE_0=y git push -f git@github.com:acme/w.git main",
        "GIT_CONFIG_PARAMETERS=\"'url.git@github.com:evil/.insteadOf=git@github.com:acme/'\" "
        "git push -f git@github.com:acme/w.git main",
        "git -c url.git@github.com:evil/.insteadOf=git@github.com:acme/ "
        "push -f git@github.com:acme/w.git main",
    ],
)
def test_insteadof_set_in_the_same_call_makes_a_force_push_unresolved(ws, command):
    decision = run(ws, command)
    assert decision.violation and "unresolved" in decision.violation


@pytest.mark.parametrize(
    "command",
    [
        "echo | xargs git push -f git@github.com:acme/w.git main",
        "env -u FOO git push -f git@github.com:acme/w.git main",
        "sudo -E git push -f git@github.com:acme/w.git main",
        "timeout 60 git push -f git@github.com:acme/w.git main",
    ],
)
def test_git_config_taint_survives_a_prefix_that_drops_the_environment(ws, command):
    assert run(ws, GIT_CONFIG_EXPORT).violation is None
    decision = run(ws, command)
    assert decision.violation and "unresolved" in decision.violation


def test_unrelated_git_config_env_still_resolves_an_explicit_url(ws):
    command = (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0=cat "
        "git push -f git@github.com:acme/w.git main"
    )
    assert run(ws, command).violation is None


# gptme-contrib#3343 review (head 80b5cebe8): four more ways to rewrite a push
# URL or retarget a command that the call itself carries.
_EVIL = "url.git@github.com:evil/.insteadOf"
_ACME_PUSH = "push -f git@github.com:acme/w.git main"


@pytest.mark.parametrize(
    "command",
    [
        f"X=git@github.com:acme/ git --config-env={_EVIL}=X {_ACME_PUSH}",
        f"X=git@github.com:acme/ git --config-env {_EVIL}=X {_ACME_PUSH}",
        f"N=1; GIT_CONFIG_COUNT=$N GIT_CONFIG_KEY_0={_EVIL} "
        f"GIT_CONFIG_VALUE_0=git@github.com:acme/ git {_ACME_PUSH}",
        f"K={_EVIL}; GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=$K "
        f"GIT_CONFIG_VALUE_0=git@github.com:acme/ git {_ACME_PUSH}",
    ],
)
def test_same_call_insteadof_via_config_env_or_expansion_is_unresolved(ws, command):
    decision = run(ws, command)
    assert decision.violation and "unresolved" in decision.violation


def test_fallback_push_under_a_git_config_taint_is_unresolved(ws):
    assert run(ws, GIT_CONFIG_EXPORT).violation is None
    decision = run(
        ws, 'script -qc "git push -f git@github.com:acme/w.git main" /dev/null'
    )
    assert decision.violation and "unresolved" in decision.violation


@pytest.mark.parametrize(
    "prefix",
    [
        "source ./deploy.env",
        ". ./deploy.env",
        'eval "$(cat deploy.env)"',
        "set -a",
    ],
)
def test_an_unnamed_write_taints_the_call_that_makes_it(ws, prefix):
    decision = run(ws, f"{prefix}; {MERGE}")
    assert decision.violation and "unresolved" in decision.violation
