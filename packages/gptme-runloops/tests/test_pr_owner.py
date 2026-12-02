"""Owner resolution and routing for PR events (gptme/gptme-contrib#2692)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_runloops import cli, pr_owner
from gptme_runloops.pr_owner import (
    Owner,
    ResumePolicy,
    decide_route,
    owner_from_records,
    owner_session_id,
    route_pr_event,
    session_is_live,
    trailer_session_id,
)
from gptme_sessions.record import SessionRecord

SID = "936cfee9-d0b1-5c7b-af98-05686f5e621e"
OTHER = "3c5be104-a8a6-4137-89ac-00a24f8f44e1"
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
REF = "gptme/gptme-contrib#2709"


def commit(sid: str | None = None, *, sha: str = "a" * 40, parents: int = 1) -> dict:
    message = "fix: thing\n\nbody" + (f"\n\nGit-Session-Id: {sid}" if sid else "")
    return {"sha": sha, "parents": [{}] * parents, "commit": {"message": message}}


def record(tmp_path: Path, **kwargs) -> SessionRecord:
    traj = tmp_path / f"{SID}.jsonl"
    traj.write_text("{}\n")
    fields: dict = {
        "session_id": SID,
        "harness": "claude-code",
        "model": "claude-opus-5-5",
        "timestamp": "2026-12-02T07:58:00+00:00",
        "end_time": "2026-12-02T07:58:00+00:00",
        "trajectory_path": str(traj),
        "context_peak_tokens": 90_000,
        "dispatch_cause": {"kind": "pm-slot", "pr": REF},
    }
    return SessionRecord(**{**fields, **kwargs})


def owner(**kwargs) -> Owner:
    fields: dict = {
        "session_id": SID,
        "harness": "claude-code",
        "ended_at": (NOW - timedelta(minutes=2)).isoformat(),
        "context_peak_tokens": 90_000,
        "resume_id": SID,
    }
    return Owner(**{**fields, **kwargs})


# --- trailers ---


def test_last_trailer_wins_and_labels_are_not_identities():
    msg = f"fix\n\nGit-Session-Id: {OTHER}\nGit-Session-Id: {SID.upper()}\n"
    assert trailer_session_id(msg) == SID
    assert trailer_session_id("fix\n\nGit-Session-Id: 4033") is None
    assert trailer_session_id("fix") is None


def test_latest_pusher_owns_and_merge_commits_are_skipped():
    commits = [commit(OTHER), commit(SID), commit(parents=2)]
    assert owner_session_id(commits) == (SID, "ok")


def test_newer_commit_without_trailer_blocks_the_older_session():
    assert owner_session_id([commit(SID), commit()])[0] is None
    assert owner_session_id([commit(parents=2)])[0] is None


# --- records ---


def test_claude_owner_resumes_by_native_trajectory_id(tmp_path):
    # The run id (session_id) and the native id can differ.
    traj = tmp_path / f"{OTHER}.jsonl"
    traj.write_text("{}\n")
    rec = record(tmp_path, cc_session_uuid=OTHER, trajectory_path=str(traj))
    found = owner_from_records(SID, REF, [rec])
    assert found is not None
    assert (found.resume_id, found.logs_home, found.bound_to_pr) == (OTHER, None, True)
    assert owner_from_records(OTHER, REF, [rec]) is not None


def test_gptme_owner_carries_its_per_run_logs_home(tmp_path):
    conv = tmp_path / f"gptme-logs-{SID}" / f"run-default-{SID}"
    conv.mkdir(parents=True)
    (conv / "conversation.jsonl").write_text("{}\n")
    rec = record(
        tmp_path, harness="gptme", trajectory_path=str(conv / "conversation.jsonl")
    )
    found = owner_from_records(SID, REF, [rec])
    assert found is not None
    assert (found.resume_id, found.logs_home) == (conv.name, str(conv.parent))


def test_codex_owner_resumes_by_rollout_thread_id(tmp_path):
    traj = tmp_path / f"rollout-2026-12-02T07-50-34-{OTHER}.jsonl"
    traj.write_text("{}\n")
    rec = record(tmp_path, harness="codex", trajectory_path=str(traj))
    found = owner_from_records(SID, REF, [rec])
    assert found is not None
    # The thread id, not the run id from the trailer and not the filename stem.
    assert (found.resume_id, found.logs_home) == (OTHER, None)
    decision = _route([rec])
    assert (decision.route, decision.reason) == ("resume", "cache-warm")


@pytest.mark.parametrize(
    "stem", [SID, "rollout-2026-12-02T07-50-34", f"{OTHER}-rollout", f"x-{OTHER}"]
)
def test_unrecognized_codex_trajectory_name_means_no_resume_handle(tmp_path, stem):
    traj = tmp_path / f"{stem}.jsonl"
    traj.write_text("{}\n")
    rec = record(tmp_path, harness="codex", trajectory_path=str(traj))
    assert _route([rec]).reason == "resume-state-missing"


@pytest.mark.parametrize("end_time", [None, "", "not-a-time"])
def test_record_creation_time_is_not_the_end_time(tmp_path, end_time):
    # Created two minutes ago: warm if creation time were mistaken for the end.
    rec = record(tmp_path, end_time=end_time)
    found = owner_from_records(SID, REF, [rec])
    assert found is not None and found.ended_at is None
    decision = _route([rec])
    assert (decision.route, decision.reason) == ("fresh", "owner-end-time-unknown")


def test_creation_time_still_orders_records_without_an_end_time(tmp_path):
    ended = record(tmp_path, end_time="2026-12-02T07:56:00+00:00", model="old")
    unended = record(tmp_path, end_time=None, model="new")
    for rows in ([ended, unended], [unended, ended]):
        found = owner_from_records(SID, REF, rows)
        assert found is not None
        # The newer row wins, and does not borrow the older row's end time.
        assert (found.model, found.ended_at) == ("new", None)


def test_newest_record_wins_and_unrelated_rows_are_ignored(tmp_path):
    old = record(tmp_path, end_time="2026-12-01T00:00:00+00:00", model="old")
    new = record(tmp_path, model="new")
    short = record(tmp_path, session_id="936cfee9", model="short-row")
    found = owner_from_records(SID, REF, [short, new, old])
    assert found is not None and found.model == "new"
    assert owner_from_records(OTHER, REF, [short, new, old]) is None


def test_deleted_trajectory_means_no_resume_handle(tmp_path):
    rec = record(tmp_path, trajectory_path=str(tmp_path / "gone.jsonl"))
    found = owner_from_records(SID, REF, [rec])
    assert found is not None and found.resume_id is None


# --- policy ---


@pytest.mark.parametrize(
    ("kwargs", "live", "policy", "expected"),
    [
        ({}, True, ResumePolicy(), ("message", "owner-running")),
        ({}, False, ResumePolicy(), ("resume", "cache-warm")),
        ({"harness": None}, False, ResumePolicy(), ("fresh", "owner-harness-unknown")),
        (
            {"harness": "grok-build"},
            False,
            ResumePolicy(),
            ("fresh", "harness-cannot-resume"),
        ),
        (
            {"harness": "nope"},
            False,
            ResumePolicy(),
            ("fresh", "harness-cannot-resume"),
        ),
        ({"resume_id": None}, False, ResumePolicy(), ("fresh", "resume-state-missing")),
        (
            {"summarized": True},
            False,
            ResumePolicy(),
            ("fresh", "owner-context-compacted"),
        ),
        (
            {"ended_at": None},
            False,
            ResumePolicy(),
            ("fresh", "owner-end-time-unknown"),
        ),
        # An end time in the future (clock skew) must not read as "warm".
        (
            {"ended_at": (NOW + timedelta(minutes=5)).isoformat()},
            False,
            ResumePolicy(),
            ("fresh", "cold-and-no-measured-threshold"),
        ),
    ],
)
def test_decide_route(kwargs, live, policy, expected):
    assert decide_route(owner(**kwargs), live=live, now=NOW, policy=policy) == expected


@pytest.mark.parametrize(
    ("tokens", "limit", "expected"),
    [
        (10, None, ("fresh", "cold-and-no-measured-threshold")),
        (100, 100, ("resume", "cold-but-short")),
        (101, 100, ("fresh", "cold-and-long")),
        (None, 100, ("fresh", "cold-and-context-size-unknown")),
    ],
)
def test_cold_owner_needs_a_measured_threshold(tokens, limit, expected):
    cold = owner(
        ended_at=(NOW - timedelta(hours=3)).isoformat(), context_peak_tokens=tokens
    )
    policy = ResumePolicy(cold_max_context_tokens=limit)
    assert decide_route(cold, live=False, now=NOW, policy=policy) == expected


# --- liveness ---


def _proc(root: Path, pid: str, argv: list[str], env: dict[str, str]) -> None:
    (root / pid).mkdir(parents=True)
    (root / pid / "cmdline").write_bytes("\0".join(argv).encode())
    (root / pid / "environ").write_bytes(
        "\0".join(f"{k}={v}" for k, v in env.items()).encode()
    )


def test_liveness_counts_agents_not_daemons_they_left_behind(tmp_path):
    _proc(tmp_path, "10", ["adb", "server"], {"AGENT_SESSION_ID": SID})
    assert not session_is_live(SID, tmp_path)
    _proc(tmp_path, "11", ["node", "/usr/bin/claude", "-p"], {"CC_SESSION_ID": SID})
    assert session_is_live(SID, tmp_path)
    assert not session_is_live(OTHER, tmp_path)
    assert not session_is_live(SID, tmp_path / "missing")


def test_liveness_recognizes_python_module_launch(tmp_path):
    # ``python -m gptme`` names the agent third, not in argv[:2].
    _proc(
        tmp_path, "12", ["/usr/bin/python3", "-m", "gptme"], {"AGENT_SESSION_ID": SID}
    )
    assert session_is_live(SID, tmp_path)


def test_liveness_recognizes_wrapper_launch(tmp_path):
    # ``pipx run claude`` / ``npm exec claude`` put the agent third behind a
    # wrapper verb; a live session must not be missed and resumed twice.
    _proc(tmp_path, "13", ["pipx", "run", "claude"], {"CC_SESSION_ID": SID})
    assert session_is_live(SID, tmp_path)
    _proc(tmp_path, "14", ["npm", "exec", "gptme"], {"AGENT_SESSION_ID": OTHER})
    assert session_is_live(OTHER, tmp_path)


# --- gh_json pagination ---


class _Proc:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout


def _gh_stdout(monkeypatch, payload) -> None:
    monkeypatch.setattr(
        pr_owner.subprocess, "run", lambda *a, **k: _Proc(json.dumps(payload))
    )


def test_gh_json_returns_single_object_endpoint(monkeypatch):
    # `--slurp` wraps each page: a single-object endpoint yields [object].
    _gh_stdout(monkeypatch, [{"number": 1}])
    assert pr_owner.gh_json("repos/o/r/pulls/1") == {"number": 1}


def test_gh_json_flattens_list_endpoint_pages(monkeypatch):
    # A list endpoint yields [page, page]; rows are flattened across pages.
    _gh_stdout(monkeypatch, [[{"sha": "a"}], [{"sha": "b"}]])
    assert pr_owner.gh_json("repos/o/r/pulls/1/commits?per_page=100") == [
        {"sha": "a"},
        {"sha": "b"},
    ]


def test_gh_json_single_page_list_endpoint(monkeypatch):
    _gh_stdout(monkeypatch, [[{"sha": "a"}, {"sha": "b"}]])
    assert [c["sha"] for c in pr_owner.gh_json("repos/o/r/pulls/1/commits")] == [
        "a",
        "b",
    ]


def test_gh_json_empty_list_endpoint_is_not_indexed(monkeypatch):
    # A PR with no commits yields `[]`; `pages[0]` must not raise IndexError.
    _gh_stdout(monkeypatch, [])
    assert pr_owner.gh_json("repos/o/r/pulls/1/commits") == []


def test_gh_json_non_json_output_raises_subprocess_error(monkeypatch):
    monkeypatch.setattr(
        pr_owner.subprocess, "run", lambda *a, **k: _Proc("not json at all")
    )
    with pytest.raises(pr_owner.subprocess.SubprocessError, match="non-JSON"):
        pr_owner.gh_json("repos/o/r/pulls/1")


def test_gh_json_missing_binary_raises_subprocess_error(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(pr_owner.subprocess, "run", boom)
    with pytest.raises(pr_owner.subprocess.SubprocessError, match="not found"):
        pr_owner.gh_json("repos/o/r/pulls/1")


# --- end to end ---


def _fetch(commits: list[dict], *, author: str = "Bot", head: str = "a" * 40):
    def fetch(path: str):
        if "/commits" in path:
            return commits
        return {"user": {"login": author}, "head": {"sha": head}}

    return fetch


def _route(records, *, live: bool = False, fetch=None):
    return route_pr_event(
        REF,
        trusted_authors=["bot"],
        load_records=lambda: records,
        now=NOW,
        fetch=fetch or _fetch([commit(SID)]),
        is_live=lambda _sid: live,
    )


def test_warm_owner_routes_to_resume(tmp_path):
    decision = _route([record(tmp_path)])
    assert (decision.route, decision.reason) == ("resume", "cache-warm")
    assert decision.owner is not None and decision.owner.resume_id == SID
    assert json.loads(json.dumps(decision.to_dict()))["owner"]["session_id"] == SID


def test_copied_trailer_on_someone_elses_pr_never_selects_a_session(tmp_path):
    decision = _route(
        [record(tmp_path)], live=True, fetch=_fetch([commit(SID)], author="mallory")
    )
    assert (decision.route, decision.reason, decision.owner) == (
        "fresh",
        "untrusted-pr-author",
        None,
    )


def test_unlisted_head_is_not_attributed(tmp_path):
    decision = _route([record(tmp_path)], fetch=_fetch([commit(SID)], head="b" * 40))
    assert (decision.route, decision.reason) == ("fresh", "head-commit-not-listed")


def test_unrecorded_owner_is_fresh_unless_it_is_running():
    assert _route([]).reason == "owner-session-unrecorded"
    running = _route([], live=True)
    assert running.route == "message"
    assert running.owner == Owner(session_id=SID)


def test_unrelated_dispatch_is_noted(tmp_path):
    decision = _route([record(tmp_path, dispatch_cause=None)])
    assert decision.notes == ["owner was not dispatched for this PR"]


def test_cli_prints_the_decision(tmp_path, monkeypatch):
    sessions = tmp_path / "state" / "sessions"
    sessions.mkdir(parents=True)
    row = record(tmp_path, end_time=datetime.now(timezone.utc).isoformat())
    (sessions / "session-records.jsonl").write_text(json.dumps(row.to_dict()) + "\n")
    monkeypatch.setattr(
        pr_owner.route_pr_event,
        "__kwdefaults__",
        {
            **pr_owner.route_pr_event.__kwdefaults__,
            "fetch": _fetch([commit(SID)]),
            "is_live": lambda _sid: False,
        },
    )
    args = ["pr-owner", REF, "--workspace", str(tmp_path), "--trusted-author", "Bot"]
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["route"] == "resume"
    bad = CliRunner().invoke(cli.main, [*args[:1], "nonsense", *args[2:]])
    assert bad.exit_code == 2


def test_cli_reports_a_missing_gh_as_a_clean_error(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(pr_owner.subprocess, "run", boom)
    args = ["pr-owner", REF, "--workspace", str(tmp_path), "--trusted-author", "Bot"]
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 1, result.output
    assert "GitHub read failed" in result.output
    assert "Traceback" not in result.output


def test_cli_does_not_misreport_a_local_state_error_as_github(tmp_path, monkeypatch):
    from gptme_sessions.store import SessionStore

    monkeypatch.setattr(
        pr_owner.route_pr_event,
        "__kwdefaults__",
        {
            **pr_owner.route_pr_event.__kwdefaults__,
            "fetch": _fetch([commit(SID)]),
            "is_live": lambda _sid: False,
        },
    )

    def boom(self, *a, **k):
        raise FileNotFoundError("state/sessions")

    monkeypatch.setattr(SessionStore, "load_all", boom)
    args = ["pr-owner", REF, "--workspace", str(tmp_path), "--trusted-author", "Bot"]
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 1, result.output
    assert "Local session state unreadable" in result.output
    assert "GitHub read failed" not in result.output
    assert "Traceback" not in result.output
