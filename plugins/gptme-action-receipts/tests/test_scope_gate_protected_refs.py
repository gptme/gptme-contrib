"""``force_push_protected_refs``: judge a force push by its destination branch.

Routine ``--force-with-lease`` rebases of PR branches must pass in any repo
while a force push that rewrites ``master``/``main`` is denied in every repo.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


@pytest.fixture()
def feature(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout of a repo outside force_push_repos, on a feature branch."""
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["master", "main", "release/*"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    # Destination resolution reads git config: keep the host's out of the tests.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "feat", str(repo)], check=True)
    _git(repo, "remote", "add", "origin", "https://github.com/gptme/gptme.git")
    return repo


def _git_rc(path: Path, *args: str) -> int:
    result = subprocess.run(["git", "-C", str(path), *args], capture_output=True)
    return result.returncode


def _decide(command: str, cwd: Path):
    return check_scope_decision("shell", command, cwd)


@pytest.mark.parametrize(
    "command",
    [
        "git push --force-with-lease",  # current branch is feat
        "git push -f origin",
        "git push --force-with-lease origin feat",
        "git push origin +feat",
        "git push origin +HEAD:feat",
        "git push -f origin HEAD",
        "git push -f origin HEAD:refs/heads/feat",
        "git push -f origin feat:pr-branch",
        "git push -f origin refs/heads/feat",
        "git push origin main",  # not forced
        "git push origin master --tags",
        "git push origin +feat main",  # only feat is forced
        "git push --force origin --tags",  # tags only
        "git push -f origin v1.0:refs/tags/v1.0",
    ],
)
def test_pr_branch_force_push_passes(feature, command):
    decision = _decide(command, feature)
    assert decision.violation is None, (command, decision.violation)


@pytest.mark.parametrize(
    "command",
    [
        "git push -f origin master",
        "git push --force origin main",
        "git push origin +HEAD:main",
        "git push origin +master",
        "git push --force-with-lease origin feat:master",
        "git push -f origin refs/heads/master",
        "git push -f origin HEAD:refs/heads/main",
        "git push -f origin +feat main",  # global force covers every refspec
        "git push -f origin feat release/1.0",
        "git push -f origin :master",  # empty source still rewrites the ref
        "git push -f origin 'refs/heads/*:refs/heads/*'",  # glob: fail closed
        "git push -f origin $BRANCH",  # unknown destination: fail closed
        "git push --force --all origin",
        "git push --mirror -f origin",
        "git push -f --branches origin",  # git >= 2.42 alias of --all
        "git push -f --bran origin",  # git accepts unambiguous abbreviations
        "git push -f --al origin",
        "git push -f --mir origin",
        "git push --mirror origin",  # overwrites every remote ref without -f
        "git push --mir origin",
        "git -C {repo} push -f origin master",
        "cd {repo} && git push -f origin master",
        "bash -c 'git push -f origin master'",
        "sudo git push -f origin master",  # behind a prefix the walk skips
    ],
)
def test_protected_destination_is_denied(feature, command):
    decision = _decide(command.format(repo=feature), feature)
    assert decision.violation is not None, command
    assert decision.action == "block"


def test_default_destination_follows_current_branch(feature):
    _git(feature, "checkout", "-q", "-b", "master")
    assert _decide("git push -f", feature).violation is not None
    assert _decide("git push --force-with-lease origin HEAD", feature).violation
    assert _decide("git push -f origin feat", feature).violation is None


def test_detached_head_without_refspec_fails_closed(feature):
    _git(
        feature, "-c", "user.name=t", "-c", "user.email=t@t", "-c",
        "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        "commit", "-q", "--no-verify", "--allow-empty", "-m", "x",
    )  # fmt: skip
    _git(feature, "checkout", "-q", "--detach")
    assert _decide("git push -f origin", feature).violation is not None
    assert _decide("git push -f origin HEAD:feat", feature).violation is None


def test_upstream_push_default_uses_tracked_branch(feature):
    _git(feature, "config", "push.default", "upstream")
    _git(feature, "config", "branch.feat.remote", "origin")
    _git(feature, "config", "branch.feat.merge", "refs/heads/master")
    assert _decide("git push -f", feature).violation is not None
    _git(feature, "config", "branch.feat.merge", "refs/heads/feat")
    assert _decide("git push -f", feature).violation is None


@pytest.mark.parametrize(
    "setting", ["push.default=matching", "remote.origin.push=refs/heads/*:refs/heads/*"]
)
def test_config_driven_destinations_fail_closed(feature, setting):
    key, value = setting.split("=", 1)
    _git(feature, "config", key, value)
    assert _decide("git push -f origin", feature).violation is not None


def test_not_configured_keeps_repo_only_behaviour(feature, tmp_path, monkeypatch):
    manifest = tmp_path / "plain.yaml"
    manifest.write_text(
        yaml.dump({"violation_action": "block", "scopes": {"force_push_repos": ["*"]}})
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert _decide("git push -f origin master", feature).violation is None


def test_repo_allowlist_still_applies(feature, tmp_path, monkeypatch):
    manifest = tmp_path / "both.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["ErikBjare/bob"],
                    "force_push_protected_refs": ["master"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert _decide("git push -f origin feat", feature).violation is not None


def test_warn_mode_reports_but_does_not_block(feature, tmp_path, monkeypatch):
    manifest = tmp_path / "warn.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "warn",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": "master",  # a bare string works
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    decision = _decide("git push -f origin master", feature)
    assert decision.violation and "protected branch" in decision.violation
    assert decision.action == "warn"


def test_command_line_config_overrides_saved_destination(feature):
    """``git -c push.default=upstream push`` updates the tracked branch."""
    _git(feature, "config", "push.default", "simple")
    _git(feature, "config", "branch.feat.remote", "origin")
    _git(feature, "config", "branch.feat.merge", "refs/heads/master")
    assert _decide("git push -f origin", feature).violation is None
    assert _decide("git -c push.default=upstream push -f origin", feature).violation
    assert _decide(
        f"git -C {feature} -c push.default=upstream push -f origin", feature
    ).violation
    assert _decide(
        "git -c remote.origin.push=refs/heads/*:refs/heads/* push -f origin", feature
    ).violation


def test_explicit_head_pushes_current_branch_not_upstream(feature):
    """Bare ``HEAD`` is the current branch under its own name on the remote."""
    _git(feature, "checkout", "-q", "-b", "master")
    _git(feature, "config", "push.default", "upstream")
    _git(feature, "config", "branch.master.remote", "origin")
    _git(feature, "config", "branch.master.merge", "refs/heads/feat")
    assert _decide("git push -f origin HEAD", feature).violation
    assert _decide("git push origin +HEAD", feature).violation
    assert _decide("git push -f", feature).violation is None  # upstream is feat


@pytest.mark.parametrize(
    "setting",
    ["branch.feat.pushRemote", "branch.feat.remote", "remote.pushDefault"],
)
def test_selected_push_remote_refspecs_are_checked(feature, setting):
    """With no remote on the command line git picks one; its refspecs apply."""
    _git(feature, "remote", "add", "review", "https://github.com/gptme/gptme.git")
    _git(feature, "config", setting, "review")
    _git(feature, "config", "remote.review.push", "+HEAD:master")
    assert _decide("git push -f", feature).violation
    assert _decide("git push -f origin", feature).violation is None  # explicit remote


def test_environment_config_overrides_saved_destination(feature):
    """``GIT_CONFIG_COUNT`` settings reach ``git push`` like ``-c`` does."""
    _git(feature, "config", "branch.feat.remote", "origin")
    _git(feature, "config", "branch.feat.merge", "refs/heads/master")
    cmd = (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.default "
        "GIT_CONFIG_VALUE_0=upstream git push -f origin"
    )
    assert _decide(cmd, feature).violation
    assert _decide("git push -f origin", feature).violation is None


@pytest.mark.parametrize(
    "command",
    [
        "PD=upstream git --config-env push.default=PD push -f origin feat",
        "PD=upstream git --config-env=push.default=PD push -f origin feat",
        "export PD=upstream; git --config-env push.default=PD push -f origin",
    ],
)
def test_config_env_is_read_from_the_command_environment(feature, command):
    """``--config-env name=VAR`` takes the value from the command's VAR, which
    the gate's own git subprocess does not have (real git: upstream mode sends
    ``feat`` to the master it tracks)."""
    _track_master(feature, "simple")
    assert _decide(command, feature).violation, command
    plain = command.replace("upstream", "simple")
    assert _decide(plain, feature).violation is None, plain


def test_config_env_from_an_unknown_variable_is_unresolved(feature, monkeypatch):
    monkeypatch.delenv("BOB_SCOPE_NO_SUCH_VAR", raising=False)
    _track_master(feature, "simple")
    cmd = "git --config-env push.default=BOB_SCOPE_NO_SUCH_VAR push -f origin feat"
    decision = _decide(cmd, feature)
    assert decision.violation and "unresolved" in decision.violation


@pytest.mark.parametrize(
    "command",
    [
        "export MODE=upstream; PD=$MODE git --config-env push.default=PD push -f origin feat",
        "MODE=upstream; PD=$(echo $MODE) git --config-env push.default=PD push -f origin feat",
        "PD=`echo upstream` git --config-env=push.default=PD push -f origin feat",
        'PD="$MODE" git --config-env push.default=PD push -f origin feat',
    ],
)
def test_config_env_value_needing_shell_expansion_is_unresolved(
    feature, command, monkeypatch
):
    """The walk keeps ``PD=$MODE`` verbatim; read literally it is not
    ``upstream``, yet the shell hands git ``upstream`` and the push rewrites
    the tracked master."""
    # The unquoted $(...) case is tokenized separately; keep the host's PD
    # from supplying an unrelated fallback value.
    monkeypatch.delenv("PD", raising=False)
    _track_master(feature, "simple")
    decision = _decide(command, feature)
    assert decision.violation and "unresolved" in decision.violation, command


@pytest.mark.parametrize(
    "command",
    [
        "M=simple; git -c push.default=$M push -f origin feat",
        "M=simple; GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.default "
        "GIT_CONFIG_VALUE_0=$M git push -f origin feat",
        "M=simple; GIT_CONFIG_PARAMETERS=push.default=$M git push -f origin feat",
    ],
)
def test_other_config_sources_needing_expansion_are_unresolved(feature, command):
    """Unexpanded command text is not a known Git setting, even when its
    eventual value would be harmless. No shell expansion is executed here."""
    decision = _decide(command, feature)
    assert decision.violation and "unresolved" in decision.violation, command
    # Known literal settings retain the ordinary feature-branch verdict.
    assert _decide(command.replace("$M", "simple"), feature).violation is None


def test_config_env_expanded_spec_is_unresolved_without_force_flag(feature):
    decision = _decide(
        "export KEY=SPEC; export SPEC=simple; "
        "git --config-env push.default=$KEY push origin feat:feat",
        feature,
    )
    assert decision.violation and "unresolved" in decision.violation


def test_config_env_inherited_value_is_already_literal(feature, monkeypatch):
    monkeypatch.setenv("AUTHOR_NAME", "Dev $Tools")
    assert (
        _decide(
            "git --config-env user.name=AUTHOR_NAME push origin feat:feat", feature
        ).violation
        is None
    )


def test_expanded_config_cannot_hide_a_config_forced_push(feature):
    _git(feature, "config", "remote.origin.push", "+HEAD:main")
    decision = _decide('git -c user.name="$USER" push origin', feature)
    assert decision.violation and "unresolved" in decision.violation


def test_force_push_from_not_yet_created_checkout_is_unresolved(feature, tmp_path):
    future = tmp_path / "not-created"
    command = (
        f"git worktree add {future} feat && cd {future} && git push -f origin feat"
    )
    decision = _decide(command, feature)
    assert decision.violation and "unresolved" in decision.violation
    # An explicit destination does not require the future checkout's config.
    assert (
        _decide(command.replace("origin feat", "origin feat:feat"), feature).violation
        is None
    )


def test_option_value_that_looks_like_force_is_not_forcing_when_git_config_fails(
    feature, monkeypatch
):
    """``--push-option --mirror`` is data, so an unreadable config must not
    turn the push into an unresolved forced one."""
    from gptme_action_receipts.hooks import scope_gate

    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if "config" in cmd and any(k.startswith("remote.origin.") for k in cmd):
            raise subprocess.TimeoutExpired(cmd, 2.0)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(scope_gate.subprocess, "run", run)
    for cmd in (
        "git push --push-option --mirror origin feat",
        "git push -o -f origin feat",
    ):
        assert _decide(cmd, feature).violation is None, cmd
    # A real force next to the option value is still denied.
    assert _decide("git push -o x --mirror origin feat", feature).violation


def test_failing_git_config_is_not_read_as_unset(feature, monkeypatch):
    """Only exit 1 means "key unset"; a git error or timeout is unknown."""
    from gptme_action_receipts.hooks import scope_gate

    _track_master(feature, "upstream")
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if "config" in cmd and "push.default" in cmd:
            raise subprocess.TimeoutExpired(cmd, 2.0)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(scope_gate.subprocess, "run", run)
    decision = _decide("git push -f origin feat", feature)
    assert decision.violation and "unresolved" in decision.violation


def test_mirror_without_protected_refs_keeps_repo_only_behaviour(
    feature, tmp_path, monkeypatch
):
    manifest = tmp_path / "plain.yaml"
    manifest.write_text(
        yaml.dump({"violation_action": "block", "scopes": {"force_push_repos": []}})
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert _decide("git push --mirror origin", feature).violation is None


def test_git_syntax_the_gate_need_not_model(feature):
    """Git rejects an attached ``-c`` and takes ``--repo=X master`` as repo
    ``master`` (no refspec), so neither pushes a protected branch, and the
    gate lets both through."""
    _git(feature, "config", "branch.feat.remote", "origin")
    _git(feature, "config", "branch.feat.merge", "refs/heads/master")
    assert _git_rc(feature, "-cpush.default=upstream", "push", "-f", "origin") == 129
    assert (
        _decide("git -cpush.default=upstream push -f origin", feature).violation is None
    )
    result = subprocess.run(
        ["git", "-C", str(feature), "push", "-f", "--repo=origin", "master"],
        capture_output=True,
        text=True,
        # Git's messages are translated; pin them to the untranslated ones.
        env={**os.environ, "LC_ALL": "C", "LANGUAGE": ""},
    )
    # ``master`` is the repository and the current branch is what gets pushed.
    assert "failed to push some refs to 'master'" in result.stderr, result.stderr
    assert "src refspec refs/heads/feat" in result.stderr, result.stderr
    assert _decide("git push -f --repo=origin master", feature).violation is None


@pytest.mark.parametrize("command", ["git push origin", "git push", "git push -f"])
def test_configured_refspec_that_forces_is_judged(feature, command):
    """``remote.origin.push=+HEAD:main`` force-updates main with a bare push."""
    _git(feature, "config", "remote.origin.push", "+HEAD:main")
    assert _decide(command, feature).violation, command


def test_configured_mirror_is_unresolved(feature):
    _git(feature, "config", "remote.origin.mirror", "true")
    assert _decide("git push origin", feature).violation
    assert _decide("git push -f origin", feature).violation


def test_unforced_push_is_untouched_by_protected_refs(feature):
    assert _decide("git push origin", feature).violation is None
    assert _decide("git push --all origin", feature).violation is None
    assert _decide("git push origin master", feature).violation is None


def _track_master(repo: Path, mode: str) -> None:
    _git(repo, "config", "push.default", mode)
    _git(repo, "config", "branch.feat.remote", "origin")
    _git(repo, "config", "branch.feat.merge", "refs/heads/master")


@pytest.mark.parametrize(
    "command",
    [
        "git push -f origin feat",  # git sends a bare name to its upstream
        "git push --force-with-lease origin feat",
        "git push -f origin refs/heads/feat",
        "git push -f origin feat release/1",
    ],
)
@pytest.mark.parametrize("mode", ["upstream", "tracking"])
def test_bare_branch_name_follows_upstream_push_default(feature, mode, command):
    """``push.default=upstream`` with ``feat`` tracking ``origin/master``:
    ``git push -f origin feat`` updates master (checked against real git)."""
    _track_master(feature, mode)
    assert _decide(command, feature).violation is not None, command


def test_bare_branch_name_stays_itself_without_upstream_mode(feature):
    _track_master(feature, "simple")
    assert _decide("git push -f origin feat", feature).violation is None
    _track_master(feature, "upstream")
    _git(feature, "config", "branch.feat.merge", "refs/heads/feat")
    assert _decide("git push -f origin feat", feature).violation is None


@pytest.mark.parametrize(
    "command",
    [
        "git push -f origin feat:heads/main",  # ``heads/main`` is refs/heads/main
        "git push -f origin feat:heads/master",
        "git push origin +feat:heads/release/1.0",
        "git push -f origin heads/main",
    ],
)
def test_short_destination_spelling_is_judged_as_the_branch(feature, command):
    assert _decide(command, feature).violation is not None, command


@pytest.mark.parametrize(
    "command",
    [
        # Real git takes ``check`` as the value of --recurse-submodules, so the
        # remote is origin and the (absent) refspec is the current branch.
        "git push -f --recurse-submodules check origin",
        "git push -f --recurse-submodules on-demand origin",
        "git push -f --recurse check origin",
    ],
)
def test_option_value_is_not_read_as_the_remote(feature, command):
    _git(feature, "symbolic-ref", "HEAD", "refs/heads/master")
    assert _decide(command, feature).violation is not None, command
    _git(feature, "symbolic-ref", "HEAD", "refs/heads/feat")
    assert _decide(command, feature).violation is None, command


def _protect_every_branch(monkeypatch, tmp_path: Path) -> None:
    manifest = tmp_path / "all.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["*"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))


@pytest.mark.parametrize(
    "command",
    [
        "git push -f origin v1:refs/tags/v1",
        "git push -f origin +refs/tags/v1",
    ],
)
def test_tag_destinations_are_not_protected_branches(
    feature, monkeypatch, tmp_path, command
):
    """With every branch protected, an explicit tag update still passes."""
    _protect_every_branch(monkeypatch, tmp_path)
    assert _decide(command, feature).violation is None, command
    assert _decide("git push -f origin feat", feature).violation is not None


@pytest.mark.parametrize(
    "command",
    [
        "git push -f -o --all origin feat",  # --all is the push option's value
        "git push -f --push-option --mirror origin feat",
    ],
)
def test_option_values_are_not_switches(feature, command):
    assert _decide(command, feature).violation is None, command


def test_tags_shorthand_may_be_a_branch(feature, monkeypatch, tmp_path):
    """``tags/x`` is a tag only if the remote has one; otherwise git makes the
    branch ``refs/heads/tags/x``, so it is judged as a branch."""
    _protect_every_branch(monkeypatch, tmp_path)
    assert _decide("git push -f origin feat:tags/release/1", feature).violation


def test_option_value_mirror_does_not_force_an_unforced_push(feature, monkeypatch):
    """``--push-option --mirror`` is an option value, so the push is not
    forced and an unlisted repo must not be blocked for it."""
    manifest = Path(feature).parent / "scope.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["other/repo"],
                    "force_push_protected_refs": ["master"],
                },
            }
        )
    )
    assert (
        _decide("git push --push-option --mirror origin feat", feature).violation
        is None
    )
    assert _decide("git push --mirror origin", feature).violation is not None


def test_heads_prefixed_destination_may_be_a_branch_of_that_name(
    feature, monkeypatch, tmp_path
):
    """If the remote has no ``refs/heads/stable``, ``HEAD:heads/stable``
    updates the branch literally named ``heads/stable``."""
    manifest = tmp_path / "heads.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "force_push_repos": ["*"],
                    "force_push_protected_refs": ["heads/*"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    assert _decide("git push -f origin HEAD:heads/stable", feature).violation
    assert _decide("git push -f origin HEAD:stable", feature).violation is None


@pytest.mark.parametrize(
    ("config", "command"),
    [
        # git maps a bare ``feat`` through remote.origin.push: feat -> master.
        ("+refs/heads/feat:refs/heads/master", "git push origin feat"),
        ("+refs/heads/feat:refs/heads/master", "git push -f origin feat"),
        ("refs/heads/feat:refs/heads/master", "git push -f origin feat"),
        ("refs/heads/feat:refs/heads/master", "git push origin +feat"),
    ],
)
def test_bare_branch_name_is_mapped_through_configured_push(feature, config, command):
    _git(feature, "config", "remote.origin.push", config)
    assert _decide(command, feature).violation is not None, command


def test_configured_push_does_not_touch_explicit_refspecs_or_unforced_pushes(feature):
    _git(feature, "config", "remote.origin.push", "refs/heads/feat:refs/heads/master")
    assert _decide("git push -f origin feat:feat", feature).violation is None
    assert _decide("git push origin feat", feature).violation is None
