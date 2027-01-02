"""What ``stats`` and ``runs`` print, and how they group sessions."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from gptme_sessions import SessionRecord, SessionStore
from gptme_sessions.cli import cli
from gptme_sessions.store import compute_run_analytics, format_run_analytics, format_stats


def _stats_text(records: list[SessionRecord], tmp_path: Path, **kwargs) -> str:
    buf = io.StringIO()
    format_stats(SessionStore(sessions_dir=tmp_path).stats(records), buf, **kwargs)
    return buf.getvalue()


def test_stats_projects_are_home_relative_paths(tmp_path: Path):
    """One folder on two machines is one project; a shared last name is not."""
    records = [
        SessionRecord(project="/home/erin/code/app"),
        SessionRecord(project="/Users/erin/code/app/"),
        SessionRecord(project="~/code/app"),
        SessionRecord(project="/root/code/app"),
        SessionRecord(project="/home/erin/evals/a/cwd"),
        SessionRecord(project="/home/erin/evals/b/cwd"),
        SessionRecord(project="/home/erin"),
        SessionRecord(project="/homework/app"),
        SessionRecord(project="/"),
    ]
    by_project = SessionStore(sessions_dir=tmp_path).stats(records)["by_project"]
    assert {k: v["total"] for k, v in by_project.items()} == {
        "~/code/app": 4,
        "~/evals/a/cwd": 1,
        "~/evals/b/cwd": 1,
        "~": 1,
        "/homework/app": 1,
        "/": 1,
    }


def test_stats_groups_are_ranked_by_size(tmp_path: Path):
    sizes = {"a-model": 1, "b-model": 3, "c-model": 2, "d-model": 2}
    records = [SessionRecord(model=m) for m, n in sizes.items() for _ in range(n)]
    stats = SessionStore(sessions_dir=tmp_path).stats(records)
    assert list(stats["by_model"]) == ["b-model", "c-model", "d-model", "a-model"]


def test_format_stats_cuts_long_tables_and_counts_the_rest(tmp_path: Path):
    records = [
        SessionRecord(project=f"/home/erin/p{i:02d}") for i in range(12) for _ in range(20 - i)
    ]
    cut = _stats_text(records, tmp_path)
    assert "~/p09" in cut and "~/p10" not in cut
    assert "… 2 more with 19 session(s)" in cut
    full = _stats_text(records, tmp_path, top=0)
    assert "~/p11" in full and " more with " not in full


def test_format_stats_leaves_out_a_breakdown_of_unknowns(tmp_path: Path):
    assert "By run type" not in _stats_text([SessionRecord(run_type="unknown")] * 2, tmp_path)
    assert "By run type" in _stats_text([SessionRecord(run_type="autonomous")] * 2, tmp_path)


def test_format_stats_says_where_a_model_ran(tmp_path: Path):
    records = [SessionRecord(model="m1", harness="codex")] * 3
    assert "codex 3" not in _stats_text(records, tmp_path)
    records += [SessionRecord(model="m1", harness="gptme"), SessionRecord(model="m2", harness="pi")]
    out = _stats_text(records, tmp_path)
    assert "codex 3, gptme 1" in out
    assert next(line for line in out.splitlines() if "m2" in line).endswith("pi")


def test_format_stats_duration_is_not_swamped_by_one_long_session(tmp_path: Path):
    """A session left open for days moves neither the median nor the 90% mark."""
    records = [SessionRecord(duration_seconds=600) for _ in range(19)]
    records.append(SessionRecord(duration_seconds=10 * 86400))
    assert "Duration: median 10m, 90% under 10m" in _stats_text(records, tmp_path)


def test_format_run_analytics_bars_are_in_proportion(tmp_path: Path):
    """Counts over 40 used to get the same full-width bar."""
    records = [
        SessionRecord(duration_seconds=seconds, timestamp=f"2026-03-0{day}T10:00:00+00:00")
        for seconds, day, n in ((30, 1, 200), (120, 4, 100), (600, 4, 1))
        for _ in range(n)
    ]
    buf = io.StringIO()
    format_run_analytics(compute_run_analytics(records), buf)
    rows = {
        line.split()[0]: line.count("#") for line in buf.getvalue().splitlines() if line.strip()
    }
    assert (rows["<1m"], rows["1-5m"], rows["5-15m"], rows["30m+"]) == (40, 20, 1, 0)
    assert rows["2026-03-01"] == 40
    # Days without a run are listed, so a gap is visible.
    assert rows["2026-03-02"] == rows["2026-03-03"] == 0


def test_format_run_analytics_leaves_out_breakdowns_of_unknowns():
    buf = io.StringIO()
    format_run_analytics(compute_run_analytics([SessionRecord(outcome="noop")] * 2), buf)
    assert "NOOP share: 2/2 (100%)" in buf.getvalue()
    assert "NOOP rate by" not in buf.getvalue()


def _invoke(args: list[str], tmp_path: Path) -> tuple[int, str]:
    result = CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path), *args])
    return result.exit_code, result.output


def test_exclude_project(tmp_path: Path):
    """Left-out projects are in neither the totals nor an all-records fallback."""
    store = SessionStore(sessions_dir=tmp_path)
    for project in ("/home/erin/replay/cwd", "/home/erin/replay/cwd", "/home/erin/app"):
        store.append(SessionRecord(project=project, harness="gptme"))
    store.append(SessionRecord(harness="gptme"))
    with patch("gptme_session_records.cli._discover_all", return_value=[]):
        rc, out = _invoke(["stats", "--json", "--exclude-project", "replay"], tmp_path)
        assert rc == 0
        assert json.loads(out)["total"] == 2
        rc, out = _invoke(["stats", "--exclude-project", "replay"], tmp_path)
        assert "Left out by --exclude-project: 2 session(s)" in out
        args = ["--project", "replay", "--exclude-project", "cwd"]
        rc, out = _invoke(["stats", *args], tmp_path)
        assert "No records match your filters." in out
        rc, out = _invoke(["runs", "--json", "--exclude-project", "replay"], tmp_path)
        assert json.loads(out)["total"] == 2


def test_runs_says_when_the_exclusion_left_nothing(tmp_path: Path):
    SessionStore(sessions_dir=tmp_path).append(SessionRecord(project="/home/erin/app"))
    rc, out = _invoke(["runs", "--exclude-project", "home"], tmp_path)
    assert rc == 0
    assert "--exclude-project left out all 1" in out
    assert "No runs found" not in out


@pytest.mark.parametrize(
    "text", ["~/evals", "/home/erin/evals", "/Users/other/evals", "vals/a", "…als/a/cwd"]
)
def test_projects_are_found_by_the_label_that_is_shown(tmp_path: Path, text: str):
    """Copied from a table, or expanded by the shell on another machine."""
    store = SessionStore(sessions_dir=tmp_path)
    for project in ("/home/erin/evals/a/cwd", "/Users/erin/evals/a/cwd", "/home/erin/app"):
        store.append(SessionRecord(project=project))
    with patch("gptme_session_records.cli._discover_all", return_value=[]):
        for option, total in (("--exclude-project", 1), ("--project", 2)):
            rc, out = _invoke(["stats", "--json", option, text], tmp_path)
            assert (rc, json.loads(out)["total"]) == (0, total)


def test_query_stats_lists_every_group(tmp_path: Path, capsys):
    """It has no --top, so it must not cut rows that nothing can bring back."""
    store = SessionStore(sessions_dir=tmp_path)
    for i in range(12):
        store.append(SessionRecord(project=f"/home/erin/p{i:02d}"))
    rc, out = _invoke(["query", "--stats"], tmp_path)
    assert rc == 0
    out += capsys.readouterr().out
    assert all(f"~/p{i:02d}" in out for i in range(12))
