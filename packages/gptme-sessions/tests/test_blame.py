"""Tests for gptme_sessions.blame — session provenance."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from gptme_sessions.blame import (
    GITHUB_REF_RE,
    Attribution,
    BlameResult,
    SessionWindow,
    _traj_path_matches,
    attribute,
    attribute_all,
    blame,
    commit_for_line,
    commits_for_github_ref,
    commits_for_path,
    consolidated_records_sources,
    enrich_with_trajectory,
    load_windows,
    render_json,
    render_text,
    scan_trajectories,
)
from gptme_sessions.cli import cli


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dt(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _window(
    session_id: str = "sess-abc",
    start: str = "2026-06-01T10:00:00+00:00",
    end: str = "2026-06-01T10:30:00+00:00",
    category: str | None = "code",
    productivity: float | None = 0.75,
    journal_path: str | None = "journal/2026-06-01/session.md",
    model: str | None = "claude-sonnet-4-6",
    harness: str | None = "claude-code",
) -> SessionWindow:
    return SessionWindow(
        session_id=session_id,
        start=_dt(start),
        end=_dt(end),
        category=category,
        harness=harness,
        productivity=productivity,
        journal_path=journal_path,
        model=model,
    )


# ---------------------------------------------------------------------------
# GITHUB_REF_RE
# ---------------------------------------------------------------------------


def test_github_ref_re_matches():
    m = GITHUB_REF_RE.match("gptme/gptme#123")
    assert m is not None
    assert m.group(1) == "gptme/gptme"
    assert m.group(2) == "123"


def test_github_ref_re_matches_dotted():
    assert GITHUB_REF_RE.match("ErikBjare/bob#42") is not None
    assert GITHUB_REF_RE.match("org.name/repo.name#1") is not None


def test_github_ref_re_no_match():
    assert GITHUB_REF_RE.match("just/a/path.py") is None
    assert GITHUB_REF_RE.match("scripts/watchdog.py") is None
    assert GITHUB_REF_RE.match("owner/repo") is None


# ---------------------------------------------------------------------------
# SessionWindow.distance
# ---------------------------------------------------------------------------


def test_distance_inside_window():
    w = _window()
    mid = _dt("2026-06-01T10:15:00+00:00")
    assert w.distance(mid) == timedelta(0)


def test_distance_before_window():
    w = _window()
    before = _dt("2026-06-01T09:45:00+00:00")
    assert w.distance(before) == timedelta(minutes=15)


def test_distance_after_window():
    w = _window()
    after = _dt("2026-06-01T11:00:00+00:00")
    assert w.distance(after) == timedelta(minutes=30)


# ---------------------------------------------------------------------------
# attribute() — session correlation
# ---------------------------------------------------------------------------


def _att(when: str) -> Attribution:
    return Attribution(sha="abc123def", when=_dt(when), author="Bob", subject="fix: something")


def test_attribute_exact_hit():
    windows = [_window()]
    a = _att("2026-06-01T10:10:00+00:00")
    attribute(a, windows)
    assert a.confidence == "exact"
    assert a.method == "commit-window"
    assert a.session_id == "sess-abc"
    assert a.model == "claude-sonnet-4-6"
    assert a.productivity == 0.75


def test_attribute_near_hit():
    windows = [_window()]
    # 20 minutes before window start — within 30-minute tolerance
    a = _att("2026-06-01T09:40:00+00:00")
    attribute(a, windows)
    assert a.confidence == "near"
    assert a.method == "nearest"
    assert a.session_id == "sess-abc"


def test_attribute_too_far():
    windows = [_window()]
    # 2 hours before — beyond NEAREST_TOLERANCE
    a = _att("2026-06-01T08:00:00+00:00")
    attribute(a, windows)
    assert a.confidence == "unmatched"
    assert a.session_id is None


def test_attribute_picks_closest_window():
    w1 = _window(
        session_id="sess-1", start="2026-06-01T10:00:00+00:00", end="2026-06-01T10:30:00+00:00"
    )
    w2 = _window(
        session_id="sess-2", start="2026-06-01T11:00:00+00:00", end="2026-06-01T11:30:00+00:00"
    )
    a = _att("2026-06-01T10:45:00+00:00")  # between both windows
    attribute(a, [w1, w2])
    # 15 min after w1's end vs 15 min before w2's start — both equidistant; first wins
    assert a.session_id in ("sess-1", "sess-2")  # either is valid


def test_attribute_all():
    windows = [_window()]
    atts = [_att("2026-06-01T10:10:00+00:00"), _att("2026-06-01T10:20:00+00:00")]
    result = attribute_all(atts, windows)
    assert len(result) == 2
    assert all(a.confidence == "exact" for a in result)


# ---------------------------------------------------------------------------
# load_windows
# ---------------------------------------------------------------------------


def test_load_windows_reads_jsonl(tmp_path: Path):
    records = tmp_path / "session-records.jsonl"
    records.write_text(
        json.dumps(
            {
                "session_id": "test-abc",
                "timestamp": "2026-06-01T10:30:00+00:00",
                "duration_seconds": 1800,
                "category": "code",
                "harness": "claude-code",
                "model": "claude-opus-4-8",
                "grades": {"productivity": 0.8},
                "journal_path": "journal/2026-06-01/session.md",
            }
        )
        + "\n"
    )
    windows = load_windows(records)
    assert len(windows) == 1
    w = windows[0]
    assert w.session_id == "test-abc"
    assert w.category == "code"
    assert w.productivity == 0.8
    assert w.model == "claude-opus-4-8"


def test_load_windows_skips_malformed(tmp_path: Path):
    records = tmp_path / "session-records.jsonl"
    records.write_text(
        "not-json\n"
        + json.dumps(
            {"session_id": "good", "timestamp": "2026-06-01T10:00:00+00:00", "duration_seconds": 60}
        )
        + "\n"
    )
    windows = load_windows(records)
    assert len(windows) == 1
    assert windows[0].session_id == "good"


def test_load_windows_missing_file(tmp_path: Path):
    windows = load_windows(tmp_path / "nonexistent.jsonl")
    assert windows == []


def test_load_windows_deduplicates_session_ids(tmp_path: Path):
    record = json.dumps(
        {
            "session_id": "dupe",
            "timestamp": "2026-06-01T10:00:00+00:00",
            "duration_seconds": 60,
        }
    )
    records = tmp_path / "session-records.jsonl"
    records.write_text(record + "\n" + record + "\n")
    windows = load_windows(records)
    assert len(windows) == 1


def test_load_windows_consolidated_siblings(tmp_path: Path):
    active = tmp_path / "session-records.jsonl"
    bak = tmp_path / "session-records.jsonl.bak-abc"
    active.write_text(
        json.dumps(
            {
                "session_id": "new-session",
                "timestamp": "2026-07-01T10:00:00+00:00",
                "duration_seconds": 60,
            }
        )
        + "\n"
    )
    bak.write_text(
        json.dumps(
            {
                "session_id": "old-session",
                "timestamp": "2026-05-01T10:00:00+00:00",
                "duration_seconds": 60,
            }
        )
        + "\n"
    )
    windows = load_windows(active)
    ids = {w.session_id for w in windows}
    assert "new-session" in ids
    assert "old-session" in ids


# ---------------------------------------------------------------------------
# consolidated_records_sources
# ---------------------------------------------------------------------------


def test_consolidated_records_sources_includes_siblings(tmp_path: Path):
    primary = tmp_path / "session-records.jsonl"
    primary.touch()
    bak = tmp_path / "session-records.jsonl.bak-xyz"
    bak.touch()
    archive = tmp_path / "session-records-archive-2026-05.jsonl"
    archive.touch()
    sources = consolidated_records_sources(primary)
    assert sources[0] == primary
    assert bak in sources
    assert archive in sources


def test_consolidated_records_sources_missing_dir(tmp_path: Path):
    primary = tmp_path / "nonexistent" / "session-records.jsonl"
    sources = consolidated_records_sources(primary)
    assert sources == [primary]


# ---------------------------------------------------------------------------
# commits_for_github_ref
# ---------------------------------------------------------------------------


TSV_ROW = "abc123def456\t2026-06-01T10:00:00Z\tBob\tfix: stale model\n"


def test_commits_for_github_ref_pr(monkeypatch):
    """PR ref fetches commits directly."""

    def _fake_run(args, **kwargs):
        result = MagicMock()
        result.stdout = TSV_ROW
        result.returncode = 0
        return result

    monkeypatch.setattr(subprocess, "run", _fake_run)
    atts = commits_for_github_ref("gptme/gptme#42")
    assert len(atts) == 1
    assert atts[0].sha == "abc123def456"
    assert atts[0].author == "Bob"
    assert atts[0].subject == "fix: stale model"


def test_commits_for_github_ref_invalid():
    with pytest.raises(ValueError, match="Not a valid GitHub ref"):
        commits_for_github_ref("not-a-ref")


def test_commits_for_github_ref_gh_unavailable(monkeypatch, capsys):
    """When gh is unavailable, returns empty list with a warning."""

    def _raise(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(subprocess, "run", _raise)
    atts = commits_for_github_ref("gptme/gptme#1")
    assert atts == []
    captured = capsys.readouterr()
    assert "warning" in captured.err.lower()


def test_commits_for_github_ref_gh_missing(monkeypatch, capsys):
    """A missing gh binary must warn like a failing one, not raise (#3569)."""

    def _missing(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "gh")

    monkeypatch.setattr(subprocess, "run", _missing)
    atts = commits_for_github_ref("gptme/gptme#1")
    assert atts == []
    captured = capsys.readouterr()
    assert "warning" in captured.err.lower()


# ---------------------------------------------------------------------------
# commits_for_path / commit_for_line — duplicate trailer safety
# ---------------------------------------------------------------------------


def _fake_run_git_log(stdout: str):
    """Return a monkeypatch-compatible callable that fakes subprocess.run output."""

    def _fake(args, **kwargs):
        result = MagicMock()
        result.stdout = stdout
        result.returncode = 0
        return result

    return _fake


def test_commits_for_path_single_trailer(monkeypatch):
    """Normal single-trailer commit is parsed correctly."""
    sha = "abc123def456"
    line = f"{sha}\x1f2026-06-01T10:00:00+00:00\x1fBob\x1ffix: something\x1fsess-abc"
    monkeypatch.setattr(subprocess, "run", _fake_run_git_log(line))
    atts = commits_for_path("scripts/foo.py")
    assert len(atts) == 1
    assert atts[0].sha == sha
    assert atts[0].trailer_session_id == "sess-abc"


def test_commits_for_path_duplicate_trailers(monkeypatch):
    """A commit with two Git-Session-Id trailers (separator=\\x1e) picks the first value."""
    sha = "abc123def456"
    # git emits multiple trailer values joined by \x1e (our separator= spec)
    trailer_field = "sess-first\x1esess-second"
    line = f"{sha}\x1f2026-06-01T10:00:00+00:00\x1fBob\x1ffix: something\x1f{trailer_field}"
    monkeypatch.setattr(subprocess, "run", _fake_run_git_log(line))
    atts = commits_for_path("scripts/foo.py")
    assert len(atts) == 1
    assert atts[0].trailer_session_id == "sess-first"


def test_commits_for_path_no_trailer(monkeypatch):
    """A commit without a Git-Session-Id trailer sets trailer_session_id to None."""
    sha = "abc123def456"
    line = f"{sha}\x1f2026-06-01T10:00:00+00:00\x1fBob\x1ffix: something\x1f"
    monkeypatch.setattr(subprocess, "run", _fake_run_git_log(line))
    atts = commits_for_path("scripts/foo.py")
    assert len(atts) == 1
    assert atts[0].trailer_session_id is None


def test_commit_for_line_duplicate_trailers(monkeypatch):
    """commit_for_line picks the first Git-Session-Id when duplicates appear."""
    sha = "abc123def456"

    call_count = 0

    def _fake(args, **kwargs):
        nonlocal call_count
        result = MagicMock()
        call_count += 1
        if call_count == 1:
            # git blame --porcelain output: first line is "<sha> ..."
            result.stdout = f"{sha} 1 1 1\nauthor Bob"
        else:
            # git show output: \x1f-delimited, trailer field has two values joined by \x1e
            result.stdout = (
                "2026-06-01T10:00:00+00:00\x1fBob\x1ffix: something\x1fsess-first\x1esess-second"
            )
        return result

    monkeypatch.setattr(subprocess, "run", _fake)
    atts = commit_for_line("scripts/foo.py", 42)
    assert len(atts) == 1
    assert atts[0].trailer_session_id == "sess-first"


@pytest.mark.parametrize("null_sha", ["0" * 40, "0" * 64])
def test_commit_for_line_uncommitted(monkeypatch, null_sha):
    """A working-tree-only line returns an uncommitted Attribution, not a crash."""
    porcelain = (
        f"{null_sha} 84 84 1\n"
        "author Not Committed Yet\n"
        "author-mail <not.committed.yet>\n"
        "author-time 1788472197\n"
        "author-tz +0000\n"
        "summary Version of SOUL.md from SOUL.md\n"
        "filename SOUL.md\n"
        "\t<!-- Trace test -->"
    )

    calls = []

    def _fake(args, **kwargs):
        calls.append(args)
        result = MagicMock()
        result.stdout = porcelain
        return result

    monkeypatch.setattr(subprocess, "run", _fake)
    atts = commit_for_line("SOUL.md", 84)

    # `git show` must not be invoked for either Git object format's null sha.
    assert len(calls) == 1
    assert len(atts) == 1
    assert atts[0].sha == null_sha
    assert atts[0].author == "Not Committed Yet"
    assert atts[0].when == datetime(2026, 9, 3, 21, 49, 57, tzinfo=timezone.utc)
    assert atts[0].trailer_session_id is None


# ---------------------------------------------------------------------------
# render_text / render_json
# ---------------------------------------------------------------------------


def test_render_text_no_attributions():
    result = BlameResult(path="scripts/foo.py", line=None)
    out = render_text(result)
    assert "no commits found" in out


def test_render_text_with_attribution():
    a = Attribution(
        sha="abc123def456789",
        when=_dt("2026-06-01T10:00:00+00:00"),
        author="Bob",
        subject="fix: something",
        session_id="sess-abc",
        category="code",
        productivity=0.75,
        confidence="exact",
        method="commit-window",
        model="claude-sonnet-4-6",
    )
    result = BlameResult(path="scripts/foo.py", line=None, attributions=[a])
    out = render_text(result)
    assert "sess-abc" in out
    assert "●" in out  # exact mark
    assert "code" in out


def test_render_json_round_trip():
    a = Attribution(
        sha="abc123",
        when=_dt("2026-06-01T10:00:00+00:00"),
        author="Bob",
        subject="fix: x",
        session_id="sess-1",
        confidence="exact",
        method="commit-window",
    )
    result = BlameResult(path="foo.py", line=42, attributions=[a])
    data = json.loads(render_json(result))
    assert data["path"] == "foo.py"
    assert data["line"] == 42
    assert len(data["attributions"]) == 1
    att = data["attributions"][0]
    assert att["sha"] == "abc123"
    assert att["session_id"] == "sess-1"
    assert att["confidence"] == "exact"


# ---------------------------------------------------------------------------
# Trailer-first attribution
# ---------------------------------------------------------------------------


def test_attribute_trailer_wins_over_window():
    """Git-Session-Id trailer beats any window match."""
    w = _window(session_id="window-sess")
    a = _att("2026-06-01T10:15:00+00:00")  # inside window-sess window
    a.trailer_session_id = "trailer-sess"
    attribute(a, [w])
    assert a.session_id == "trailer-sess"
    assert a.method == "trailer"
    assert a.confidence == "unmatched"
    # Window metadata should not bleed through when trailer names unknown session
    assert a.category is None
    assert a.model is None


def test_attribute_trailer_fills_metadata_when_window_known():
    """Trailer naming a loaded window still fills category/model etc."""
    w = _window(session_id="known-sess")
    a = _att("2026-06-01T08:00:00+00:00")  # far outside window
    a.trailer_session_id = "known-sess"
    attribute(a, [w])
    assert a.session_id == "known-sess"
    assert a.method == "trailer"
    assert a.confidence == "exact"
    assert a.category == "code"
    assert a.model == "claude-sonnet-4-6"


def test_attribute_trailer_no_window():
    """Trailer naming an unknown session still wins; metadata fields are None."""
    a = _att("2026-06-01T08:00:00+00:00")
    a.trailer_session_id = "orphan-sess"
    attribute(a, [])
    assert a.session_id == "orphan-sess"
    assert a.method == "trailer"
    assert a.confidence == "unmatched"
    assert a.category is None


def test_attribute_shared_native_trailer_is_not_exact():
    """An inherited launcher id shared by several records names no session."""
    w1 = _window(session_id="bob-aaaa")
    w1.harness_session_id = "launcher-uuid"
    w2 = _window(session_id="bob-bbbb")
    w2.harness_session_id = "launcher-uuid"
    a = _att("2026-06-01T08:00:00+00:00")
    a.trailer_session_id = "launcher-uuid"
    attribute(a, [w1, w2])
    assert a.method == "trailer"
    assert a.confidence == "unmatched"
    assert a.session_id == "launcher-uuid"
    assert a.category is None


# ---------------------------------------------------------------------------
# Ambiguity detection
# ---------------------------------------------------------------------------


def test_attribute_single_window_exact_unchanged():
    """Single window containing the commit: unchanged exact/commit-window behaviour."""
    windows = [_window()]
    a = _att("2026-06-01T10:15:00+00:00")
    attribute(a, windows)
    assert a.confidence == "exact"
    assert a.method == "commit-window"
    assert a.session_id == "sess-abc"
    assert a.candidates == []


def test_attribute_overlapping_windows_ambiguous():
    """Two windows both containing the commit → ambiguous."""
    w1 = _window(
        session_id="sess-1",
        start="2026-06-01T10:00:00+00:00",
        end="2026-06-01T11:00:00+00:00",
    )
    w2 = _window(
        session_id="sess-2",
        start="2026-06-01T10:30:00+00:00",
        end="2026-06-01T11:30:00+00:00",
    )
    a = _att("2026-06-01T10:45:00+00:00")  # inside both windows
    attribute(a, [w1, w2])
    assert a.confidence == "ambiguous"
    assert a.method == "commit-window"
    assert a.session_id in ("sess-1", "sess-2")
    assert set(a.candidates) == {"sess-1", "sess-2"}


def test_attribute_overlapping_deterministic_by_midpoint():
    """Among overlapping windows, closest midpoint wins deterministically."""
    # sess-1: 10:00-11:00 → midpoint 10:30
    # sess-2: 10:30-11:30 → midpoint 11:00
    # commit at 10:40 → distance to sess-1 midpoint = 10m, to sess-2 midpoint = 20m
    w1 = _window(
        session_id="sess-1",
        start="2026-06-01T10:00:00+00:00",
        end="2026-06-01T11:00:00+00:00",
    )
    w2 = _window(
        session_id="sess-2",
        start="2026-06-01T10:30:00+00:00",
        end="2026-06-01T11:30:00+00:00",
    )
    a = _att("2026-06-01T10:40:00+00:00")  # inside both windows
    attribute(a, [w1, w2])
    assert a.confidence == "ambiguous"
    assert a.session_id == "sess-1"  # midpoint at 10:30, 10m closer than sess-2's 11:00


def test_attribute_ambiguous_candidates_all_sessions():
    """All overlapping session_ids appear in candidates."""
    w1 = _window(
        session_id="s1", start="2026-06-01T10:00:00+00:00", end="2026-06-01T12:00:00+00:00"
    )
    w2 = _window(
        session_id="s2", start="2026-06-01T10:30:00+00:00", end="2026-06-01T11:30:00+00:00"
    )
    w3 = _window(
        session_id="s3", start="2026-06-01T11:00:00+00:00", end="2026-06-01T13:00:00+00:00"
    )
    a = _att("2026-06-01T11:15:00+00:00")  # inside all three
    attribute(a, [w1, w2, w3])
    assert a.confidence == "ambiguous"
    assert set(a.candidates) == {"s1", "s2", "s3"}


# ---------------------------------------------------------------------------
# render_text: ambiguous mark
# ---------------------------------------------------------------------------


def test_render_text_ambiguous_mark():
    a = Attribution(
        sha="abc123def456789",
        when=_dt("2026-06-01T10:00:00+00:00"),
        author="Bob",
        subject="fix: ambiguous",
        session_id="sess-1",
        confidence="ambiguous",
        method="commit-window",
        candidates=["sess-1", "sess-2"],
    )
    result = BlameResult(path="scripts/foo.py", line=None, attributions=[a])
    out = render_text(result)
    assert "◐" in out
    assert "sess-1" in out
    assert "candidates" in out


def test_render_text_unmatched_trailer_legend_does_not_say_unattributable():
    """A trailer row with no loaded record prints a session id, so the `·`
    legend must not call it unattributable (gptme-contrib#3238 review)."""
    a = Attribution(
        sha="abc123def456789",
        when=_dt("2026-06-01T10:00:00+00:00"),
        author="Bob",
        subject="fix: rotated record",
        session_id="rotated-away",
        trailer_session_id="rotated-away",
        confidence="unmatched",
        method="trailer",
    )
    out = render_text(BlameResult(path="scripts/foo.py", line=None, attributions=[a]))
    assert "· 2026-06-01" in out
    assert "session=rotated-away" in out
    assert "unattributable" not in out
    assert "· unmatched (no record or none within 30m, or several share its native id" in out


def test_render_text_shared_native_trailer_legend_names_ambiguous_case():
    """A native id shared by loaded records is unmatched too: the legend must not
    claim the record is missing (gptme-contrib#3292 review)."""
    w1 = _window(session_id="bob-aaaa")
    w1.harness_session_id = "launcher-uuid"
    w2 = _window(session_id="bob-bbbb")
    w2.harness_session_id = "launcher-uuid"
    a = _att("2026-06-01T08:00:00+00:00")
    a.trailer_session_id = "launcher-uuid"
    attribute(a, [w1, w2])
    out = render_text(BlameResult(path="scripts/foo.py", line=None, attributions=[a]))
    assert "· 2026-06-01" in out
    assert "no loaded record" not in out
    assert "several share its native id" in out


def test_render_text_too_far_legend_names_the_30m_case():
    """A trailer-less commit more than 30m from every loaded window is unmatched
    with records present: the legend must name that case, not only a missing
    record (gptme-contrib#3303 review)."""
    a = _att("2026-06-01T08:00:00+00:00")
    attribute(a, [_window()])
    assert a.confidence == "unmatched"
    out = render_text(BlameResult(path="scripts/foo.py", line=None, attributions=[a]))
    assert "· 2026-06-01" in out
    assert "none within 30m" in out


# ---------------------------------------------------------------------------
# render_json: candidates field
# ---------------------------------------------------------------------------


def test_render_json_candidates_field():
    a = Attribution(
        sha="abc123",
        when=_dt("2026-06-01T10:00:00+00:00"),
        author="Bob",
        subject="fix: x",
        session_id="sess-1",
        confidence="ambiguous",
        method="commit-window",
        candidates=["sess-1", "sess-2"],
    )
    result = BlameResult(path="foo.py", line=None, attributions=[a])
    data = json.loads(render_json(result))
    att = data["attributions"][0]
    assert att["confidence"] == "ambiguous"
    assert set(att["candidates"]) == {"sess-1", "sess-2"}


def test_render_json_candidates_empty_for_exact():
    a = Attribution(
        sha="abc123",
        when=_dt("2026-06-01T10:00:00+00:00"),
        author="Bob",
        subject="fix: x",
        session_id="sess-1",
        confidence="exact",
        method="commit-window",
    )
    result = BlameResult(path="foo.py", line=None, attributions=[a])
    data = json.loads(render_json(result))
    att = data["attributions"][0]
    assert att["candidates"] == []


# ---------------------------------------------------------------------------
# Trajectory scanning
# ---------------------------------------------------------------------------


def _make_traj_record(
    session_id: str,
    tool: str,
    file_path: str,
    timestamp: str = "2026-06-01T10:05:00Z",
    cwd: str | None = "/home/bob/bob",
) -> str:
    """Emit a single JSONL line mimicking a CC trajectory Write/Edit record."""
    return json.dumps(
        {
            "sessionId": session_id,
            "timestamp": timestamp,
            "cwd": cwd,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": tool,
                        "input": {"file_path": file_path},
                    }
                ]
            },
        }
    )


def _traj_dir(tmp_path: Path, records: list[str], filename: str = "traj.jsonl") -> Path:
    """Write trajectory records into a temporary directory."""
    d = tmp_path / "trajectories"
    d.mkdir(exist_ok=True)
    (d / filename).write_text("\n".join(records) + "\n")
    return d


def test_traj_path_matches_absolute():
    assert _traj_path_matches("/home/bob/bob/foo.py", "foo.py", "/home/bob/bob/foo.py")


def test_traj_path_matches_suffix():
    assert _traj_path_matches("/tmp/worktree/foo.py", "foo.py", None)


def test_traj_path_matches_relative():
    assert _traj_path_matches("foo.py", "foo.py", None)


def test_traj_path_matches_no_partial():
    assert not _traj_path_matches("/home/bob/bob/notfoo.py", "foo.py", None)


def test_scan_trajectories_empty_sources():
    hits = scan_trajectories("foo.py", sources=[])
    assert hits == []


def test_scan_trajectories_none_sources():
    hits = scan_trajectories("foo.py", sources=None)
    assert hits == []


def test_scan_trajectories_finds_write(tmp_path: Path):
    src_dir = _traj_dir(
        tmp_path,
        [_make_traj_record("sess-traj-1", "Write", "/home/bob/bob/foo.py")],
    )
    hits = scan_trajectories("foo.py", target_abs="/home/bob/bob/foo.py", sources=[src_dir])
    assert len(hits) == 1
    assert hits[0].session_uuid == "sess-traj-1"
    assert hits[0].tool == "Write"


def test_scan_trajectories_finds_edit(tmp_path: Path):
    src_dir = _traj_dir(
        tmp_path,
        [_make_traj_record("sess-edit", "Edit", "/home/bob/bob/bar.py")],
    )
    hits = scan_trajectories("bar.py", sources=[src_dir])
    assert len(hits) == 1
    assert hits[0].tool == "Edit"


def test_scan_trajectories_ignores_read_tools(tmp_path: Path):
    record = json.dumps(
        {
            "sessionId": "sess-read",
            "timestamp": "2026-06-01T10:00:00Z",
            "message": {
                "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "foo.py"}}]
            },
        }
    )
    src_dir = _traj_dir(tmp_path, [record])
    hits = scan_trajectories("foo.py", sources=[src_dir])
    assert hits == []


def test_scan_trajectories_limit(tmp_path: Path):
    records = [
        _make_traj_record("sess-a", "Write", "/home/bob/bob/foo.py", "2026-06-01T10:00:00Z"),
        _make_traj_record("sess-b", "Edit", "/home/bob/bob/foo.py", "2026-06-01T11:00:00Z"),
    ]
    src_dir = _traj_dir(tmp_path, records)
    hits = scan_trajectories("foo.py", sources=[src_dir], limit=1)
    assert len(hits) == 1
    # newest first
    assert hits[0].session_uuid == "sess-b"


def test_enrich_with_trajectory_sets_exact(tmp_path: Path):
    src_dir = _traj_dir(
        tmp_path,
        [_make_traj_record("sess-traj", "Write", "/home/bob/bob/foo.py", "2026-06-01T10:05:00Z")],
    )
    att = Attribution(sha="abc", when=_dt("2026-06-01T08:00:00+00:00"), author="Bob", subject="x")
    assert att.method == "unattributable"
    enrich_with_trajectory(att, "foo.py", "/home/bob/bob/foo.py", [], [src_dir])
    assert att.confidence == "exact"
    assert att.method == "trajectory-exact"
    assert att.session_id == "sess-traj"
    assert att.harness == "claude-code"


def test_enrich_with_trajectory_miss_leaves_unattributable(tmp_path: Path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    att = Attribution(sha="abc", when=_dt("2026-06-01T08:00:00+00:00"), author="Bob", subject="x")
    enrich_with_trajectory(att, "foo.py", None, [], [empty_dir])
    assert att.method == "unattributable"
    assert att.confidence == "unmatched"


def test_enrich_with_trajectory_backfills_window_metadata(tmp_path: Path):
    src_dir = _traj_dir(
        tmp_path,
        [_make_traj_record("sess-traj", "Write", "/home/bob/bob/foo.py", "2026-06-01T10:05:00Z")],
    )
    window = _window(
        session_id="sess-traj",
        start="2026-06-01T10:00:00+00:00",
        end="2026-06-01T10:30:00+00:00",
        category="code",
        productivity=0.9,
    )
    att = Attribution(sha="abc", when=_dt("2026-06-01T08:00:00+00:00"), author="Bob", subject="x")
    enrich_with_trajectory(att, "foo.py", "/home/bob/bob/foo.py", [window], [src_dir])
    assert att.category == "code"
    assert att.productivity == 0.9


def test_attribute_native_id_trailer_resolves_to_record():
    """A harness-native trailer (hook fallback) resolves via cc_session_uuid."""
    w = _window(session_id="bob-21e9")
    w.harness_session_id = "0f2c9a1e-1111-4222-8333-944455556666"
    a = _att("2026-06-01T08:00:00+00:00")
    a.trailer_session_id = "0F2C9A1E-1111-4222-8333-944455556666"
    attribute(a, [_window(session_id="other"), w])
    assert a.session_id == "bob-21e9"
    assert a.method == "trailer"
    assert a.model == "claude-sonnet-4-6"


def test_load_windows_ignores_cc_session_uuid_without_transcript(tmp_path: Path):
    """cc_session_uuid may be an inherited launcher id: not session-bound."""
    records = tmp_path / "session-records.jsonl"
    records.write_text(
        json.dumps(
            {
                "session_id": "bob-21e9",
                "timestamp": "2026-06-01T10:30:00+00:00",
                "duration_seconds": 600,
                "cc_session_uuid": "native-1",
            }
        )
        + "\n"
    )
    [window] = load_windows(records)
    assert window.harness_session_id is None


def test_load_windows_reads_codex_thread_id_from_rollout(tmp_path: Path):
    records = tmp_path / "session-records.jsonl"
    records.write_text(
        json.dumps(
            {
                "session_id": "bob-codex-1",
                "harness": "codex",
                "timestamp": "2026-06-01T10:30:00+00:00",
                "duration_seconds": 600,
                "trajectory_path": "/h/.codex/sessions/2026/06/01/"
                "rollout-2026-06-01T10-20-00-01a226eb-2cd4-73e2-a891-af783146e6b8.jsonl",
            }
        )
        + "\n"
    )
    [window] = load_windows(records)
    assert window.harness_session_id == "01a226eb-2cd4-73e2-a891-af783146e6b8"


def test_load_windows_prefers_transcript_id_over_inherited_cc_uuid(tmp_path: Path):
    records = tmp_path / "session-records.jsonl"
    records.write_text(
        json.dumps(
            {
                "session_id": "nested-1",
                "timestamp": "2026-06-01T10:30:00+00:00",
                "duration_seconds": 600,
                "cc_session_uuid": "outer-uuid",
                "trajectory_path": "/p/0f2c9a1e-1111-4222-8333-944455556666.jsonl",
            }
        )
        + "\n"
    )
    [window] = load_windows(records)
    assert window.harness_session_id == "0f2c9a1e-1111-4222-8333-944455556666"


def test_attribute_shared_native_id_resolves_to_no_record():
    """An inherited launcher id on several records names none of them."""
    a1 = _window(session_id="nested-1")
    a2 = _window(session_id="nested-2")
    a1.harness_session_id = a2.harness_session_id = "outer-uuid"
    a = _att("2026-06-01T08:00:00+00:00")
    a.trailer_session_id = "outer-uuid"
    attribute(a, [a1, a2])
    assert a.session_id == "outer-uuid"
    assert a.method == "trailer"
    assert a.category is None


def test_load_windows_ignores_cc_uuid_of_rejected_transcript(tmp_path: Path):
    records = tmp_path / "session-records.jsonl"
    records.write_text(
        json.dumps(
            {
                "session_id": "nested-1",
                "timestamp": "2026-06-01T10:30:00+00:00",
                "duration_seconds": 600,
                "cc_session_uuid": "outer-uuid",
                "trajectory_rejection": {"reason": "session id mismatch"},
            }
        )
        + "\n"
    )
    [window] = load_windows(records)
    assert window.harness_session_id is None


# ---------------------------------------------------------------------------
# blame() against real repositories
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    config = ["user.name=t", "user.email=t@example.com", "protocol.file.allow=always"]
    config += ["core.hooksPath=/dev/null", "commit.gpgsign=false"]
    flags = [part for item in config for part in ("-c", item)]
    subprocess.run(["git", *flags, *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def brain(tmp_path: Path, monkeypatch) -> Path:
    """A repo with session records, a submodule ``shared`` and a symlink into it."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("LC_ALL", "C")  # git's messages are translated
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    upstream, root = tmp_path / "upstream", tmp_path / "brain"
    for repo, file, subject in (
        (upstream, "src/lib.py", "feat: lib\n\nGit-Session-Id: sess-lib"),
        (root, "scripts/run.py", "feat: run\n\nGit-Session-Id: sess-run"),
    ):
        (repo / file).parent.mkdir(parents=True)
        (repo / file).write_text("one\ntwo\n")
        _git(repo, "init", "-q")
        _git(repo, "add", file)
        _git(repo, "commit", "-qm", subject)
    _git(root, "submodule", "add", "-q", str(upstream), "shared")
    (root / "packages").symlink_to("shared/src")
    _git(root, "commit", "-qm", "chore: add shared")
    records = root / "state/sessions/session-records.jsonl"
    records.parent.mkdir(parents=True)
    record = {"timestamp": "2026-06-01T10:30:00+00:00", "duration_seconds": 60}
    records.write_text(
        "".join(
            json.dumps({**record, "session_id": sid, "category": "code"}) + "\n"
            for sid in ("sess-lib", "sess-run")
        )
    )
    return root


@pytest.mark.parametrize("line", [None, 2])
@pytest.mark.parametrize(
    "cwd,path,session,shown",
    [
        (".", "scripts/run.py", "sess-run", "scripts/run.py"),
        ("scripts", "run.py", "sess-run", "scripts/run.py"),
        ("scripts", "scripts/run.py", "sess-run", "scripts/run.py"),
        (".", "shared/src/lib.py", "sess-lib", "shared/src/lib.py"),
        (".", "packages/lib.py", "sess-lib", "shared/src/lib.py"),
        ("shared", "src/lib.py", "sess-lib", "src/lib.py"),
        ("..", "brain/scripts/run.py", "sess-run", "{root}/scripts/run.py"),
    ],
)
def test_blame_asks_the_repo_that_holds_the_file(
    brain: Path, monkeypatch, cwd: str, path: str, session: str, shown: str, line: int | None
):
    monkeypatch.chdir(brain / cwd)
    result = blame(path, line=line)
    assert [a.session_id for a in result.attributions] == [session]
    # The category comes from the session records, so those were found as well.
    assert result.attributions[0].category == "code"
    assert result.path == shown.format(root=brain.resolve())


def test_blame_github_ref_with_records_needs_no_git(tmp_path: Path, monkeypatch):
    def _no_git(args, **kwargs):
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(subprocess, "run", _no_git)
    assert blame("owner/repo#1", records=tmp_path / "none.jsonl").attributions == []


@pytest.mark.parametrize("cwd", [".", "scripts"])
def test_blame_deleted_file_still_has_its_history(brain: Path, monkeypatch, cwd: str):
    _git(brain, "rm", "-q", "scripts/run.py")
    (brain / "scripts").mkdir(exist_ok=True)
    _git(brain, "commit", "-qm", "chore: drop run")
    monkeypatch.chdir(brain / cwd)
    result = blame("scripts/run.py")
    assert [a.subject for a in result.attributions] == ["chore: drop run", "feat: run"]
    with pytest.raises(ValueError, match="was deleted"):
        blame("scripts/run.py", line=1)


def test_blame_a_recreated_untracked_file_says_it_is_not_tracked(brain: Path, monkeypatch):
    """A path that exists but is untracked is not "deleted", even with history.

    ``gptme-sessions blame scripts/run.py --line 1`` after the file was removed
    and written again. The history is there, so the line cannot be blamed; the
    reason is that the file on disk is not tracked.
    """
    _git(brain, "rm", "-q", "scripts/run.py")
    _git(brain, "commit", "-qm", "chore: drop run")
    (brain / "scripts").mkdir(exist_ok=True)  # git rm drops the empty folder
    (brain / "scripts" / "run.py").write_text("one\ntwo\n")
    monkeypatch.chdir(brain)
    with pytest.raises(ValueError, match="is not tracked"):
        blame("scripts/run.py", line=1)


def test_blame_trajectory_does_not_match_another_checkouts_submodule_path(
    brain: Path, monkeypatch, tmp_path: Path
):
    """A submodule file is matched by its caller-relative path, not ``src/plain.py``.

    ``gptme-sessions blame shared/src/plain.py``. A trajectory from an unrelated
    project that wrote ``…/otherproject/src/plain.py`` must not be blamed for it:
    the file's own repo sees ``src/plain.py``, the caller sees
    ``shared/src/plain.py``.
    """
    (brain / "shared/src/plain.py").write_text("x\n")
    _git(brain / "shared", "add", "src/plain.py")
    _git(brain / "shared", "commit", "-qm", "chore: plain")
    decoy = _make_traj_record("sess-other", "Write", "/home/u/otherproject/src/plain.py")
    trajs = _traj_dir(tmp_path, [decoy])
    monkeypatch.chdir(brain)
    result = blame("shared/src/plain.py", trajectories_dirs=[trajs])
    assert [(a.session_id, a.method) for a in result.attributions] == [(None, "unattributable")]


def test_blame_cli_says_why_there_is_nothing_to_show(brain: Path, monkeypatch):
    monkeypatch.chdir(brain)
    (brain / "new.py").write_text("x\n")
    for args, reason in (
        (["scripts/rnu.py"], "does not exist and no commit ever touched it"),
        (["new.py"], "has no commits yet"),
        (["scripts/run.py", "--line", "99"], "has only 2 lines"),
        ([str(brain.parent / "elsewhere.py")], "is not inside a git repository"),
    ):
        result = CliRunner().invoke(cli, ["blame", *args])
        assert result.exit_code == 2, args
        assert reason in result.output


def _track_symlink(brain: Path, link_rel: str, target: Path, message: str) -> Path:
    link = brain / link_rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    _git(brain, "add", link_rel)
    _git(brain, "commit", "-qm", message)
    return link


def test_blame_tracked_symlink_outside_any_repo(brain: Path, monkeypatch):
    """A tracked symlink to a file outside every repo keeps the link's own history.

    ``gptme-sessions blame config/app.conf`` is the command. Resolving the link
    first used to leave git outside a work tree and exit 2.
    """
    target = brain.parent / "app.conf"
    target.write_text("value\n")
    link = _track_symlink(
        brain,
        "config/app.conf",
        target,
        "chore: link app config\n\nGit-Session-Id: sess-link",
    )
    monkeypatch.chdir(brain)
    cli_result = CliRunner().invoke(cli, ["blame", "config/app.conf"])
    assert cli_result.exit_code == 0, cli_result.output
    assert "chore: link app config" in cli_result.output
    assert "sess-link" in cli_result.output

    for cwd, path in (
        (brain, "config/app.conf"),
        (brain / "scripts", "config/app.conf"),
        (brain, str(link)),
    ):
        monkeypatch.chdir(cwd)
        result = blame(path)
        assert [a.subject for a in result.attributions] == ["chore: link app config"]
        assert result.attributions[0].session_id == "sess-link"
        assert result.path == "config/app.conf"
        lined = blame(path, line=1)
        assert [a.subject for a in lined.attributions] == ["chore: link app config"]


def test_blame_tracked_symlink_into_another_repo_uses_the_link(brain: Path, monkeypatch):
    """The link's commit wins when the target file has a history of its own."""
    other = brain.parent / "other"
    other.mkdir()
    target = other / "app.conf"
    target.write_text("x\n")
    _git(other, "init", "-q")
    _git(other, "add", "app.conf")
    _git(other, "commit", "-qm", "feat: outside\n\nGit-Session-Id: sess-out")
    _track_symlink(
        brain,
        "config/app.conf",
        target,
        "chore: link app config\n\nGit-Session-Id: sess-link",
    )
    monkeypatch.chdir(brain)
    result = blame("config/app.conf")
    assert [a.subject for a in result.attributions] == ["chore: link app config"]
    assert result.attributions[0].session_id == "sess-link"
    assert result.path == "config/app.conf"


def test_blame_dangling_tracked_symlink(brain: Path, monkeypatch):
    """A tracked symlink whose target is gone still has the commit that added it."""
    _track_symlink(
        brain,
        "config/missing.conf",
        brain.parent / "no-such-file",
        "chore: dangling config link\n\nGit-Session-Id: sess-link",
    )
    monkeypatch.chdir(brain)
    for line in (None, 1):
        result = blame("config/missing.conf", line=line)
        assert [a.subject for a in result.attributions] == ["chore: dangling config link"]
        assert result.attributions[0].session_id == "sess-link"
        assert result.path == "config/missing.conf"


def test_blame_untracked_symlink_follows_an_in_repo_file(brain: Path, monkeypatch):
    """A link with no commit of its own still blames the file it points at.

    ``gptme-sessions blame run.link --line 1`` is the command. The link is not
    in HEAD, so line mode has to follow it instead of stopping on git's error.
    """
    (brain / "run.link").symlink_to("scripts/run.py")
    monkeypatch.chdir(brain)
    for line in (None, 1):
        result = blame("run.link", line=line)
        assert [a.session_id for a in result.attributions] == ["sess-run"]
        assert result.path == "scripts/run.py"
    cli_result = CliRunner().invoke(cli, ["blame", "run.link", "--line", "1"])
    assert cli_result.exit_code == 0, cli_result.output
    assert "sess-run" in cli_result.output


def _rotate_records_to_archive(brain: Path) -> None:
    primary = brain / "state/sessions/session-records.jsonl"
    archive = primary.with_name("session-records-archive-2026-05.jsonl")
    archive.write_text(primary.read_text())
    primary.unlink()


def test_blame_reads_archived_records_from_a_subfolder(brain: Path, monkeypatch):
    """Archives next to a missing primary are still found when cwd is a subfolder.

    ``gptme-sessions blame run.py`` from ``scripts/``. The primary is gone;
    the only record is ``session-records-archive-2026-05.jsonl`` at the repo root.
    """
    _rotate_records_to_archive(brain)
    monkeypatch.chdir(brain / "scripts")
    result = blame("run.py")
    assert [a.session_id for a in result.attributions] == ["sess-run"]
    assert result.attributions[0].category == "code"


def test_blame_reads_superproject_archive_from_a_submodule(brain: Path, monkeypatch):
    """A submodule with no records of its own still sees the containing repo's archive.

    ``gptme-sessions blame src/lib.py`` from inside ``shared/``. The only record
    file is the superproject's ``session-records-archive-2026-05.jsonl``.
    """
    _rotate_records_to_archive(brain)
    monkeypatch.chdir(brain / "shared")
    result = blame("src/lib.py")
    assert [a.session_id for a in result.attributions] == ["sess-lib"]
    assert result.attributions[0].category == "code"


def test_blame_records_of_the_callers_repo_win_over_the_files_repo(brain: Path, monkeypatch):
    """Rotated records in the caller's repo beat a primary file in the file's repo.

    The category is the marker: the caller's archive says ``code`` and the
    submodule's own primary says ``other`` for the same session.
    """
    _rotate_records_to_archive(brain)
    own = brain / "shared/state/sessions/session-records.jsonl"
    own.parent.mkdir(parents=True)
    record = {"timestamp": "2026-06-01T10:30:00+00:00", "duration_seconds": 60}
    own.write_text(json.dumps({**record, "session_id": "sess-lib", "category": "other"}) + "\n")
    monkeypatch.chdir(brain)
    result = blame("shared/src/lib.py")
    assert [a.session_id for a in result.attributions] == ["sess-lib"]
    assert result.attributions[0].category == "code"


@pytest.mark.parametrize(
    "cwd,path", [(".", "shared"), ("scripts", "../shared"), ("..", "brain/shared")]
)
def test_blame_a_submodule_as_a_whole_lists_the_commits_that_moved_it(
    brain: Path, monkeypatch, cwd: str, path: str
):
    """``blame shared`` asks the containing repo, which recorded the pointer, not the upstream."""
    monkeypatch.chdir(brain / cwd)
    result = blame(path)
    assert [a.subject for a in result.attributions] == ["chore: add shared"]


def test_blame_line_of_a_staged_new_file_is_uncommitted(brain: Path, monkeypatch):
    """A file in the index but not in HEAD has a line git blames as not committed yet."""
    (brain / "new.py").write_text("x\n")
    _git(brain, "add", "new.py")
    monkeypatch.chdir(brain)
    result = blame("new.py", line=1)
    assert [a.subject for a in result.attributions] == ["(uncommitted change in working tree)"]


def test_blame_limit_zero_asks_for_no_commits(brain: Path, monkeypatch):
    monkeypatch.chdir(brain)
    assert blame("scripts/run.py", limit=0).attributions == []


def test_blame_limit_zero_of_a_deleted_file_asks_for_no_commits(brain: Path, monkeypatch):
    _git(brain, "rm", "-q", "scripts/run.py")
    _git(brain, "commit", "-qm", "chore: drop run")
    monkeypatch.chdir(brain)
    assert blame("scripts/run.py", limit=0).attributions == []


def test_blame_tracked_symlink_loop_names_its_own_history(brain: Path, monkeypatch):
    (brain / "loop").symlink_to("loop")
    _git(brain, "add", "loop")
    _git(brain, "commit", "-qm", "chore: add loop\n\nGit-Session-Id: sess-run")
    monkeypatch.chdir(brain)
    result = blame("loop")
    assert [a.subject for a in result.attributions] == ["chore: add loop"]


@pytest.mark.parametrize("failure", ["git-error", "missing-root", "unreadable-root"])
def test_blame_survives_a_failed_superproject_query(brain: Path, monkeypatch, failure: str):
    """A rejected or inaccessible root still allows reading its rotated records."""
    real_run = subprocess.run

    def _failed_probe(args, **kwargs):
        if "--show-superproject-working-tree" in args:
            if failure == "missing-root":
                raise FileNotFoundError("root removed before probe")
            if failure == "unreadable-root":
                raise PermissionError("root inaccessible during probe")
            raise subprocess.CalledProcessError(128, args, stderr="fatal: cannot inspect root")
        return real_run(args, **kwargs)

    _rotate_records_to_archive(brain)
    monkeypatch.setattr(subprocess, "run", _failed_probe)
    monkeypatch.chdir(brain)
    result = blame("scripts/run.py")
    assert [a.session_id for a in result.attributions] == ["sess-run"]
    assert result.attributions[0].category == "code"


def test_blame_survives_an_unsupported_superproject_query(brain: Path, monkeypatch):
    """Use real git's unknown-option echo, not a fabricated nonzero exit."""
    real_run = subprocess.run
    probes = []

    def _unsupported_probe(args, **kwargs):
        if "--show-superproject-working-tree" in args:
            args = [
                "--unsupported-superproject-query-for-test"
                if arg == "--show-superproject-working-tree"
                else arg
                for arg in args
            ]
            result = real_run(args, **kwargs)
            assert result.returncode == 0
            assert result.stdout.strip() == "--unsupported-superproject-query-for-test"
            probes.append(result.stdout)
            return result
        return real_run(args, **kwargs)

    _rotate_records_to_archive(brain)
    monkeypatch.setattr(subprocess, "run", _unsupported_probe)
    monkeypatch.chdir(brain)
    result = blame("scripts/run.py")
    assert len(probes) == 1
    assert [a.session_id for a in result.attributions] == ["sess-run"]
    assert result.attributions[0].category == "code"


@pytest.mark.parametrize("target", ["nowhere", "link"], ids=["dangling", "loop"])
def test_blame_untracked_symlink_has_no_commits_yet(brain: Path, monkeypatch, target: str):
    """An untracked symlink exists on disk even when ``exists()`` can't follow it."""
    (brain / "link").symlink_to(target)
    monkeypatch.chdir(brain)
    with pytest.raises(ValueError, match="link has no commits yet"):
        blame("link")
