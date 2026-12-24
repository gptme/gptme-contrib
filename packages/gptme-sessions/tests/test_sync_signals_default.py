"""``sync`` extracts trajectory signals by default (gptme-contrib#3331 item 3)."""

from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("extra_args", "extracts"),
    [([], True), (["--signals"], True), (["--no-signals"], False)],
)
def test_sync_extracts_signals_by_default(
    tmp_path: Path, monkeypatch, extra_args: list[str], extracts: bool
):
    """Plain ``sync`` fills duration, tokens and model (gptme-contrib#3331 item 3)."""
    import sys

    from gptme_sessions.cli import main
    from gptme_sessions import SessionStore

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n")
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])
    calls: list[Path] = []

    def fake_extract(path: Path) -> dict:
        calls.append(Path(path))
        return {
            "productive": True,
            "session_duration_s": 4258,
            "deliverables": [],
            "usage": {"model": "deepseek-v4.1-flash", "input_tokens": 748, "output_tokens": 373},
        }

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", fake_extract)
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gptme-sessions",
            "--sessions-dir",
            str(sessions_dir),
            "sync",
            "--harness",
            "claude-code",
            *extra_args,
        ],
    )
    assert main() == 0

    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    if extracts:
        assert calls == [fake_file]
        assert record.duration_seconds == 4258
        assert record.input_tokens == 748
        assert record.output_tokens == 373
        assert record.model == "deepseek-v4.1-flash"
        assert record.outcome == "productive"
    else:
        assert calls == []
        assert record.duration_seconds == 0
        assert record.input_tokens is None


def test_default_sync_refreshes_session_that_grew_after_first_sync(tmp_path: Path, monkeypatch):
    """A session synced mid-run must pick up its final numbers on a later sync.

    Greptile P1 on gptme-contrib#3334: default sync reads in-progress files, and
    a record with a known (non-``unknown``) outcome and filled usage never
    re-extracted, so the partial snapshot stayed frozen.
    """
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n")
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    snapshots = iter(
        [
            {
                "productive": False,
                "session_duration_s": 5,
                "deliverables": [],
                "usage": {"model": "m", "input_tokens": 10, "output_tokens": 5},
            },
            {
                "productive": True,
                "session_duration_s": 900,
                "deliverables": [],
                "usage": {"model": "m", "input_tokens": 4000, "output_tokens": 2000},
            },
        ]
    )
    calls: list[int] = []

    def fake_extract(path: Path) -> dict:
        calls.append(len(calls) + 1)
        return next(snapshots)

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", fake_extract)
    sessions_dir = tmp_path / "sessions"
    argv = [
        "gptme-sessions",
        "--sessions-dir",
        str(sessions_dir),
        "sync",
        "--harness",
        "claude-code",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 0
    (partial,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert calls == [1]  # exactly one extraction, and it applied the first snapshot
    assert partial.duration_seconds == 5
    assert partial.outcome != "productive"

    fake_file.write_text("{}\n{}\n")  # the session kept writing
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 0
    (final,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert calls == [1, 2]  # the second sync re-extracted and applied snapshot two
    assert final.duration_seconds == 900
    assert final.input_tokens == 4000
    assert final.output_tokens == 2000
    assert final.outcome == "productive"


def test_default_sync_keeps_post_session_foreign_exclusions(tmp_path: Path, monkeypatch):
    """A later sync must not re-add another session's commits (P1 on #3334).

    ``post_session`` drops trajectory commits whose ``Git-Session-Id`` trailer
    names a sibling session. ``sync`` sees only the raw trajectory (no trailer
    data), so the exclusion has to be persisted on the record and honoured by
    the refresh path.
    """
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n")
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])

    foreign_sha = "def4567890abcdef1234567890abcdef1234567"
    foreign = f"docs: sibling ({foreign_sha[:10]})"

    sessions_dir = tmp_path / "sessions"
    SessionStore(sessions_dir=sessions_dir).rewrite(
        [
            SessionRecord(
                session_id="21e9",
                harness="claude-code",
                model="claude-sonnet-5-5",
                outcome="noop",
                duration_seconds=1500,
                cost_usd=0.0,
                trajectory_path=str(fake_file),
                trajectory_revision="dev:0:0:0",
                foreign_deliverables=[foreign],
                # Credited by an older sync, before the exclusion was persisted.
                deliverables=[foreign],
            )
        ]
    )

    def fake_extract(path: Path) -> dict:
        return {
            "productive": True,
            "session_duration_s": 1600,
            "deliverables": [foreign],
            "deliverable_details": [{"value": foreign, "kind": "commit"}],
            "git_commits": [foreign],
            "file_writes": [],
            "usage": {"model": "claude-sonnet-5-5", "input_tokens": 10, "output_tokens": 5},
        }

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", fake_extract)
    monkeypatch.setattr(
        sys,
        "argv",
        ["gptme-sessions", "--sessions-dir", str(sessions_dir), "sync", "--harness", "claude-code"],
    )
    assert main() == 0

    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert foreign not in record.deliverables
    assert foreign_sha not in record.deliverables
    assert record.deliverables == []  # the stale credit is pruned, not just skipped
    assert foreign not in [d["value"] for d in record.deliverable_details]
    # The noop was the corrected outcome; the only "productive" evidence was
    # the sibling's commit, so refresh must not flip it back.
    assert record.outcome == "noop"
    # claude-code's observed zero cost is real data, not Pi's legacy coercion.
    assert record.cost_usd == 0.0


def test_regrade_keeps_foreign_only_noop(tmp_path: Path, monkeypatch):
    """``regrade`` must not flip a sibling-only noop back to productive.

    ``post_session`` corrected the outcome because the only productive evidence
    was a commit owned by another session. Re-extraction still sees that commit,
    so regrade has to strip the persisted exclusion before choosing an outcome.
    """
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main
    from gptme_sessions.record import SessionRecord

    traj = tmp_path / "session.jsonl"
    traj.write_text("{}\n")
    foreign_sha = "def4567890abcdef1234567890abcdef1234567"
    foreign = f"docs: sibling ({foreign_sha[:10]})"
    sessions_dir = tmp_path / "sessions"
    SessionStore(sessions_dir=sessions_dir).rewrite(
        [
            SessionRecord(
                session_id="21e9",
                harness="claude-code",
                model="claude-sonnet-5-5",
                outcome="noop",
                trajectory_path=str(traj),
                foreign_deliverables=[foreign],
            )
        ]
    )
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path",
        lambda path: {
            "productive": True,
            "session_duration_s": 60,
            "deliverables": [foreign],
            "deliverable_details": [{"value": foreign, "kind": "commit"}],
            "git_commits": [foreign],
            "file_writes": [],
            "error_count": 0,
            "retry_count": 0,
            "tool_calls": {},
            "inferred_category": "code",
        },
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gptme-sessions",
            "--sessions-dir",
            str(sessions_dir),
            "regrade",
            "--outcome",
            "all",
        ],
    )
    assert main() == 0
    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert record.outcome == "noop"
    assert record.deliverables == []


def test_exclusion_matches_different_abbrev_lengths():
    """A stored 10-char prefix still drops the same commit at git's 7-char abbrev."""
    from gptme_sessions.repo_commits import strip_excluded_deliverables

    excluded = ["docs: sibling (def4567890)"]
    extracted = "docs: sibling (def4567)"
    other = "docs: own (abc1234567)"
    filtered = strip_excluded_deliverables(
        excluded,
        {
            "productive": True,
            "deliverables": [extracted, other],
            "git_commits": [extracted, other],
            "deliverable_details": [
                {"value": extracted, "kind": "commit"},
                {"value": other, "kind": "commit"},
            ],
            "file_writes": [],
            "error_count": 0,
            "retry_count": 0,
            "tool_calls": {},
            "inferred_category": "code",
        },
    )
    assert extracted not in filtered["deliverables"]
    assert extracted not in filtered["git_commits"]
    assert filtered["deliverables"] == [other]
    assert filtered["productive"] is True

    # The other direction: stored 7-char, re-extracted 10-char.
    reverse = strip_excluded_deliverables(
        ["docs: sibling (def4567)"],
        {
            "productive": True,
            "deliverables": ["docs: sibling (def4567890)"],
            "git_commits": ["docs: sibling (def4567890)"],
            "deliverable_details": [{"value": "docs: sibling (def4567890)", "kind": "commit"}],
            "file_writes": [],
            "error_count": 0,
            "retry_count": 0,
            "tool_calls": {},
            "inferred_category": "code",
        },
    )
    assert reverse["deliverables"] == []
    assert reverse["git_commits"] == []
    assert reverse["productive"] is False


def _sync_argv(sessions_dir: Path) -> list[str]:
    return [
        "gptme-sessions",
        "--sessions-dir",
        str(sessions_dir),
        "sync",
        "--harness",
        "claude-code",
    ]


def test_default_sync_lets_final_source_totals_replace_partial_estimates(
    tmp_path: Path, monkeypatch
):
    """A final result that reports less than the running estimate must win.

    AI-review P1 on #3334: Claude Code usage is summed per assistant event while
    the session runs (ten events at 72825 cache-read tokens -> 728250), and the
    appended final result reports the authoritative 223757. A max-counter
    refresh keeps the inflated partial value forever.
    """
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n")
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])
    snapshots = iter(
        [
            {
                "productive": False,
                "session_duration_s": 5,
                "deliverables": [],
                "usage": {"model": "m", "cache_read_tokens": 728250, "output_tokens": 50},
            },
            {
                "productive": False,
                "session_duration_s": 9,
                "deliverables": [],
                "usage": {"model": "m", "cache_read_tokens": 223757, "output_tokens": 40},
            },
        ]
    )
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", lambda path: next(snapshots))
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(sys, "argv", _sync_argv(sessions_dir))
    assert main() == 0
    (partial,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert partial.cache_read_tokens == 728250

    fake_file.write_text("{}\n{}\n")
    monkeypatch.setattr(sys, "argv", _sync_argv(sessions_dir))
    assert main() == 0
    (final,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert final.cache_read_tokens == 223757
    assert final.output_tokens == 40


def test_sync_keeps_annotated_usage_over_source(tmp_path: Path, monkeypatch):
    """An operator-annotated field survives source-authoritative refresh."""
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])
    sessions_dir = tmp_path / "sessions"
    SessionStore(sessions_dir=sessions_dir).rewrite(
        [
            SessionRecord(
                session_id="21e9",
                harness="claude-code",
                token_count=999,
                outcome="noop",
                trajectory_path=str(fake_file),
                trajectory_revision="dev:0:0:0",
                annotated_fields=["token_count"],
            )
        ]
    )
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path",
        lambda path: {"productive": False, "deliverables": [], "usage": {"total_tokens": 5}},
    )
    monkeypatch.setattr(sys, "argv", _sync_argv(sessions_dir))
    assert main() == 0
    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert record.token_count == 999


def test_annotate_add_deliverable_lifts_matching_foreign_exclusion(tmp_path: Path, monkeypatch):
    """An explicit ``--add-deliverable`` overrides the ownership exclusion.

    AI-review P2 on #3334: the exclusion stayed on the record, so the next
    sync/regrade pruned the operator's deliverable again.
    """
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main
    from gptme_sessions.record import SessionRecord

    sessions_dir = tmp_path / "sessions"
    foreign = "docs: sibling (def4567890)"
    unrelated = "docs: other (abc1234567)"
    SessionStore(sessions_dir=sessions_dir).rewrite(
        [
            SessionRecord(
                session_id="21e9",
                harness="claude-code",
                outcome="noop",
                foreign_deliverables=[foreign, unrelated],
            )
        ]
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gptme-sessions",
            "--sessions-dir",
            str(sessions_dir),
            "annotate",
            "21e9",
            "--add-deliverable",
            "docs: sibling (def4567)",
        ],
    )
    assert main() == 0
    (record,) = SessionStore(sessions_dir=sessions_dir).load_all()
    assert record.deliverables == ["docs: sibling (def4567)"]
    assert record.foreign_deliverables == [unrelated]

    from gptme_sessions.repo_commits import prune_excluded_deliverables

    assert prune_excluded_deliverables(record) is False
    assert record.deliverables == ["docs: sibling (def4567)"]


def _sync_with_existing_record(tmp_path: Path, monkeypatch, record, extracted: dict):
    import sys

    from gptme_sessions import SessionStore
    from gptme_sessions.cli import main

    fake_file = Path(record.trajectory_path)
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
    )
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])
    sessions_dir = tmp_path / "sessions"
    SessionStore(sessions_dir=sessions_dir).rewrite([record])
    calls: list[Path] = []

    def fake_extract(path):
        calls.append(path)
        return extracted

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", fake_extract)
    monkeypatch.setattr(sys, "argv", _sync_argv(sessions_dir))
    assert main() == 0
    (after,) = SessionStore(sessions_dir=sessions_dir).load_all()
    return after, calls


def test_sync_refresh_updates_served_models_of_a_grown_session(tmp_path: Path, monkeypatch):
    """AI-review P2 on #3334: a grown session that switched route must refresh served_model(s)."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="a1b2",
        harness="claude-code",
        model="m",
        outcome="noop",
        served_model="a",
        served_models=["a"],
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "served_model": "b", "served_models": ["a", "b"]},
    }
    after, calls = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert calls
    assert after.served_model == "b"
    assert after.served_models == ["a", "b"]


def test_sync_refresh_keeps_requested_model_when_source_reports_served_model(
    tmp_path: Path, monkeypatch
):
    """AI-review P1 on #3334: refresh must not replace the caller's requested route."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="e5f6",
        harness="claude-code",
        model="requested-route",
        outcome="noop",
        served_model="served-a",
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "served-b", "served_model": "served-b"},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert after.model == "requested-route"
    assert after.served_model == "served-b"


def test_sync_refresh_keeps_gptme_spend_when_undo_shrinks_the_log(tmp_path: Path, monkeypatch):
    """AI-review P2 on #3334: gptme rewrites conversation.jsonl on undo, dropping
    assistant messages that carried cost/tokens; a refresh must not under-report spend."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "conversation.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="g1h2",
        harness="gptme",
        model="m",
        outcome="noop",
        cost_usd=0.40,
        input_tokens=1000,
        output_tokens=200,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "cost": 0.25, "input_tokens": 600, "output_tokens": 120},
    }
    after, calls = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert calls
    assert (after.cost_usd, after.input_tokens, after.output_tokens) == (0.40, 1000, 200)


def test_sync_refresh_reprices_estimated_cost_of_token_only_session(tmp_path: Path, monkeypatch):
    """AI-review P1 on #3334: a token-only source carries no cost, so the estimate
    post_session stored must follow the refreshed token totals."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="t1u2",
        harness="claude-code",
        model="m",
        outcome="noop",
        cost_usd=0.10,
        cost_estimated=True,
        input_tokens=1000,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    monkeypatch.setattr(
        "gptme_sessions.cost.estimate_record_cost",
        lambda rec: 0.01 * rec.input_tokens / 100 if rec.cost_usd is None else rec.cost_usd,
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "input_tokens": 10000},
    }
    after, calls = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert calls
    assert (after.input_tokens, after.cost_usd) == (10000, 1.0)


def test_sync_refresh_reprices_cost_when_tokens_were_backfilled(tmp_path: Path, monkeypatch):
    """AI-review P1 on #3334: tokens filled by backfill (not the growth loop) still re-price."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="v3w4",
        harness="claude-code",
        model="m",
        outcome="noop",
        cost_usd=0.10,
        cost_estimated=True,
        input_tokens=1000,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    monkeypatch.setattr(
        "gptme_sessions.cost.estimate_record_cost",
        lambda rec: 0.01 * (rec.input_tokens + (rec.output_tokens or 0)) / 100
        if rec.cost_usd is None
        else rec.cost_usd,
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "input_tokens": 1000, "output_tokens": 1000},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert (after.output_tokens, after.cost_usd) == (1000, 0.2)


def test_sync_refresh_keeps_observed_cost_of_token_only_refresh(tmp_path: Path, monkeypatch):
    """Consensus P1 on #3334: a caller-reported charge that the estimator would not
    produce for the stored tokens is an observation; a token-only source keeps it."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="z7a8",
        harness="claude-code",
        model="m",
        outcome="noop",
        cost_usd=0.40,
        input_tokens=1000,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    monkeypatch.setattr(
        "gptme_sessions.cost.estimate_record_cost",
        lambda rec: 0.01 * rec.input_tokens / 100 if rec.cost_usd is None else rec.cost_usd,
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "input_tokens": 10000},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert (after.input_tokens, after.cost_usd) == (10000, 0.40)


def test_sync_refresh_keeps_observed_cost_equal_to_the_estimate(tmp_path: Path, monkeypatch):
    """Consensus P1 on #3334: provenance, not value equality, decides re-pricing. A
    reported charge that equals the estimator's output for the old totals stays."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="c9d0",
        harness="claude-code",
        model="m",
        outcome="noop",
        cost_usd=0.10,  # equals the estimate for 1000 tokens, but was reported
        input_tokens=1000,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    monkeypatch.setattr(
        "gptme_sessions.cost.estimate_record_cost",
        lambda rec: 0.01 * rec.input_tokens / 100 if rec.cost_usd is None else rec.cost_usd,
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "input_tokens": 10000},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert (after.input_tokens, after.cost_usd, after.cost_estimated) == (10000, 0.10, False)


def test_sync_refresh_source_cost_replaces_estimate_and_clears_the_flag(
    tmp_path: Path, monkeypatch
):
    """Once a source reports the charge, the stored value is no longer an estimate."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="e1f2",
        harness="claude-code",
        model="m",
        outcome="noop",
        cost_usd=0.10,
        cost_estimated=True,
        input_tokens=1000,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "input_tokens": 1000, "cost": 0.37},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert (after.cost_usd, after.cost_estimated) == (0.37, False)


def test_sync_refresh_keeps_observed_zero_cost_of_token_only_refresh(tmp_path: Path, monkeypatch):
    """AI-review P1 on #3334: a reported 0.0 is an observation; never replace it by an estimate."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    record = SessionRecord(
        session_id="x5y6",
        harness="claude-code",
        model="m",
        outcome="noop",
        cost_usd=0.0,
        input_tokens=1000,
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    monkeypatch.setattr("gptme_sessions.cost.estimate_record_cost", lambda rec: 5.0)
    extracted = {
        "productive": False,
        "deliverables": [],
        "usage": {"model": "m", "input_tokens": 9000},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert (after.input_tokens, after.cost_usd) == (9000, 0.0)


def test_sync_refresh_does_not_reappend_raw_deliverables_for_post_session_harnesses(
    tmp_path: Path, monkeypatch
):
    """Consensus P1 on #3334: post_session stores resolved commits; a refresh must not
    list the same commit again as the raw extractor placeholder."""
    from gptme_sessions.record import SessionRecord

    fake_file = tmp_path / "session.jsonl"
    fake_file.write_text("{}\n{}\n")
    resolved = "fix: thing (abcdef1234567890abcdef1234567890abcdef12)"
    record = SessionRecord(
        session_id="g3h4",
        harness="claude-code",
        model="m",
        outcome="productive",
        deliverables=[resolved],
        deliverable_details=[{"sha": "abcdef1234567890abcdef1234567890abcdef12"}],
        trajectory_path=str(fake_file),
        trajectory_revision="dev:0:0:0",
    )
    extracted = {
        "productive": True,
        "deliverables": ["(commit output truncated) [main abcdef1] fix: thing"],
        "deliverable_details": [{"summary": "raw"}],
        "usage": {"model": "m", "input_tokens": 5},
    }
    after, _ = _sync_with_existing_record(tmp_path, monkeypatch, record, extracted)
    assert after.input_tokens == 5
    assert after.deliverables == [resolved]
    assert after.deliverable_details == [{"sha": "abcdef1234567890abcdef1234567890abcdef12"}]
