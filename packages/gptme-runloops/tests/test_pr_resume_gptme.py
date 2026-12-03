"""Resuming a gptme PR owner by forking its conversation (gptme/gptme-contrib#2692)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
from gptme_runloops import pr_resume, run_item
from gptme_runloops.pr_owner import ROUTE_RESUME, Owner, RouteDecision
from gptme_runloops.pr_resume import (
    ACTION_FRESH,
    ACTION_RESUME,
    resume_argv,
    write_line_delta,
)
from gptme_runloops.run_item import RunItemConfig

OWNER = "run-project-monitoring-20261203101500-owner"
OWNER_LINES = '{"role": "system"}\n{"role": "assistant", "content": "old"}\n'


@dataclass
class Plan:
    runner_argv: list[str] = field(
        default_factory=lambda: ["/fake/run.sh", "--backend", "gptme", "do it"]
    )
    prompt: str = "do it"
    repo: str = "o/r"
    number: str = "7"
    session_id: str = "new-session"


def owner_home(tmp_path: Path) -> Path:
    home = tmp_path / "gptme-logs-owner"
    (home / OWNER).mkdir(parents=True)
    (home / OWNER / "conversation.jsonl").write_text(OWNER_LINES)
    return home


def gptme_owner(home: Path | None) -> Owner:
    return Owner(
        session_id="owner-session",
        harness="gptme",
        resume_id=OWNER,
        logs_home=str(home) if home else None,
    )


def act(owner: Owner, backend: str, tmp_path: Path):
    return pr_resume._act(
        RouteDecision("o/r#7", ROUTE_RESUME, "cache-warm", "sha", owner),
        state_dir=tmp_path / "state",
        message_wait_sec=0,
        backend=backend,
        transcript_dir=None,
        message="",
        deliver=lambda *a: False,
    )


def test_gptme_owner_with_its_conversation_is_resumed(tmp_path) -> None:
    routing = act(gptme_owner(owner_home(tmp_path)), "gptme", tmp_path)
    assert routing.action == ACTION_RESUME
    routing.release()


@pytest.mark.parametrize(
    ("has_home", "backend", "reason"),
    [
        (False, "gptme", "owner-transcript-not-resumable-here"),
        (True, "claude-code", "resume-unsupported-for-backend"),
    ],
)
def test_gptme_owner_runs_fresh_without_state_or_matching_backend(
    tmp_path, has_home, backend, reason
) -> None:
    home = owner_home(tmp_path) if has_home else None
    routing = act(gptme_owner(home), backend, tmp_path)
    assert (routing.action, routing.reason) == (ACTION_FRESH, reason)


def test_resume_argv_forks_gptme_from_the_owner_directory(tmp_path) -> None:
    argv = resume_argv(["run.sh", "p"], OWNER, "o/r#7", gptme_source=tmp_path)
    assert argv[1:3] == ["--gptme-fork-from", str(tmp_path)]
    assert "--claude-args" not in argv
    assert argv[-1].startswith("You are resuming the session") and argv[-1].endswith(
        "p"
    )


def test_line_delta_drops_inherited_lines(tmp_path) -> None:
    fork = tmp_path / "fork.jsonl"
    fork.write_text(OWNER_LINES + '{"role": "user", "content": "new"}\n')
    delta = write_line_delta(fork, 2, tmp_path / "out" / "d.jsonl")
    assert delta.read_text() == '{"role": "user", "content": "new"}\n'


class FakeExecute:
    """Stands in for ``execute_plan``: run.sh copies and continues the owner."""

    def __init__(self, tmp_path: Path, *, starts: bool, exits=(0,)) -> None:
        self.tmp_path, self.starts, self.exits = tmp_path, starts, list(exits)
        self.argvs: list[list[str]] = []

    def __call__(self, plan, item, config, hooks, **kwargs):
        self.argvs.append(plan.runner_argv)
        code = self.exits.pop(0) if self.exits else 0
        trajectory = ""
        if "--gptme-fork-from" in plan.runner_argv and self.starts:
            source = Path(
                plan.runner_argv[plan.runner_argv.index("--gptme-fork-from") + 1]
            )
            fork = self.tmp_path / "gptme-logs-new" / "run-new" / "conversation.jsonl"
            fork.parent.mkdir(parents=True)
            fork.write_text(
                (source / "conversation.jsonl").read_text()
                + '{"role": "user", "content": "new"}\n'
            )
            trajectory = str(fork)
        return SimpleNamespace(
            trajectory_path=trajectory,
            exit_code=code,
            duration_seconds=1,
            counted_failure=code != 0,
            rate_limited=False,
            infra_failure=None,
        )


def execute(tmp_path, monkeypatch, fake: FakeExecute):
    monkeypatch.setattr(run_item, "execute_plan", fake)
    config = RunItemConfig(workspace=tmp_path, state_dir=tmp_path / "state-dir")
    home = owner_home(tmp_path)
    routing = SimpleNamespace(
        action=ACTION_RESUME,
        decision=SimpleNamespace(owner=gptme_owner(home)),
    )
    ran, outcome = run_item._execute_routed(routing, Plan(), object(), config, object())
    return config, home, ran, outcome


def test_gptme_resume_accounts_only_the_new_turns(tmp_path, monkeypatch) -> None:
    fake = FakeExecute(tmp_path, starts=True)
    config, home, ran, outcome = execute(tmp_path, monkeypatch, fake)
    [argv] = fake.argvs
    assert argv[argv.index("--gptme-fork-from") + 1] == str(home / OWNER)
    assert "--gptme-fork-from" in ran.runner_argv
    assert Path(outcome.trajectory_path).read_text() == (
        '{"role": "user", "content": "new"}\n'
    )
    assert Path(outcome.trajectory_path).parent == (
        config.resolved_pr_owner_state_dir / "trajectories"
    )
    assert (home / OWNER / "conversation.jsonl").read_text() == OWNER_LINES


def test_gptme_resume_that_never_starts_falls_back_to_fresh(
    tmp_path, monkeypatch
) -> None:
    fake = FakeExecute(tmp_path, starts=False, exits=[1, 0])
    _, _, ran, outcome = execute(tmp_path, monkeypatch, fake)
    assert ["--gptme-fork-from" in argv for argv in fake.argvs] == [True, False]
    assert "--gptme-fork-from" not in ran.runner_argv
    assert outcome.exit_code == 0


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.parametrize("status", ["success", "rate-limited", "infra-failure"])
def test_unstarted_fork_is_not_accounted(tmp_path, monkeypatch, unreadable, status):
    """An inherited-only or unreadable fork must never reach accounting."""
    fake = FakeExecute(tmp_path, starts=True, exits=[0 if status == "success" else 1])

    def execute_without_new_lines(*args, **kwargs):
        outcome = fake(*args, **kwargs)
        Path(outcome.trajectory_path).write_text(OWNER_LINES)
        outcome.rate_limited = status == "rate-limited"
        outcome.infra_failure = "unavailable" if status == "infra-failure" else None
        return outcome

    if unreadable:
        count_lines = pr_resume.count_lines

        def fail_fork_count(path):
            if path.parent.name == "run-new":
                raise OSError("fork unreadable")
            return count_lines(path)

        monkeypatch.setattr(pr_resume, "count_lines", fail_fork_count)

    _, _, ran, outcome = execute(tmp_path, monkeypatch, execute_without_new_lines)
    assert len(fake.argvs) == 1
    assert "--gptme-fork-from" in ran.runner_argv
    assert outcome.trajectory_path == ""
    assert outcome.exit_code == (0 if status == "success" else 1)
    assert outcome.rate_limited == (status == "rate-limited")
    assert bool(outcome.infra_failure) == (status == "infra-failure")
    fork = tmp_path / "gptme-logs-new" / "run-new" / "conversation.jsonl"
    assert fork.read_text() == OWNER_LINES


def test_unseparated_fork_is_not_accounted(tmp_path, monkeypatch) -> None:
    """A failed delta write must not leave the full fork (owner history) accounted."""

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pr_resume, "write_line_delta", fail)
    fake = FakeExecute(tmp_path, starts=True)
    _, _, ran, outcome = execute(tmp_path, monkeypatch, fake)
    assert "--gptme-fork-from" in ran.runner_argv
    assert outcome.trajectory_path == ""
