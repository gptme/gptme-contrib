"""Tests for the model-launch watcher."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_runloops import model_watch
from gptme_runloops.cli import main
from gptme_runloops.model_watch import WatchError, poll

A = "anthropic/"
OLD = {
    f"{A}claude-opus-5.5": 1,
    "openai/gpt-6.2": 1,
    f"{A}claude-opus-5.5:thinking": 1,
}
NEW = {
    **OLD,
    f"{A}claude-opus-5.6": 1797840000,
    f"{A}claude-opus-5.6-20261221": 2,
    "somevendor/claude-sonnet-6": 4,
    "openai/gpt-7": 3,
}


def do_poll(state: Path, catalog: dict, exit_code: int = 0, **kw):
    calls: list[list[str]] = []

    def run(argv: list[str]) -> int:
        calls.append(argv)
        return exit_code

    command = ["ingest", "--thread", "{id}", "--summary", "{summary}"]
    return poll(state, command, fetch=lambda: catalog, run=run, **kw), calls


def test_first_poll_seeds_then_one_launch_dispatches_once(tmp_path: Path) -> None:
    state = tmp_path / "sub" / "seen.json"
    result, calls = do_poll(state, OLD)
    assert result.seeded and calls == []

    result, calls = do_poll(state, NEW)
    assert result.dispatched == [f"{A}claude-opus-5.6"]
    assert calls == [
        [
            "ingest",
            "--thread",
            "claude-opus-5.6",
            "--summary",
            "New model listed: claude-opus-5.6 (published 2026-12-21T08:00Z)",
        ]
    ]
    # Unchanged, delisted and relisted catalogs stay quiet.
    for catalog in (NEW, OLD, NEW):
        assert do_poll(state, catalog)[1] == []


def test_failed_dispatch_is_retried(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    result, _ = do_poll(state, NEW, exit_code=2)
    assert (result.failed, result.dispatched) == ([f"{A}claude-opus-5.6"], [])
    assert do_poll(state, NEW)[0].dispatched == [f"{A}claude-opus-5.6"]


def test_ok_exit_counts_as_dispatched(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    result, _ = do_poll(state, NEW, exit_code=4, ok_exits=(0, 4))
    assert result.dispatched == [f"{A}claude-opus-5.6"]
    assert do_poll(state, NEW)[1] == []


def test_state_is_per_consumer(tmp_path: Path) -> None:
    for name in ("a.json", "b.json"):
        do_poll(tmp_path / name, OLD)
    assert do_poll(tmp_path / "a.json", NEW)[0].dispatched
    assert do_poll(tmp_path / "b.json", NEW)[0].dispatched


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    assert do_poll(state, OLD, dry_run=True)[0].seeded and not state.exists()
    do_poll(state, OLD)
    before = state.read_text()
    result, calls = do_poll(state, NEW, dry_run=True)
    assert result.pending == [f"{A}claude-opus-5.6"] and calls == []
    assert state.read_text() == before


@pytest.mark.parametrize(
    "damaged",
    ["", "[]", '{"seen": "claude-opus-5.6"}', '{"seen": [["a"]]}', '{"seen": [{}, 3]}'],
)
def test_damaged_state_is_not_a_first_poll(tmp_path: Path, damaged: str) -> None:
    state = tmp_path / "seen.json"
    state.write_text(damaged)
    with pytest.raises(WatchError):
        do_poll(state, NEW)
    assert state.read_text() == damaged


def test_first_member_of_an_unlaunched_family_dispatches(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    result, _ = do_poll(state, OLD, patterns=[r"openai/gpt-7(\.\d+)?"])
    assert result.seeded and result.listed == 0
    result, _ = do_poll(state, NEW, patterns=[r"openai/gpt-7(\.\d+)?"])
    assert result.dispatched == ["openai/gpt-7"]


def test_widening_the_pattern_does_not_replay_the_existing_catalog(
    tmp_path: Path,
) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)  # seeded with the default (Anthropic) pattern
    result, calls = do_poll(state, OLD, patterns=[r"openai/gpt-\d+(?:\.\d+)?"])
    assert result.listed == 1 and calls == []


def test_widening_does_not_replay_models_listed_since_the_seed(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    do_poll(state, NEW)  # openai/gpt-7 appears; the default pattern ignores it
    result, calls = do_poll(state, NEW, patterns=[r"openai/gpt-\d+(?:\.\d+)?"])
    assert result.listed == 2 and calls == []


def test_a_third_party_vendor_does_not_match_the_default(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    result, _ = do_poll(state, NEW)
    assert "somevendor/claude-sonnet-6" not in result.dispatched
    assert result.listed == 2  # opus-5.5 and opus-5.6 only


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_a_timed_out_command_kills_what_it_spawned(tmp_path: Path, monkeypatch) -> None:
    pidfile = tmp_path / "child.pid"
    script = (
        "import subprocess,sys,time;"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
        f"open({str(pidfile)!r},'w').write(str(p.pid));time.sleep(60)"
    )
    # Long enough for the wrapper to start Python and spawn the grandchild.
    monkeypatch.setattr(model_watch, "COMMAND_TIMEOUT", 6)
    assert model_watch._run([sys.executable, "-c", script]) == -1
    pid = int(pidfile.read_text())

    def alive() -> bool:
        try:
            # A killed grandchild may linger as a zombie until its new parent reaps it.
            return (
                Path(f"/proc/{pid}/stat")
                .read_text(encoding="utf-8")
                .split(")")[-1]
                .split()[0]
                != "Z"
            )
        except (FileNotFoundError, ProcessLookupError):
            return False

    deadline = time.time() + 5
    while time.time() < deadline and alive():
        time.sleep(0.1)
    if alive():
        os.kill(pid, 9)
        pytest.fail("grandchild survived the timeout")


def test_a_malformed_pattern_is_a_watch_error_not_a_traceback(tmp_path: Path) -> None:
    with pytest.raises(WatchError, match="bad --pattern"):
        do_poll(tmp_path / "seen.json", OLD, patterns=["anthropic/claude-(opus"])
    assert not (tmp_path / "seen.json").exists()


def test_empty_catalog_does_not_seed(tmp_path: Path) -> None:
    with pytest.raises(WatchError):
        do_poll(tmp_path / "seen.json", {})
    assert not (tmp_path / "seen.json").exists()


def test_cli_dry_run_does_not_claim_to_have_recorded(
    tmp_path: Path, monkeypatch
) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"data": [{"id": "anthropic/claude-opus-5.5"}]}))
    monkeypatch.setattr(model_watch, "CATALOG_URL", catalog.as_uri())
    args = ["model-watch", "--state", str(tmp_path / "s.json"), "--", "true"]
    dry = CliRunner().invoke(main, [*args[:-2], "--dry-run", *args[-2:]])
    assert dry.exit_code == 0 and "would record" in dry.output
    assert not (tmp_path / "s.json").exists()
    assert "recorded 1 " in CliRunner().invoke(main, args).output


def test_cli_runs_a_real_command(tmp_path: Path, monkeypatch) -> None:
    catalog = tmp_path / "catalog.json"
    out = tmp_path / "out.json"
    state = tmp_path / "seen.json"
    script = f"import json,sys; json.dump(sys.argv[1:], open({str(out)!r}, 'w')); sys.exit(4)"
    args = ["model-watch", "--state", str(state), "--ok-exit", "4", "--"]
    args += [sys.executable, "-c", script, "--thread", "{id}"]
    monkeypatch.setattr(model_watch, "CATALOG_URL", catalog.as_uri())
    for models in (OLD, NEW):
        entries = [{"id": m, "created": c} for m, c in models.items()]
        catalog.write_text(json.dumps({"data": entries}))
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 0, result.output
    assert "dispatched: anthropic/claude-opus-5.6" in result.output
    assert json.loads(out.read_text()) == ["--thread", "claude-opus-5.6"]

    catalog.write_text("not json")
    assert CliRunner().invoke(main, args).exit_code == 1


def test_a_poll_that_finds_another_running_skips(tmp_path: Path) -> None:
    from gptme_runloops.utils.lock import RunLoopLock

    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    held = RunLoopLock(tmp_path, f"model-watch-{state.name}")
    assert held.acquire(record=False)
    try:
        result, calls = do_poll(state, NEW)
    finally:
        held.release()
    assert result.busy and calls == []
    result, calls = do_poll(state, NEW)  # the skipped launch is still new
    assert result.dispatched == ["anthropic/claude-opus-5.6"]


def test_a_pattern_matching_nothing_does_not_swallow_a_launch(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    typo = [r"openai/gpt7"]
    result, _ = do_poll(state, NEW, patterns=typo)
    assert result.listed == 0
    result, calls = do_poll(state, NEW, patterns=[r"openai/gpt-\d+"])
    assert result.dispatched == ["openai/gpt-7"]


def test_one_mistyped_pattern_among_good_ones_does_not_swallow_a_launch(
    tmp_path: Path,
) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    good, typo = rf"{A}claude-opus-\d+(?:\.\d+)?", r"openai/gpt7"
    result, _ = do_poll(state, NEW, patterns=[good, typo])
    assert result.unmatched == [typo]
    result, _ = do_poll(state, NEW, patterns=[good, r"openai/gpt-\d+"])
    assert result.dispatched == ["openai/gpt-7"]


def test_cli_warns_when_the_pattern_matches_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"data": [{"id": "anthropic/claude-opus-5.5"}]}))
    monkeypatch.setattr(model_watch, "CATALOG_URL", catalog.as_uri())
    args = [
        "model-watch",
        "--state",
        str(tmp_path / "s.json"),
        "--pattern",
        "openai/gpt7",
        "--",
        "true",
    ]
    CliRunner().invoke(main, args)  # first poll seeds
    again = CliRunner().invoke(main, args)
    assert again.exit_code == 0 and "matched no catalog ids" in again.output


@pytest.mark.parametrize(
    "created", [10**20, "1700000000", float("nan"), [1], True, -1, 0, -1.5]
)
def test_a_bad_publish_time_does_not_stop_the_dispatch(tmp_path: Path, created) -> None:
    state = tmp_path / "s"
    do_poll(state, OLD)
    result, calls = do_poll(state, {**OLD, f"{A}claude-opus-5.6": created})
    assert result.dispatched == [f"{A}claude-opus-5.6"]
    assert calls[0][-1] == "New model listed: claude-opus-5.6 (publish time unknown)"


@pytest.mark.parametrize("row", [{"id": 7}, {"created": 1}, None, "a/c"])
def test_a_malformed_catalog_row_is_skipped(tmp_path, monkeypatch, row) -> None:
    catalog = tmp_path / "models.json"
    catalog.write_text(json.dumps({"data": [row, {"id": "a/b", "created": 1}]}))
    monkeypatch.setattr(model_watch, "CATALOG_URL", catalog.as_uri())
    assert model_watch.fetch_catalog() == {"a/b": 1}
