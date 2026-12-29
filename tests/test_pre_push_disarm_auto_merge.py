"""A plain ``git push`` to a gptme/gptme PR branch is refused while the PR is
queued or armed by someone else, and otherwise disarms auto-merge first. On a
machine that asks for it, the pusher's own ready PR also goes back to draft."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "dotfiles" / ".config" / "git" / "hooks" / "pre-push"
SCRIPT = ROOT / "scripts" / "hooks" / "disarm_auto_merge.py"
FORK = "git@github.com:SomeAgent/gptme.git"
ZERO = "0" * 40
SHA = "a" * 40
LINE = f"refs/heads/fix/x {SHA} refs/heads/fix/x {ZERO}\n"


def _fake_gh(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >> "$GH_LOG"
case "$1" in
    api)
        case "$2" in
            graphql)
                case "$*" in
                    *viewerDidAuthor*) printf '%s' "$OWN_READY"; exit "${OWN_RC:-0}" ;;
                esac
                printf '%s' "$QUEUE_ENTRY"; exit "${QUEUE_RC:-0}"
                ;;
            user) printf 'me\\n'; exit "${USER_RC:-0}" ;;
            *) printf '%s' "$PR_NUMBERS"; exit "${LOOKUP_RC:-0}" ;;
        esac
        ;;
    pr)
        case "$2" in
            view)
                printf '%s' "${ARMED_BY-me}"
                exit "${VIEW_RC:-0}"
                ;;
            merge) exit "${DISABLE_RC:-0}" ;;
            ready) exit "${READY_RC:-0}" ;;
        esac
        ;;
esac
"""
    )
    gh.chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("")
    return {
        **os.environ,
        # The machine's own pre-push settings must not reach the hook.
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GH_LOG": str(tmp_path / "gh.log"),
        "PR_NUMBERS": "42\n",
    }


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "gh.log"
    return log.read_text().splitlines() if log.exists() else []


def _run(env: dict[str, str], url: str = FORK, stdin: str = LINE):
    return subprocess.run(
        [str(SCRIPT), "origin", url],
        input=stdin,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "url",
    [
        FORK,
        "https://github.com/gptme/gptme",
        "ssh://git@github.com/gptme/gptme.git",
    ],
)
def test_open_pr_is_disarmed(tmp_path: Path, url: str) -> None:
    result = _run(_fake_gh(tmp_path), url)
    assert result.returncode == 0, result.stderr
    # The GraphQL query argument is single-line, so each call is one log line.
    lookup, queue, view, whoami, disable = _calls(tmp_path)
    assert ":fix/x" in lookup
    assert "mergeQueueEntry" in queue and "number=42" in queue
    assert view.startswith("pr view 42 --repo gptme/gptme --json autoMergeRequest")
    assert whoami == "api user --jq .login"
    assert disable == "pr merge 42 --repo gptme/gptme --disable-auto"


def test_unarmed_pr_passes_without_a_disable(tmp_path: Path) -> None:
    """An unarmed PR (e.g. a draft) must not fail `--disable-auto` and refuse the push."""
    result = _run({**_fake_gh(tmp_path), "ARMED_BY": ""})
    assert result.returncode == 0, result.stderr
    assert not any("--disable-auto" in c for c in _calls(tmp_path))


def test_branch_without_an_open_pr_passes(tmp_path: Path) -> None:
    env = {**_fake_gh(tmp_path), "PR_NUMBERS": ""}
    assert _run(env).returncode == 0
    assert len(_calls(tmp_path)) == 1


def test_queued_pr_refuses_the_push_untouched(tmp_path: Path) -> None:
    result = _run({**_fake_gh(tmp_path), "QUEUE_ENTRY": '{"id":"MQE_x"}'})
    assert result.returncode == 1
    assert "is in the merge queue" in result.stderr
    assert not any("--disable-auto" in c for c in _calls(tmp_path))


@pytest.mark.parametrize("armed_by", ["someone-else", "?"])
def test_pr_armed_by_someone_else_refuses_the_push_untouched(
    tmp_path: Path, armed_by: str
) -> None:
    result = _run({**_fake_gh(tmp_path), "ARMED_BY": armed_by})
    assert result.returncode == 1
    assert f"armed by {armed_by}" in result.stderr
    assert not any("--disable-auto" in c for c in _calls(tmp_path))


@pytest.mark.parametrize(
    ("url", "stdin"),
    [
        ("git@github.com:gptme/gptme-contrib.git", LINE),
        ("/tmp/local/gptme", LINE),
        (FORK, f"refs/heads/master {SHA} refs/heads/master {SHA}\n"),
        (FORK, f"(delete) {ZERO} refs/heads/fix/x {SHA}\n"),
        (FORK, f"refs/tags/v1 {SHA} refs/tags/v1 {ZERO}\n"),
    ],
)
def test_other_pushes_pass_untouched(tmp_path: Path, url: str, stdin: str) -> None:
    env = {**_fake_gh(tmp_path), "LOOKUP_RC": "1", "DISABLE_RC": "1"}
    assert _run(env, url, stdin).returncode == 0
    assert _calls(tmp_path) == []


@pytest.mark.parametrize(
    ("failure", "calls"),
    [("LOOKUP_RC", 1), ("QUEUE_RC", 2), ("USER_RC", 4), ("DISABLE_RC", 6)],
)
def test_failure_refuses_the_push(tmp_path: Path, failure: str, calls: int) -> None:
    result = _run({**_fake_gh(tmp_path), failure: "1"})
    assert result.returncode == 1
    assert "push refused" in result.stderr
    assert len(_calls(tmp_path)) == calls  # a failed disable is retried once


def _run_global_hook(tmp_path: Path, **fake: str):
    """Push one commit of a scratch repo through the real ``pre-push`` hook."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "config", "user.email", "t@t"], check=True)
    subprocess.run([*git, "config", "user.name", "t"], check=True)
    (repo / "f").write_text("x\n")
    subprocess.run([*git, "add", "f"], check=True)
    subprocess.run([*git, "commit", "--no-verify", "-qm", "f"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    env = {
        **_fake_gh(tmp_path),
        **fake,
        # Keep the real worktree guard's claims out of the live workspace.
        "COORDINATION_DB": str(tmp_path / "coord.db"),
        "AGENT_WORKSPACE": str(tmp_path),
    }
    return subprocess.run(
        [str(HOOK), "origin", FORK],
        cwd=repo,
        input=f"refs/heads/fix/x {sha} refs/heads/fix/x {ZERO}\n",
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(("disable_rc", "expected"), [("0", 0), ("1", 1)])
def test_global_hook_runs_the_disarm(
    tmp_path: Path, disable_rc: str, expected: int
) -> None:
    result = _run_global_hook(tmp_path, DISABLE_RC=disable_rc)
    assert result.returncode == expected, result.stdout + result.stderr
    assert "pr merge 42 --repo gptme/gptme --disable-auto" in _calls(tmp_path)


def test_global_hook_refuses_a_pr_armed_by_someone_else(tmp_path: Path) -> None:
    result = _run_global_hook(tmp_path, ARMED_BY="someone-else")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "armed by someone-else" in result.stderr
    assert not any("--disable-auto" in c for c in _calls(tmp_path))


def test_global_hook_refuses_a_queued_pr(tmp_path: Path) -> None:
    result = _run_global_hook(tmp_path, QUEUE_ENTRY='{"id":"MQE_x"}')
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is in the merge queue" in result.stderr
    assert not any("--disable-auto" in c for c in _calls(tmp_path))


REDRAFT = "pr ready 42 --undo --repo gptme/gptme"


def _redraft_env(tmp_path: Path, **fake: str) -> dict[str, str]:
    env = {**_fake_gh(tmp_path), "ARMED_BY": "", "OWN_READY": "true", **fake}
    Path(env["GIT_CONFIG_GLOBAL"]).write_text(
        "[pre-push]\n\tredraftOwnPr = true\n", encoding="utf-8"
    )
    return env


def test_own_ready_pr_goes_back_to_draft(tmp_path: Path) -> None:
    result = _run(_redraft_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path)[-1] == REDRAFT
    assert "scripts/github/ready-own-drafts.py" in result.stderr
    assert "On machines without a draft-readiness runner:" in result.stderr
    assert "gh pr ready 42 --repo gptme/gptme" in result.stderr


def test_a_draft_or_someone_elses_pr_is_left_alone(tmp_path: Path) -> None:
    result = _run(_redraft_env(tmp_path, OWN_READY="false"))
    assert result.returncode == 0, result.stderr
    assert REDRAFT not in _calls(tmp_path)
    assert result.stderr == ""


def test_machines_that_did_not_ask_keep_their_prs_ready(tmp_path: Path) -> None:
    env = {**_fake_gh(tmp_path), "ARMED_BY": "", "OWN_READY": "true"}
    assert _run(env).returncode == 0
    assert REDRAFT not in _calls(tmp_path)


@pytest.mark.parametrize("failure", ["OWN_RC", "READY_RC"])
def test_a_failed_redraft_does_not_stop_the_push(tmp_path: Path, failure: str) -> None:
    result = _run(_redraft_env(tmp_path, **{failure: "1"}))
    assert result.returncode == 0, result.stderr
    assert "could not put gptme/gptme#42 back in draft" in result.stderr


def test_a_refused_push_leaves_the_pr_ready(tmp_path: Path) -> None:
    result = _run(_redraft_env(tmp_path, QUEUE_ENTRY='{"id":"MQE_x"}'))
    assert result.returncode == 1
    assert REDRAFT not in _calls(tmp_path)


OTHER = "git@github.com:gptme/gptme-other.git"


def _other_env(tmp_path: Path, **fake: str) -> dict[str, str]:
    env = _redraft_env(tmp_path, **fake)
    with open(env["GIT_CONFIG_GLOBAL"], "a", encoding="utf-8") as config:
        config.write("\tredraftRepo = gptme/unrelated\n")
        config.write("\tredraftRepo = gptme/gptme-other\n")
    return env


def test_a_configured_repo_only_gets_its_ready_pr_redrafted(tmp_path: Path) -> None:
    result = _run(_other_env(tmp_path), url=OTHER)
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert "repos/gptme/gptme-other/pulls -f head=gptme:fix/x" in calls[0]
    assert calls[-1] == "pr ready 42 --undo --repo gptme/gptme-other"
    assert len(calls) == 3  # no merge-queue or auto-merge question


@pytest.mark.parametrize("failure", ["LOOKUP_RC", "OWN_RC", "READY_RC"])
def test_a_configured_repo_never_has_a_push_refused(
    tmp_path: Path, failure: str
) -> None:
    result = _run(_other_env(tmp_path, **{failure: "1"}), url=OTHER)
    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr


def test_a_repo_nobody_configured_is_left_alone(tmp_path: Path) -> None:
    assert _run(_redraft_env(tmp_path), url=OTHER).returncode == 0
    assert _calls(tmp_path) == []


def test_a_configured_repo_needs_redrafting_switched_on(tmp_path: Path) -> None:
    env = _other_env(tmp_path)
    config = Path(env["GIT_CONFIG_GLOBAL"])
    config.write_text(config.read_text().replace("= true", "= false"))
    assert _run(env, url=OTHER).returncode == 0
    assert _calls(tmp_path) == []
