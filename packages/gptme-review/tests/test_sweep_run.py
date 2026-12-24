"""run_sweep: select, dispatch a reviewer subprocess, classify (writer-port slice 4)."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from gptme_review import sweep_run
from gptme_review.shard import DEFERRED_SENTINEL, EXIT_DEFERRED
from gptme_review.sweep import SweepConfig, SweepHost, sweep_identity
from gptme_review.sweep_outcome import (
    CAPACITY_MARKER,
    QUOTA_MARKER,
    SUPERSEDED_HEAD_MARKER,
    SUPERSEDED_MARKER,
    TOO_LARGE_MARKER,
    UNREADABLE_MARKER,
    record_failure,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
# select_candidates is stubbed, so the host is never touched.
HOST = cast(SweepHost, object())


def _pr(number: int, repo: str = "o/r", **extra: object) -> dict:
    return {"repo": repo, "number": number, "headRefOid": f"h{number}", **extra}


def _config(repos: Sequence[str] = ("o/r",), **kw: Any) -> sweep_run.SweepRunConfig:
    sweep = SweepConfig(
        identity=sweep_identity("PeerBot", "peer"),
        authors=None,
        consensus_upgrade_repos=frozenset(),
    )
    return sweep_run.SweepRunConfig(
        sweep=sweep,
        repos=tuple(repos),
        reviewer_cmd=("reviewer",),
        **kw,
    )


@pytest.fixture
def candidates(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict] | None]:
    by_repo: dict[str, list[dict] | None] = {}

    def fake_select(repo, config, host, now, **_kw):
        return by_repo.get(repo, [])

    monkeypatch.setattr(sweep_run, "select_candidates", fake_select)
    return by_repo


class Runner:
    """Scripted reviewer: (returncode, stdout, stderr) per PR number."""

    def __init__(self, outcomes: dict[int, tuple[int, str, str]]) -> None:
        self.outcomes = outcomes
        self.calls: list[list[str]] = []

    def __call__(self, cmd, timeout):
        self.calls.append(list(cmd))
        rc, out, err = self.outcomes.get(int(cmd[2]), (0, "", ""))
        return subprocess.CompletedProcess(list(cmd), rc, out, err)


def test_reviews_each_candidate_with_the_reviewer_command(candidates):
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner({})
    report = sweep_run.run_sweep(
        _config(reviewer_args=("--verify",)), HOST, now=NOW, runner=runner
    )
    assert runner.calls == [
        ["reviewer", "o/r", "1", "--verify"],
        ["reviewer", "o/r", "2", "--verify"],
    ]
    assert (report.attempted, report.succeeded, report.exit_code) == (2, 2, 0)


def test_default_reviewer_is_the_peer_entry_point():
    cmd = sweep_run.default_reviewer_cmd()
    assert cmd == (sys.executable, "-m", "gptme_review.review")


def test_default_reviewer_deadline_ends_before_the_hard_kill(candidates, monkeypatch):
    monkeypatch.delenv("AI_REVIEW_RUN_TIMEOUT_S", raising=False)
    # The reviewer's own deadline (default 1800s) outlives the sweep's kill; the
    # default reviewer is told to finish inside review_timeout minus a grace.
    candidates["o/r"] = [_pr(1)]
    calls: list[list[str]] = []

    def runner(cmd, timeout):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    config = sweep_run.SweepRunConfig(
        sweep=_config().sweep, repos=("o/r",), review_timeout=900.0
    )
    sweep_run.run_sweep(config, HOST, now=NOW, runner=runner)
    assert calls[0][-2:] == ["--run-timeout", "780"]


def test_env_run_timeout_cap_is_kept_when_shorter(candidates, monkeypatch):
    monkeypatch.setenv("AI_REVIEW_RUN_TIMEOUT_S", "300")
    candidates["o/r"] = [_pr(1)]
    calls: list[list[str]] = []

    def runner(cmd, timeout):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    config = sweep_run.SweepRunConfig(
        sweep=_config().sweep, repos=("o/r",), review_timeout=900.0
    )
    sweep_run.run_sweep(config, HOST, now=NOW, runner=runner)
    assert calls[0][-2:] == ["--run-timeout", "300"]


def test_explicit_run_timeout_is_not_overridden(candidates):
    candidates["o/r"] = [_pr(1)]
    calls: list[list[str]] = []

    def runner(cmd, timeout):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    config = sweep_run.SweepRunConfig(
        sweep=_config().sweep, repos=("o/r",), reviewer_args=("--run-timeout=60",)
    )
    sweep_run.run_sweep(config, HOST, now=NOW, runner=runner)
    assert calls[0].count("--run-timeout") == 0
    assert "--run-timeout=60" in calls[0]


def test_success_is_counted_from_exit_status_not_a_run_ledger(candidates, tmp_path):
    # Alice's shard-ledger note: sharded reviews write no per-review ledger row
    # (llm_review_call skips log_run when a shard label is set), so a clean exit
    # alone must count as success.
    candidates["o/r"] = [_pr(1)]
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, runner=Runner({1: (0, "", "")})
    )
    assert report.succeeded == 1
    assert report.failures == []


def test_deferred_and_superseded_are_not_failures(candidates):
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner(
        {
            1: (EXIT_DEFERRED, "", DEFERRED_SENTINEL),
            2: (2, "", f"{SUPERSEDED_MARKER}\nerror: head moved"),
        }
    )
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert (report.deferred, report.superseded, report.failures) == (1, 1, [])
    assert report.all_failed_class is None
    assert report.exit_code == 0


def test_every_attempt_deferring_on_an_unreadable_pr_exits_nonzero(candidates):
    # The stderr is exactly what review_main prints when gh_json returns None.
    candidates["o/r"] = [_pr(1), _pr(2)]
    unreadable = f"{UNREADABLE_MARKER}\n{DEFERRED_SENTINEL} cannot read o/r#1"
    runner = Runner(
        {1: (EXIT_DEFERRED, "", unreadable), 2: (EXIT_DEFERRED, "", unreadable)}
    )
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert (report.deferred, report.unreadable, report.failures) == (2, 2, [])
    assert report.all_failed_class == "unreadable"
    assert report.exit_code == 1


@pytest.mark.parametrize(
    "failures",
    [
        [(1, "", "boom")],
        [(1, "", TOO_LARGE_MARKER)] * 2,
        [(1, "", QUOTA_MARKER)] * 2,
        [(2, "", CAPACITY_MARKER)] * 2,
        [(1, "", QUOTA_MARKER), (2, "", CAPACITY_MARKER)],
        [(1, "", "boom")] * 2,
    ],
    ids=["singleton", "pr-local", "quota", "capacity", "transient-mix", "systemic"],
)
def test_unreadable_deferrals_mixed_with_failures_stay_loud(candidates, failures):
    # Four unreadable PR reads plus failed reviews must not silence the alarm.
    unreadable = (
        EXIT_DEFERRED,
        "",
        f"{UNREADABLE_MARKER}\n{DEFERRED_SENTINEL} cannot read o/r#1",
    )
    outcomes = dict(enumerate([unreadable] * 4 + failures, start=1))
    candidates["o/r"] = [_pr(n) for n in outcomes]
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=Runner(outcomes))
    assert report.attempted == len(outcomes)
    assert report.unreadable == 4
    assert len(report.failures) == len(failures)
    assert report.all_failed_class == (
        "systemic" if failures == [(1, "", "boom")] * 2 else "unreadable"
    )
    assert report.exit_code == 1


@pytest.mark.parametrize("other", [(0, "", ""), (EXIT_DEFERRED, "", DEFERRED_SENTINEL)])
def test_unreadable_defer_with_a_healthy_outcome_stays_quiet(candidates, other):
    candidates["o/r"] = [_pr(1), _pr(2)]
    report = sweep_run.run_sweep(
        _config(),
        HOST,
        now=NOW,
        runner=Runner(
            {
                1: (
                    EXIT_DEFERRED,
                    "",
                    f"{UNREADABLE_MARKER}\n{DEFERRED_SENTINEL} cannot read o/r#1",
                ),
                2: other,
            }
        ),
    )
    assert report.all_failed_class is None
    assert report.exit_code == 0


def test_unreadable_defer_beside_a_success_or_other_defer_stays_quiet(candidates):
    candidates["o/r"] = [_pr(1), _pr(2), _pr(3)]
    runner = Runner(
        {
            1: (
                EXIT_DEFERRED,
                "",
                f"{UNREADABLE_MARKER}\n{DEFERRED_SENTINEL} cannot read",
            ),
            2: (EXIT_DEFERRED, "", f"{DEFERRED_SENTINEL} wall clock"),
            3: (0, "", ""),
        }
    )
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert report.unreadable == 1
    assert report.all_failed_class is None
    assert report.exit_code == 0


def test_all_failed_systemic_exits_nonzero(candidates):
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner({1: (1, "", "boom"), 2: (1, "", "boom")})
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert report.all_failed_class == "systemic"
    assert report.exit_code == 1
    assert [f["reason"] for f in report.failures] == ["boom", "boom"]


@pytest.mark.parametrize(
    ("outcomes", "klass"),
    [
        ({1: (1, "", "boom")}, "singleton"),
        (
            {
                1: (1, "", f"error: cannot fetch diff\n{TOO_LARGE_MARKER}"),
                2: (1, "", TOO_LARGE_MARKER),
            },
            "pr_local",
        ),
    ],
)
def test_noise_and_pr_local_failures_exit_zero(candidates, outcomes, klass):
    candidates["o/r"] = [_pr(n) for n in outcomes]
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=Runner(outcomes))
    assert report.all_failed_class == klass
    assert report.exit_code == 0


def test_too_large_mentioned_in_output_does_not_strike_a_healthy_head(candidates):
    # A traceback or review text that merely mentions ``too_large`` must not
    # quarantine the head or turn a systemic collapse into ``pr_local``.
    state: dict[str, object] = {}
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner(
        {
            1: (1, "the diff touches too_large handling", "connection reset by peer"),
            2: (1, "", "boom"),
        }
    )
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, failure_state=state, runner=runner
    )
    assert [f["too_large"] for f in report.failures] == [False, False]
    assert report.all_failed_class == "systemic"
    assert report.exit_code == 1
    assert state == {}


def test_consensus_capacity_refusal_exits_zero(candidates):
    # routing refuses before any spend when too few reviewer families are
    # admitted; that is transient, not a broken reviewer.
    refusal = (
        f"{CAPACITY_MARKER}\n"
        "error: only 1 independent reviewer(s) are available, need 2"
    )
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner({1: (2, "", refusal), 2: (2, "", refusal)})
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert [f["capacity"] for f in report.failures] == [True, True]
    assert report.all_failed_class == "capacity"
    assert report.exit_code == 0


def test_capacity_mixed_with_quota_is_transient_mix(candidates):
    refusal = (
        f"{CAPACITY_MARKER}\n"
        "error: only 1 independent reviewer(s) are available, need 2"
    )
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner({1: (2, "", refusal), 2: (1, "", f"{QUOTA_MARKER}\nHTTP 429")})
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert report.all_failed_class == "transient_mix"
    assert report.exit_code == 0


def test_marker_quoted_inside_a_stderr_line_does_not_strike_a_head(candidates):
    # review_main echoes model-derived text on stderr; a finding that quotes
    # the marker constant is not the marker line.
    state: dict[str, object] = {}
    candidates["o/r"] = [_pr(1), _pr(2)]
    quoted = f"dropped (quote not found): TOO_LARGE_MARKER = {TOO_LARGE_MARKER!r}\nerror: publish failed"
    runner = Runner({1: (2, "", quoted), 2: (1, "", "boom")})
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, failure_state=state, runner=runner
    )
    assert [f["too_large"] for f in report.failures] == [False, False]
    assert report.all_failed_class == "systemic"
    assert state == {}


def test_too_large_failure_reason_keeps_the_diagnostic(candidates):
    # The marker precedes the error line, so failure_reason (last stderr line)
    # still reports the size detail or the gh error.
    candidates["o/r"] = [_pr(1)]
    stderr = f"{TOO_LARGE_MARKER}\nerror: reviewable diff is 900KB (gate 600KB)"
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, runner=Runner({1: (2, "", stderr)})
    )
    assert (
        report.failures[0]["reason"] == "error: reviewable diff is 900KB (gate 600KB)"
    )
    assert report.failures[0]["too_large"] is True


def test_quota_breaker_stops_before_the_rest_of_the_queue(candidates):
    candidates["o/r"] = [_pr(n) for n in range(1, 6)]
    runner = Runner({n: (1, "", f"{QUOTA_MARKER}\nHTTP 429") for n in range(1, 6)})
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert report.stop_reason == "quota"
    assert report.attempted == 3
    assert report.all_failed_class == "rate_limited"
    # Quota exhaustion clears on a clock; it must not turn the sweep unit red.
    assert report.exit_code == 0


def test_failure_state_quarantines_struck_out_heads_and_clears_on_success(
    candidates,
):
    state: dict[str, object] = {}
    for _ in range(3):
        record_failure(state, _pr(1), NOW)
    record_failure(state, _pr(2), NOW)
    candidates["o/r"] = [_pr(1), _pr(2), _pr(3)]
    runner = Runner({3: (1, "", "model returned unparseable output")})
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, failure_state=state, runner=runner
    )
    assert report.quarantined == ["o/r#1"]
    assert [c[2] for c in runner.calls] == ["2", "3"]
    assert "o/r#2" not in state  # cleared by the success
    assert state["o/r#3"]["count"] == 1  # type: ignore[index]


def test_provider_failures_do_not_strike_the_head(candidates):
    # A quota or transport failure says nothing about the diff; recording it
    # would quarantine healthy heads during an outage.
    state: dict[str, object] = {}
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner(
        {1: (1, "", f"{QUOTA_MARKER}\nHTTP 429"), 2: (1, "", "connection reset")}
    )
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, failure_state=state, runner=runner
    )
    assert len(report.failures) == 2
    assert state == {}


def test_unreviewable_and_max_reviews_trim_the_queue(candidates):
    candidates["o/r"] = [_pr(1, unreviewable=True), _pr(2), _pr(3), _pr(4)]
    runner = Runner({})
    report = sweep_run.run_sweep(_config(max_reviews=2), HOST, now=NOW, runner=runner)
    assert [c[2] for c in runner.calls] == ["2", "3"]
    assert report.selected == 2


def test_listing_failure_on_every_repo_exits_nonzero(candidates):
    candidates["a/b"] = None
    candidates["c/d"] = None
    report = sweep_run.run_sweep(_config(repos=("a/b", "c/d")), HOST, now=NOW)
    assert report.listing_failures == ["a/b", "c/d"]
    assert report.exit_code == 1


def test_timeout_is_a_failure_not_a_crash(candidates):
    candidates["o/r"] = [_pr(1)]

    def runner(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert report.failures[0]["reason"] == "reviewer timed out"


def test_deadline_stops_admission_after_the_first_review(candidates):
    candidates["o/r"] = [_pr(1), _pr(2)]
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    report = sweep_run.run_sweep(
        _config(review_timeout=60, deadline_secs=120),
        HOST,
        now=NOW,
        runner=Runner({}),
        clock=lambda: next(ticks, 100.0),
    )
    assert report.attempted == 1
    assert report.stop_reason == "deadline"


def test_cli_requires_an_identity(monkeypatch, capsys):
    monkeypatch.delenv(sweep_run.LOGIN_ENV, raising=False)
    monkeypatch.delenv(sweep_run.NAMESPACE_ENV, raising=False)
    assert sweep_run.main(["--repos", "o/r"]) == 2
    assert "no default reviewer identity" in capsys.readouterr().err


def _capture_config(monkeypatch):
    monkeypatch.setenv(sweep_run.LOGIN_ENV, "PeerBot")
    monkeypatch.setenv(sweep_run.NAMESPACE_ENV, "peer")
    seen = {}

    def fake(config, host, *, failure_state=None, **kw):
        seen["config"] = config
        seen["state"] = failure_state
        return sweep_run.SweepRunReport()

    monkeypatch.setattr(sweep_run, "run_sweep", fake)
    return seen


def test_cli_is_a_dry_run_without_post(tmp_path, monkeypatch, capsys):
    seen = _capture_config(monkeypatch)
    path = tmp_path / "state.json"
    original = '{"o/r#1": {"count": 1}}'
    path.write_text(original)
    assert sweep_run.main(["--repos", "o/r", "--failure-state", str(path)]) == 0
    assert seen["config"].reviewer_args == ("--dry-run",)
    # The state is read so quarantine/backoff match a real sweep...
    assert seen["state"] == {"o/r#1": {"count": 1}}
    # ...but a dry run never writes it.
    assert path.read_text() == original
    assert "dry run" in capsys.readouterr().err


def test_cli_post_publishes(tmp_path, monkeypatch, capsys):
    seen = _capture_config(monkeypatch)
    path = tmp_path / "state.json"
    assert (
        sweep_run.main(["--repos", "o/r", "--post", "--failure-state", str(path)]) == 0
    )
    assert seen["config"].reviewer_args == ()
    assert seen["state"] == {}
    assert "dry run" not in capsys.readouterr().err


def test_review_request_overrides_quarantine(candidates):
    state: dict[str, object] = {}
    for _ in range(3):
        record_failure(state, _pr(1), NOW)
    candidates["o/r"] = [_pr(1, requested_by="Maintainer")]
    runner = Runner({})
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, failure_state=state, runner=runner
    )
    assert report.quarantined == []
    assert report.succeeded == 1


@pytest.mark.parametrize("content", [b"", b'{"o/r#1": {"fail', b'{"a": "\xc3'])
def test_unreadable_failure_state_starts_empty(tmp_path, capsys, content):
    # A run killed mid-write must not stop every later sweep.
    path = tmp_path / "state.json"
    path.write_bytes(content)
    assert sweep_run._load_state(path) == {}
    assert "ignoring unreadable" in capsys.readouterr().err


def test_quota_phrase_in_review_text_does_not_count_as_rate_limited(candidates):
    # stdout is the review text: a PR about rate limiting must not look like a
    # quota failure, inflate the breaker, or class the run ``rate_limited``.
    candidates["o/r"] = [_pr(1), _pr(2)]
    runner = Runner(
        {
            1: (1, "we document the HTTP 429 rate limit", "connection reset by peer"),
            2: (1, "", "boom"),
        }
    )
    report = sweep_run.run_sweep(_config(), HOST, now=NOW, runner=runner)
    assert [f["rate_limited"] for f in report.failures] == [False, False]
    assert report.all_failed_class == "systemic"


def test_state_is_saved_when_the_sweep_raises(tmp_path, monkeypatch, capsys):
    # Strikes recorded before an unexpected runner exception must survive; a lost
    # ledger re-reviews heads that should be quarantined.
    path = tmp_path / "state.json"
    path.write_text("{}")
    monkeypatch.setenv(sweep_run.LOGIN_ENV, "PeerBot")
    monkeypatch.setenv(sweep_run.NAMESPACE_ENV, "peer")

    def boom(config, host, *, failure_state=None, **kw):
        assert failure_state is not None
        failure_state["o/r#1"] = {"count": 1}
        raise OSError("reviewer command missing")

    monkeypatch.setattr(sweep_run, "run_sweep", boom)
    with pytest.raises(OSError):
        sweep_run.main(["--repos", "o/r", "--post", "--failure-state", str(path)])
    assert sweep_run._load_state(path) == {"o/r#1": {"count": 1}}


def test_save_state_replaces_atomically(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("stale")
    sweep_run._save_state(path, {"k": 1})
    assert sweep_run._load_state(path) == {"k": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_save_state_creates_the_parent_directory(tmp_path):
    # A --failure-state path in a directory that does not exist yet must not
    # turn the finally-block save into an uncaught FileNotFoundError.
    path = tmp_path / "state" / "nested" / "state.json"
    sweep_run._save_state(path, {"k": 1})
    assert sweep_run._load_state(path) == {"k": 1}


@pytest.mark.parametrize(
    "echo",
    [
        f"  dropped (quote not found in a.py): '{SUPERSEDED_HEAD_MARKER}'",
        f"  dropped (quote not found in a.py): '{SUPERSEDED_MARKER}'",
        f"  dropped (quote not found in a.py): '{QUOTA_MARKER}'",
        "  verifier dropped (x): a.py:1 retries on HTTP 429 and the rate limit",
        "  suppressed: only 1 independent reviewer(s) are available",
    ],
)
@pytest.mark.parametrize("marker_on_stdout", [False, True])
def test_echoed_finding_text_does_not_reclassify_a_failure(
    candidates, echo, marker_on_stdout
):
    """#2693: model-derived text must not hide a systemic collapse."""
    state: dict[str, object] = {}
    candidates["o/r"] = [_pr(1), _pr(2)]
    # A dry-run review body on stdout may hold a marker on a line of its own.
    stdout = f"{SUPERSEDED_MARKER}\n{QUOTA_MARKER}\n" if marker_on_stdout else ""
    failed = (2, stdout, f"{echo}\nerror: publish failed")
    report = sweep_run.run_sweep(
        _config(),
        HOST,
        now=NOW,
        failure_state=state,
        runner=Runner({1: failed, 2: failed}),
    )
    assert report.superseded == 0
    assert [(f["rate_limited"], f["capacity"]) for f in report.failures] == [
        (False, False),
        (False, False),
    ]
    assert report.all_failed_class == "systemic"
    assert report.exit_code == 1


def test_marker_on_stdout_with_blank_stderr_is_not_trusted(candidates):
    candidates["o/r"] = [_pr(1), _pr(2)]
    failed = (1, f"{QUOTA_MARKER}\n{CAPACITY_MARKER}\n{TOO_LARGE_MARKER}\n", "")
    report = sweep_run.run_sweep(
        _config(), HOST, now=NOW, runner=Runner({1: failed, 2: failed})
    )
    assert report.all_failed_class == "systemic"
