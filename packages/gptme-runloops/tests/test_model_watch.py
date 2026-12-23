"""Tests for the model-launch watcher."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_runloops import model_watch
from gptme_runloops.cli import main
from gptme_runloops.model_watch import WatchError, poll

OLD = {"claude-opus-5.5": 1, "gpt-6.2": 1, "claude-opus-5.5:thinking": 1}
NEW = {**OLD, "claude-opus-5.6": 1797840000, "claude-opus-5.6-20261221": 2, "gpt-7": 3}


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
    assert result.dispatched == ["claude-opus-5.6"]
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
    assert (result.failed, result.dispatched) == (["claude-opus-5.6"], [])
    assert do_poll(state, NEW)[0].dispatched == ["claude-opus-5.6"]


def test_ok_exit_counts_as_dispatched(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    do_poll(state, OLD)
    result, _ = do_poll(state, NEW, exit_code=4, ok_exits=(0, 4))
    assert result.dispatched == ["claude-opus-5.6"]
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
    assert result.pending == ["claude-opus-5.6"] and calls == []
    assert state.read_text() == before


@pytest.mark.parametrize("damaged", ["", "[]", '{"seen": "claude-opus-5.6"}'])
def test_damaged_state_is_not_a_first_poll(tmp_path: Path, damaged: str) -> None:
    state = tmp_path / "seen.json"
    state.write_text(damaged)
    with pytest.raises(WatchError):
        do_poll(state, NEW)
    assert state.read_text() == damaged


def test_first_member_of_an_unlaunched_family_dispatches(tmp_path: Path) -> None:
    state = tmp_path / "seen.json"
    result, _ = do_poll(state, OLD, patterns=[r"gpt-7(\.\d+)?"])
    assert result.seeded and result.listed == 0
    result, _ = do_poll(state, NEW, patterns=[r"gpt-7(\.\d+)?"])
    assert result.dispatched == ["gpt-7"]


def test_empty_catalog_does_not_seed(tmp_path: Path) -> None:
    with pytest.raises(WatchError):
        do_poll(tmp_path / "seen.json", {})
    assert not (tmp_path / "seen.json").exists()


def test_cli_dry_run_does_not_claim_to_have_recorded(
    tmp_path: Path, monkeypatch
) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"data": [{"id": "vendor/claude-opus-5.5"}]}))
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
        entries = [{"id": f"vendor/{m}", "created": c} for m, c in models.items()]
        catalog.write_text(json.dumps({"data": entries}))
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 0, result.output
    assert "dispatched: claude-opus-5.6" in result.output
    assert json.loads(out.read_text()) == ["--thread", "claude-opus-5.6"]

    catalog.write_text("not json")
    assert CliRunner().invoke(main, args).exit_code == 1
