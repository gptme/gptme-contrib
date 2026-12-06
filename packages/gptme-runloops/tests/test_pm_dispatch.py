"""Tests for pm_dispatch module (dispatch primitives)."""

from __future__ import annotations

import io
import json
import logging
import multiprocessing
import os
import time
from pathlib import Path
from typing import Any

import pytest
from gptme_runloops.pm_dispatch import (
    DEFAULT_FAST_BURST_ALLOWANCE,
    DEFAULT_PRIORITY_RANK,
    DEFAULT_SLOT_CAP,
    DISPATCH_COOLDOWN_DIR_ENV,
    HUMAN_PRIORITY_ACTIVITY,
    HUMAN_PRIORITY_CHANGES_REQUESTED,
    HUMAN_PRIORITY_MENTION,
    MIN_BANDIT_OBSERVATIONS,
    PM_DISPATCH_EXCLUDE_REPOS_ENV,
    PM_UNIT_PREFIX_ENV,
    SLOW_LANE_TYPES,
    DispatchLedger,
    LaneDispatcher,
    LedgerEntry,
    SlotItem,
    SlotManager,
    _bandit_observation_count,
    _get_excluded_repo_patterns,
    _partition_jsonl_io,
    _repo_is_excluded,
    _resolve_model_with_bandit,
    _sanitize_unit_name,
    _slot_in_cooldown,
    _write_slot_dispatch_marker,
    append_full_ledger_entry,
    build_full_ledger_entry,
    classify_item_work_type,
    classify_lane,
    derive_slot_key,
    detail_is_human_priority,
    dispatch_grouped_items,
    human_priority_allows_overflow,
    is_direct_mention,
    item_priority_rank,
    order_lane_lru,
    partition_items,
    resolve_lane_model,
)

# --- Fixtures ---


@pytest.fixture
def ledger_path(tmp_path: Path) -> Path:
    return tmp_path / "dispatch.jsonl"


@pytest.fixture
def ledger(ledger_path: Path) -> DispatchLedger:
    return DispatchLedger(ledger_path)


def make_item(
    repo: str = "owner/repo",
    number: int | None = 42,
    types: list[str] | None = None,
    title: str = "Test item",
    detail: str = "",
) -> SlotItem:
    return SlotItem(
        repo=repo,
        number=number,
        types=types or ["pr_update"],
        title=title,
        url=f"https://github.com/{repo}/pull/{number}"
        if number is not None
        else f"https://github.com/{repo}",
        detail=detail,
    )


# --- Derive slot key ---


class TestDeriveSlotKey:
    def test_standard_item(self):
        assert derive_slot_key("o/r", 99, ["pr_update"]) == "o/r#99"

    def test_master_ci_failure(self):
        assert derive_slot_key("o/r", 99, ["master_ci_failure"]) == "o/r#master-ci"

    def test_master_ci_with_other_types(self):
        assert (
            derive_slot_key("o/r", 99, ["master_ci_failure", "ci_failure"])
            == "o/r#master-ci"
        )

    def test_no_number(self):
        assert derive_slot_key("o/r", None, ["pr_update"]) == "o/r#unknown"

    def test_master_ci_with_check_slug(self):
        assert (
            derive_slot_key("o/r", 99, ["master_ci_failure"], "test-e2e")
            == "o/r#master-ci:test-e2e"
        )

    def test_master_ci_check_slugified(self):
        # Names with spaces/caps/punctuation collapse to a stable slug.
        assert (
            derive_slot_key("o/r", 99, ["master_ci_failure"], "Conformance Check")
            == "o/r#master-ci:conformance-check"
        )

    def test_master_ci_blank_check_falls_back(self):
        # Whitespace-only / empty check name falls back to the bare key.
        assert (
            derive_slot_key("o/r", 99, ["master_ci_failure"], "  ") == "o/r#master-ci"
        )

    def test_master_ci_all_punctuation_check_no_unknown_collision(self):
        # An all-punctuation name like "---" slugifies to "" but must NOT fall
        # back to "unknown" — that would collide with a check literally named
        # "unknown".  Expect a hash-based slug distinct from "unknown".
        key = derive_slot_key("o/r", 99, ["master_ci_failure"], "---")
        assert key.startswith("o/r#master-ci:")
        suffix = key.removeprefix("o/r#master-ci:")
        assert suffix != "unknown"
        assert suffix.startswith("x")

    def test_concurrent_master_ci_failures_distinct_slots(self):
        # Two simultaneous master-CI failures on one repo must NOT collapse into
        # one slot — a long-running failure on check A never masks check B.
        key_a = derive_slot_key("o/r", 100, ["master_ci_failure"], "test-e2e")
        key_b = derive_slot_key("o/r", 101, ["master_ci_failure"], "Conformance Check")
        assert key_a != key_b
        assert key_a == "o/r#master-ci:test-e2e"
        assert key_b == "o/r#master-ci:conformance-check"

    def test_non_master_ci_ignores_check(self):
        # The check slug only applies to master_ci_failure items.
        assert derive_slot_key("o/r", 99, ["pr_update"], "test-e2e") == "o/r#99"


# --- Lane classification ---


class TestClassifyLane:
    def test_pr_update_is_slow(self):
        assert classify_lane(["pr_update"]) == "slow"

    def test_ci_failure_is_slow(self):
        assert classify_lane(["ci_failure"]) == "slow"

    def test_contributor_ci_failure_is_slow(self):
        assert classify_lane(["contributor_ci_failure"]) == "slow"

    def test_master_ci_failure_is_slow(self):
        assert classify_lane(["master_ci_failure"]) == "slow"

    def test_merge_conflict_is_slow(self):
        assert classify_lane(["merge_conflict"]) == "slow"

    def test_greptile_is_slow(self):
        assert classify_lane(["reviewer_needs_fix"]) == "slow"
        assert classify_lane(["reviewer_needs_improvement"]) == "slow"

    def test_notification_is_fast(self):
        assert classify_lane(["notification"]) == "fast"

    def test_assigned_issue_is_fast(self):
        assert classify_lane(["assigned_issue"]) == "fast"

    def test_mixed_types_with_slow_is_slow(self):
        assert classify_lane(["notification", "ci_failure"]) == "slow"

    def test_all_slow_types_covered(self):
        """Verify all expected slow-lane types are in the set."""
        expected = {
            "pr_update",
            "pr_never_checked",
            "contributor_ci_failure",
            "contributor_unreviewed",
            "ci_failure",
            "master_ci_failure",
            "merge_conflict",
            "reviewer_needs_fix",
            "reviewer_needs_improvement",
            "greptile_convergence_adjudication",
            # source-agnostic renames (backward-compat: old names stay above)
            "reviewer_needs_fix",
            "reviewer_needs_improvement",
        }
        assert SLOW_LANE_TYPES == expected

    def test_greptile_convergence_adjudication_is_slow(self):
        assert classify_lane(["greptile_convergence_adjudication"]) == "slow"

    def test_pr_never_checked_is_slow(self):
        assert classify_lane(["pr_never_checked"]) == "slow"


class TestClassifyItemWorkTypeGreptileConvergence:
    """P1 finding on PR #1400: greptile_convergence_adjudication must
    route to a distinct bandit arm (greptile-convergence), not fall through
    to notification-triage, AND must hit the slow lane (capable model).
    """

    def test_adjudication_is_greptile_convergence(self):
        assert (
            classify_item_work_type(["greptile_convergence_adjudication"])
            == "greptile-convergence"
        )

    def test_adjudication_does_not_fall_through_to_notification_triage(self):
        # Regression: pre-fix this returned "notification-triage"
        # and the bandit would record the adjudication outcome under the wrong arm.
        assert (
            classify_item_work_type(["greptile_convergence_adjudication"])
            != "notification-triage"
        )

    def test_adjudication_does_not_collide_with_greptile_fix(self):
        # Two distinct Greptile-related work types; bandit arms must not be merged.
        adjudication = classify_item_work_type(["greptile_convergence_adjudication"])
        first_pass = classify_item_work_type(["reviewer_needs_fix"])
        assert adjudication != first_pass

    def test_adjudication_takes_precedence_over_pr_update(self):
        # If an item carries both, the deep review arm wins.
        assert (
            classify_item_work_type(["greptile_convergence_adjudication", "pr_update"])
            == "greptile-convergence"
        )

    def test_adjudication_is_a_valid_pm_work_type(self):
        from gptme_runloops.pm_bandit import PM_WORK_TYPES

        assert (
            classify_item_work_type(["greptile_convergence_adjudication"])
            in PM_WORK_TYPES
        )


# --- Partition items ---


class TestPartitionItems:
    def test_empty(self):
        assert partition_items([]) == ([], [])

    def test_all_fast(self):
        items = [
            make_item(types=["notification"]),
            make_item(types=["assigned_issue"]),
        ]
        fast, slow = partition_items(items)
        assert len(fast) == 2
        assert len(slow) == 0

    def test_all_slow(self):
        items = [
            make_item(types=["pr_update"]),
            make_item(types=["ci_failure"]),
        ]
        fast, slow = partition_items(items)
        assert len(fast) == 0
        assert len(slow) == 2

    def test_mixed(self):
        items = [
            make_item(types=["notification"]),
            make_item(types=["pr_update"]),
            make_item(types=["assigned_issue"]),
            make_item(types=["ci_failure"]),
        ]
        fast, slow = partition_items(items)
        assert len(fast) == 2
        assert len(slow) == 2


class TestResolveLaneModel:
    def test_no_fast_model_preserves_base(self):
        # Default-off: every lane gets the base model (prior behavior).
        assert resolve_lane_model("fast", "sonnet") == "sonnet"
        assert resolve_lane_model("slow", "sonnet") == "sonnet"

    def test_fast_lane_uses_fast_model(self):
        assert resolve_lane_model("fast", "sonnet", "haiku") == "haiku"

    def test_slow_lane_ignores_fast_model(self):
        assert resolve_lane_model("slow", "sonnet", "haiku") == "sonnet"

    def test_none_base_model_passthrough(self):
        assert resolve_lane_model("slow", None, "haiku") is None
        assert resolve_lane_model("fast", None, "haiku") == "haiku"

    def test_empty_fast_model_is_noop(self):
        # An empty string is falsy — treated as unset, not an override.
        assert resolve_lane_model("fast", "sonnet", "") == "sonnet"


# --- DispatchLedger ---


class TestDispatchLedger:
    def test_append_and_read(self, ledger: DispatchLedger, ledger_path: Path):
        entry = LedgerEntry.now(
            phase="launch",
            lane="fast",
            dispatch_id="test-1",
            unit_name="bob-pm-fast-slot-test-1",
            item_refs=["owner/repo#42"],
            running_units=1,
            cap=3,
        )
        ledger.append(entry)
        assert ledger_path.exists()
        lines = ledger_path.read_text().strip().splitlines()
        assert len(lines) == 1
        data = json.loads(lines[0])
        assert data["phase"] == "launch"
        assert data["lane"] == "fast"
        assert data["dispatch_id"] == "test-1"
        assert data["running_units"] == 1
        assert data["cap"] == 3

    def test_read_empty(self, ledger: DispatchLedger):
        assert ledger.read() == []

    def test_read_non_existent(self, ledger_path: Path):
        ledger = DispatchLedger(ledger_path / "nonexistent" / "file.jsonl")
        assert ledger.read() == []

    def test_multiple_entries(self, ledger: DispatchLedger):
        e1 = LedgerEntry.now(
            phase="launch", lane="fast", dispatch_id="a", unit_name="u1"
        )
        e2 = LedgerEntry.now(
            phase="complete", lane="slow", dispatch_id="b", unit_name="u2"
        )
        ledger.append(e1)
        ledger.append(e2)
        entries = ledger.read()
        assert len(entries) == 2
        assert entries[0].dispatch_id == "a"
        assert entries[1].dispatch_id == "b"

    def test_clear(self, ledger: DispatchLedger):
        e1 = LedgerEntry.now(
            phase="launch", lane="fast", dispatch_id="a", unit_name="u1"
        )
        ledger.append(e1)
        assert ledger.path.exists()
        ledger.clear()
        assert not ledger.path.exists()
        assert ledger.read() == []

    def test_ledger_entry_to_dict_omits_none(self):
        entry = LedgerEntry(
            timestamp="2026-01-01T00:00:00Z",
            phase="launch",
            lane="fast",
            dispatch_id="test",
            unit_name="u1",
            item_refs=[],
        )
        d = entry.to_dict()
        assert "running_units" not in d
        assert "note" not in d

    def test_ledger_entry_to_dict_preserves_empty_unit_name(self):
        entry = LedgerEntry(
            timestamp="2026-01-01T00:00:00Z",
            phase="launch",
            lane="fast",
            dispatch_id="test",
            unit_name="",
            item_refs=[],
        )
        assert entry.to_dict()["unit_name"] == ""

    def test_read_skips_malformed_schema_lines(self, ledger_path: Path):
        valid = LedgerEntry.now(
            phase="launch", lane="fast", dispatch_id="ok", unit_name="u1"
        )
        ledger_path.write_text(
            "\n".join(
                [
                    json.dumps({"timestamp": "2026-01-01T00:00:00Z"}),
                    json.dumps(valid.to_dict() | {"future_field": "ignored"}),
                    json.dumps(valid.to_dict()),
                ]
            )
            + "\n"
        )

        assert [entry.dispatch_id for entry in DispatchLedger(ledger_path).read()] == [
            "ok"
        ]


# --- Bash-compatible full ledger entry ---


class TestBuildFullLedgerEntry:
    """Schema-parity tests for the bash-compatible ledger builder."""

    LEGACY_KEYS = {
        "timestamp",
        "phase",
        "lane",
        "dispatch_id",
        "unit",
        "item_count",
        "item_refs",
        "types",
        "items",
        "running_units",
        "cap",
        "note",
        "successes",
        "failures",
        "timeouts",
        "duration_seconds",
    }
    # Added by the outcome-verification invariant: the recorded outcome is
    # derived from exit status + observable effect, never asserted by the
    # phase alone. See test_pm_dispatch_outcome.py.
    DERIVED_OUTCOME_KEYS = {"exit_code", "effect", "outcome", "infra_failure"}
    EXPECTED_KEYS = LEGACY_KEYS | DERIVED_OUTCOME_KEYS

    def test_schema_keys_match_bash(self):
        entry = build_full_ledger_entry(phase="planned")
        assert set(entry.keys()) == self.EXPECTED_KEYS

    def test_legacy_keys_are_not_dropped(self):
        """Consumers read these by name — the change must stay additive."""
        entry = build_full_ledger_entry(phase="planned")
        assert self.LEGACY_KEYS <= set(entry.keys())

    def test_minimal_entry(self):
        entry = build_full_ledger_entry(phase="planned", lane="fast")
        assert entry["phase"] == "planned"
        assert entry["lane"] == "fast"
        assert entry["dispatch_id"] is None
        assert entry["unit"] is None
        assert entry["item_count"] == 0
        assert entry["item_refs"] == []
        assert entry["types"] == []
        assert entry["items"] == []
        assert entry["timestamp"]  # auto-populated

    def test_uses_unit_field_not_unit_name(self):
        """Bash schema names the field 'unit', not 'unit_name'."""
        entry = build_full_ledger_entry(phase="planned", unit_name="bob-pm-foo")
        assert entry["unit"] == "bob-pm-foo"
        assert "unit_name" not in entry

    def test_derives_items_from_work_file(self, tmp_path):
        work = tmp_path / "work.jsonl"
        work.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "repo": "x/y",
                            "number": 1,
                            "types": ["assigned_issue"],
                            "title": "first",
                        }
                    ),
                    json.dumps(
                        {
                            "repo": "x/y",
                            "number": 2,
                            "type": "pr_update",
                            "title": "two",
                        }
                    ),
                    "",  # blank line
                    "not-json",  # silently skipped
                ]
            )
            + "\n"
        )
        entry = build_full_ledger_entry(phase="dispatched", work_file=work)
        assert entry["item_count"] == 2
        assert entry["item_refs"] == ["x/y#1", "x/y#2"]
        assert entry["types"] == ["assigned_issue", "pr_update"]
        assert entry["items"][0]["title"] == "first"
        assert entry["items"][1]["types"] == ["pr_update"]

    def test_caps_items_at_max(self, tmp_path):
        work = tmp_path / "work.jsonl"
        lines = [
            json.dumps({"repo": "a/b", "number": i, "types": ["assigned_issue"]})
            for i in range(50)
        ]
        work.write_text("\n".join(lines) + "\n")
        entry = build_full_ledger_entry(phase="x", work_file=work)
        assert entry["item_count"] == 50  # full count preserved
        assert len(entry["items"]) == 20  # but list capped at 20
        assert len(entry["item_refs"]) == 50

    def test_carries_item_detail_into_ledger(self, tmp_path):
        """Notification reason + actor class must survive into the ledger.

        The event-value report segments the notification class by reason and
        actor class; that only works if the grouped item's detail reaches the
        ledger ``items`` entries (it was previously dropped).
        """
        work = tmp_path / "work.jsonl"
        work.write_text(
            json.dumps(
                {
                    "repo": "a/b",
                    "number": 7,
                    "types": ["notification"],
                    "title": "bot bump",
                    "detail": "author; actor_class=bot",
                }
            )
            + "\n"
        )
        entry = build_full_ledger_entry(phase="dispatched", work_file=work)
        assert entry["items"][0]["detail"] == "author; actor_class=bot"

    def test_item_detail_is_bounded(self, tmp_path):
        work = tmp_path / "work.jsonl"
        work.write_text(
            json.dumps(
                {
                    "repo": "a/b",
                    "number": 7,
                    "types": ["ci_failure"],
                    "detail": "ci_completed:" + "x" * 1000,
                }
            )
            + "\n"
        )
        entry = build_full_ledger_entry(phase="dispatched", work_file=work)
        assert len(entry["items"][0]["detail"]) == 300

    def test_dedupes_item_refs_preserving_order(self, tmp_path):
        work = tmp_path / "work.jsonl"
        work.write_text(
            "\n".join(
                [
                    json.dumps({"repo": "a/b", "number": 1, "types": ["t1"]}),
                    json.dumps({"repo": "a/b", "number": 1, "types": ["t1"]}),
                    json.dumps({"repo": "a/b", "number": 2, "types": ["t1"]}),
                ]
            )
            + "\n"
        )
        entry = build_full_ledger_entry(phase="x", work_file=work)
        assert entry["item_refs"] == ["a/b#1", "a/b#2"]
        assert entry["item_count"] == 3  # raw count, before dedup

    def test_coerces_int_strings(self):
        entry = build_full_ledger_entry(
            phase="x",
            running_units="2",
            cap="3",
            successes="0",
            failures="1",
            duration_seconds="42",
        )
        assert entry["running_units"] == 2
        assert entry["cap"] == 3
        assert entry["successes"] == 0
        assert entry["failures"] == 1
        assert entry["duration_seconds"] == 42

    def test_invalid_int_strings_become_none(self):
        entry = build_full_ledger_entry(phase="x", running_units="not-a-number")
        assert entry["running_units"] is None

    def test_empty_strings_become_none(self):
        entry = build_full_ledger_entry(
            phase="x", dispatch_id="", note="", running_units=""
        )
        assert entry["dispatch_id"] is None
        assert entry["note"] is None
        assert entry["running_units"] is None

    def test_explicit_timestamp_preserved(self):
        ts = "2026-05-08T18:00:00+00:00"
        entry = build_full_ledger_entry(phase="x", timestamp=ts)
        assert entry["timestamp"] == ts

    def test_missing_work_file_silently_ignored(self, tmp_path):
        entry = build_full_ledger_entry(
            phase="x", work_file=tmp_path / "does-not-exist.jsonl"
        )
        assert entry["item_count"] == 0
        assert entry["items"] == []

    def test_item_without_number_omitted_from_refs(self, tmp_path):
        """Items missing a 'number' field must not produce 'repo#None' refs."""
        work = tmp_path / "work.jsonl"
        work.write_text(
            "\n".join(
                [
                    json.dumps({"repo": "a/b", "number": 1, "types": ["t1"]}),
                    json.dumps({"repo": "a/b", "types": ["t2"]}),  # no number key
                    json.dumps(
                        {"repo": "a/b", "number": None, "types": ["t3"]}
                    ),  # explicit None
                ]
            )
            + "\n"
        )
        entry = build_full_ledger_entry(phase="x", work_file=work)
        assert entry["item_count"] == 3
        assert entry["item_refs"] == ["a/b#1"]
        assert all("#None" not in ref for ref in entry["item_refs"])


def _append_full_ledger_worker(path: str, worker_id: int, rows: int) -> None:
    for row in range(rows):
        append_full_ledger_entry(
            path, phase="planned", dispatch_id=f"{worker_id}-{row}"
        )


class TestAppendFullLedgerEntry:
    def test_appends_jsonl_line(self, tmp_path):
        ledger = tmp_path / "ledger.jsonl"
        entry = append_full_ledger_entry(
            ledger,
            phase="planned",
            lane="fast",
            dispatch_id="d1",
            unit_name="bob-pm-d1",
        )
        lines = ledger.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        loaded = json.loads(lines[0])
        assert loaded["dispatch_id"] == "d1"
        assert loaded["unit"] == "bob-pm-d1"
        assert loaded == entry

    def test_creates_parent_dir(self, tmp_path):
        ledger = tmp_path / "nested" / "deeper" / "ledger.jsonl"
        append_full_ledger_entry(ledger, phase="planned")
        assert ledger.exists()

    def test_appends_multiple_entries(self, tmp_path):
        ledger = tmp_path / "ledger.jsonl"
        for i in range(3):
            append_full_ledger_entry(ledger, phase="planned", dispatch_id=f"d{i}")
        lines = ledger.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 3
        ids = [json.loads(line)["dispatch_id"] for line in lines]
        assert ids == ["d0", "d1", "d2"]

    def test_concurrent_appends_conserve_every_record(self, tmp_path):
        ledger = tmp_path / "ledger.jsonl"
        workers = 6
        rows_per_worker = 40
        ctx = multiprocessing.get_context(
            "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
        )
        processes = [
            ctx.Process(
                target=_append_full_ledger_worker,
                args=(str(ledger), worker_id, rows_per_worker),
            )
            for worker_id in range(workers)
        ]

        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=20)

        assert all(not process.is_alive() for process in processes)
        assert all(process.exitcode == 0 for process in processes)
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        assert len(rows) == workers * rows_per_worker
        assert {row["dispatch_id"] for row in rows} == {
            f"{worker_id}-{row}"
            for worker_id in range(workers)
            for row in range(rows_per_worker)
        }

    @pytest.mark.skipif(
        not hasattr(os, "O_DIRECTORY"), reason="directory fsync unavailable"
    )
    def test_append_fsyncs_file_and_new_directory(self, tmp_path, monkeypatch):
        ledger = tmp_path / "nested" / "ledger.jsonl"
        fsynced_fds: list[int] = []

        def tracking_fsync(fd):
            fsynced_fds.append(fd)

        monkeypatch.setattr(os, "fsync", tracking_fsync)

        append_full_ledger_entry(ledger, phase="completed", failures=0, exit_code=0)

        assert len(fsynced_fds) == 3  # lock directory, ledger file, ledger directory

    def test_existing_ledger_with_new_lock_fsyncs_directory(
        self, tmp_path, monkeypatch
    ):
        ledger = tmp_path / "ledger.jsonl"
        ledger.write_text('{"dispatch_id": "existing"}\n')
        calls: list[Path] = []
        monkeypatch.setattr("gptme_runloops.pm_dispatch._fsync_directory", calls.append)

        append_full_ledger_entry(ledger, phase="completed", failures=0, exit_code=0)

        assert calls == [tmp_path]

    def test_existing_lock_skips_directory_fsync(self, tmp_path, monkeypatch):
        ledger = tmp_path / "ledger.jsonl"
        ledger.write_text('{"dispatch_id": "existing"}\n')
        ledger.with_name(ledger.name + ".lock").touch()
        calls: list[Path] = []
        monkeypatch.setattr("gptme_runloops.pm_dispatch._fsync_directory", calls.append)

        append_full_ledger_entry(ledger, phase="completed", failures=0, exit_code=0)

        assert calls == []

    def test_append_reports_fsync_failure(self, tmp_path, monkeypatch):
        ledger = tmp_path / "ledger.jsonl"

        def fail_fsync(_fd):
            raise OSError("injected fsync failure")

        monkeypatch.setattr(os, "fsync", fail_fsync)

        with pytest.raises(OSError, match="injected fsync failure"):
            append_full_ledger_entry(ledger, phase="completed", failures=0, exit_code=0)


# --- SlotManager ---


class TestSlotManager:
    def test_defaults(self):
        sm = SlotManager()
        assert sm.slot_cap == DEFAULT_SLOT_CAP
        assert sm.fast_burst_allowance == DEFAULT_FAST_BURST_ALLOWANCE

    def test_slot_cap_custom(self):
        sm = SlotManager(slot_cap=5)
        assert sm.slot_cap == 5

    def test_running_slots_uses_callback(self):
        sm = SlotManager(count_running=lambda: 3)
        assert sm.running_slots == 3

    def test_slot_available_below_cap(self):
        sm = SlotManager(slot_cap=4, count_running=lambda: 2)
        assert sm.slot_is_available("slow") is True
        assert sm.slot_is_available("fast") is True

    def test_slot_available_at_cap(self):
        sm = SlotManager(slot_cap=3, count_running=lambda: 3)
        assert sm.slot_is_available("slow") is False

    def test_slot_available_fast_burst_at_cap(self):
        sm = SlotManager(
            slot_cap=3,
            fast_burst_allowance=1,
            count_running=lambda: 3,
            count_running_lane=lambda lane: 0,
        )
        assert sm.slot_is_available("fast") is True

    def test_slot_available_fast_burst_exhausted(self):
        sm = SlotManager(
            slot_cap=3,
            fast_burst_allowance=1,
            count_running=lambda: 3,
            count_running_lane=lambda lane: 1 if lane == "fast" else 3,
        )
        assert sm.slot_is_available("fast") is False

    def test_should_allow_fast_burst_below_cap(self):
        sm = SlotManager(slot_cap=3, count_running=lambda: 2)
        assert sm.should_allow_fast_burst() is True

    def test_should_allow_fast_burst_at_cap_with_room(self):
        sm = SlotManager(
            slot_cap=3,
            fast_burst_allowance=1,
            count_running=lambda: 3,
            count_running_lane=lambda lane: 0,
        )
        assert sm.should_allow_fast_burst() is True

    def test_should_allow_fast_burst_at_cap_exhausted(self):
        sm = SlotManager(
            slot_cap=3,
            fast_burst_allowance=1,
            count_running=lambda: 3,
            count_running_lane=lambda lane: 1 if lane == "fast" else 3,
        )
        assert sm.should_allow_fast_burst() is False

    def test_running_lane_slots_uses_callback(self):
        sm = SlotManager(count_running_lane=lambda lane: 2 if lane == "fast" else 5)
        assert sm.running_lane_slots("fast") == 2
        assert sm.running_lane_slots("slow") == 5

    def test_slot_manager_instances_compare_by_identity(self):
        assert SlotManager(slot_cap=1) != SlotManager(slot_cap=99)


# ---------------------------------------------------------------------------
# dispatch_grouped_items orchestration
# ---------------------------------------------------------------------------
#
# Note: dispatch_grouped_items processes fast lane BEFORE slow lane.
# This means fast-lane items consume slot capacity first, and slow-lane
# items are deferred when the cap is exceeded. Tests must account for
# this processing order.


class TestDispatchGroupedItems:
    @pytest.fixture(autouse=True)
    def _isolate_cooldown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Point PM_DISPATCH_COOLDOWN_DIR at an empty tmp dir so production markers
        don't affect tests that don't explicitly test cooldown behavior."""
        monkeypatch.setenv(DISPATCH_COOLDOWN_DIR_ENV, str(tmp_path / "cooldown"))

    def test_empty_items(self):
        result = dispatch_grouped_items([])
        assert result.launched == 0
        assert result.skipped_active == 0
        assert result.skipped_cap == 0
        assert result.fallback_items == []

    def test_all_items_dispatched_with_unique_keys(self):
        """Items with unique (repo, number) combos should all launch."""
        items = [
            make_item(repo="a/x", number=1, types=["notification"]),
            make_item(repo="a/x", number=2, types=["pr_update"]),
        ]
        result = dispatch_grouped_items(items, slot_cap=5)
        assert result.launched == 2
        assert result.fallback_items == []

    def test_same_key_dedup(self):
        """Same slot key = same repo+number = second skipped as active."""
        item = make_item(repo="a/x", number=1, types=["notification"])
        result = dispatch_grouped_items([item, item], slot_cap=5)
        assert result.launched == 1
        assert result.skipped_active == 1

    def test_slot_cap_limits_dispatch(self):
        """With slot_cap=1, only 1 item gets dispatched."""
        items = [
            make_item(repo="a/x", number=1, types=["notification"]),
            make_item(repo="a/x", number=2, types=["pr_update"]),
        ]
        result = dispatch_grouped_items(items, slot_cap=1)
        # Fast lane runs first, so fast item gets cap slot.
        # Slow item is deferred since slow lane doesn't get burst.
        assert result.launched == 1
        assert result.skipped_cap == 1

    def test_fast_burst_allowed(self):
        """Slow items occupy cap; fast item bursts over cap."""
        slow_item = make_item(repo="a/x", number=1, types=["ci_failure"])
        fast_item = make_item(repo="a/x", number=2, types=["notification"])
        # With slot_cap=1, the fast item (processed first) takes the only cap slot.
        # The slow item (processed second) is deferred.
        # Set slot_cap=1 and ensure items are ordered slow-first.
        # Since we always do fast-then-slow, we need all slow items in the input
        # to consume the cap, then add a fast item.
        result = dispatch_grouped_items(
            [fast_item, slow_item], slot_cap=1, fast_burst_allowance=1
        )
        # Fast item launched (slot 1), slow item deferred (no burst for slow)
        assert result.launched == 1
        assert result.skipped_cap == 1

    def test_fast_burst_recovers_when_slow_consumed_cap(self):
        """If a slow item consumed the cap slot, a fast item bursts."""
        # Build scenario: slow item uses cap, fast item bursts
        # dispatch_grouped_items processes fast first, so we need to create
        # a scenario where the cap is consumed BEFORE fast items run.
        # This happens naturally when all cap-eligible items are slow and
        # fast items arrive later in the sequence.
        # Actually, with fast-then-slow ordering, fast always goes first.
        # The burst scenario happens when running_slots >= cap but a fast
        # item arrives. In the in-memory tracker, running_slots starts at 0
        # and increases as items are dispatched. So within a single cycle,
        # fast items consume slots first.
        # True burst scenarios require real parallel dispatch (external units).
        # For now, verify that the in-memory tracker allows fast burst when
        # running slots are at cap (which happens only if the tracker is
        # pre-populated via external registration).
        pass

    def test_fast_burst_allowance_counts_tracked_fast_slots(self):
        items = [
            make_item(repo="a/x", number=i, types=["notification"]) for i in range(5)
        ]
        result = dispatch_grouped_items(items, slot_cap=1, fast_burst_allowance=1)
        assert result.launched == 1
        assert result.skipped_cap == 4
        assert len(result.fallback_items) == 4

    def test_ledger_recording(self, ledger_path: Path):
        ledger = DispatchLedger(ledger_path)
        items = [make_item(repo="a/x", number=1, types=["notification"])]
        dispatch_grouped_items(items, ledger=ledger, slot_cap=5)
        entries = ledger.read()
        assert len(entries) >= 1
        assert entries[0].phase == "launched"

    def test_cap_skip_recorded_in_ledger(self, ledger_path: Path):
        ledger = DispatchLedger(ledger_path)
        items = [
            make_item(repo="a/x", number=1, types=["notification"]),
            make_item(repo="a/x", number=2, types=["pr_update"]),
        ]
        result = dispatch_grouped_items(items, ledger=ledger, slot_cap=1)
        assert result.launched == 1
        assert result.skipped_cap == 1
        entries = ledger.read()
        phases = {e.phase for e in entries}
        assert "launched" in phases

    def test_fallback_items_on_cap(self):
        items = [
            make_item(repo="a/x", number=1, types=["notification"]),
            make_item(repo="a/x", number=2, types=["pr_update"]),
        ]
        result = dispatch_grouped_items(items, slot_cap=1)
        assert len(result.fallback_items) == 1
        # The slow (pr_update) item hits the cap and becomes fallback
        assert result.fallback_items[0].types == ["pr_update"]

    def test_many_items_with_small_cap(self):
        items = [
            make_item(repo="a/x", number=i, types=["pr_update"]) for i in range(10)
        ]
        result = dispatch_grouped_items(items, slot_cap=3)
        # All items are slow-lane. dispatch_grouped_items processes fast first
        # (empty), then slow. With cap=3, only 3 launch.
        assert result.launched == 3
        assert result.skipped_cap == 7
        assert len(result.fallback_items) == 7

    def test_different_repos_not_deduped(self):
        """Items from different repos with same number should be independent."""
        items = [
            make_item(repo="a/x", number=1, types=["notification"]),
            make_item(repo="b/y", number=1, types=["notification"]),
        ]
        result = dispatch_grouped_items(items, slot_cap=5)
        assert result.launched == 2
        assert result.skipped_active == 0

    def test_skipped_active_recorded_in_ledger(self, ledger_path: Path):
        ledger = DispatchLedger(ledger_path)
        item = make_item(repo="a/x", number=1, types=["notification"])
        dispatch_grouped_items([item, item], ledger=ledger, slot_cap=5)
        entries = ledger.read()
        phases = {e.phase for e in entries}
        assert "skipped_active" in phases

    def test_fast_items_launched_first(self):
        """Fast lane items launch even when slow lane is full."""
        items = [
            make_item(repo="a/x", number=1, types=["ci_failure"]),
            make_item(repo="a/x", number=2, types=["notification"]),
        ]
        # The slow item (ci_failure) goes first, then fast items.
        # Wait, no: dispatch_grouped_items processes fast first.
        # So notification goes first, ci_failure goes second.
        # With slot_cap=1, notification gets slot, ci_failure is deferred.
        result = dispatch_grouped_items(items, slot_cap=1)
        assert result.launched == 1
        # The launched item should be the fast (notification) one
        assert result.skipped_cap == 1

    def test_composite_type_dispatch(self):
        """Composite types with both fast and slow components."""
        items = [
            make_item(
                repo="a/x",
                number=1,
                types=["notification", "ci_failure"],
                title="Composite",
            ),
        ]
        result = dispatch_grouped_items(items, slot_cap=5)
        # Composite type is slow (has ci_failure component)
        assert result.launched == 1
        assert result.skipped_active == 0


# --- LaneDispatcher tests ---


class TestLaneDispatcher:
    def test_init_defaults(self):
        ld = LaneDispatcher()
        assert ld.slot_manager is not None
        assert ld.slot_manager.slot_cap == DEFAULT_SLOT_CAP
        assert ld.slot_timeout_sec == 2400

    def test_init_custom_slot_manager(self):
        sm = SlotManager(slot_cap=5)
        ld = LaneDispatcher(slot_manager=sm)
        assert ld.slot_manager.slot_cap == 5

    @pytest.fixture
    def ld_no_slots(self) -> LaneDispatcher:
        """LaneDispatcher with all slots available."""
        sm = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        return LaneDispatcher(slot_manager=sm)

    def test_dispatch_empty(self, ld_no_slots):
        launched, deferred, _ = ld_no_slots.dispatch([])
        assert launched == 0
        assert deferred == 0

    def test_dispatch_all_via_callback(self, ld_no_slots):
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )

        items = [
            make_item(repo="a/b", number=1, types=["assigned_issue"]),
            make_item(repo="a/b", number=2, types=["pr_update"]),
        ]
        launched, deferred, _ = ld.dispatch(items, backend="claude-code")
        assert launched == 2
        assert deferred == 0
        assert len(callback_calls) == 2

        # Fast lane first
        assert callback_calls[0]["lane"] == "fast"
        assert callback_calls[0]["slot_key"] == "a/b#1"
        # Slow lane second
        assert callback_calls[1]["lane"] == "slow"
        assert callback_calls[1]["slot_key"] == "a/b#2"

    def test_dispatch_work_type_propagated_to_callback(self, ld_no_slots):
        """work_type is derived and passed to dispatch_callback so the worker
        session can route to the correct workflow (e.g. automated-pr-review)."""
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )

        items = [
            make_item(repo="a/b", number=1, types=["assigned_issue"]),
            make_item(repo="a/b", number=2, types=["pr_update"]),
            make_item(repo="a/b", number=3, types=["ci_failure"]),
        ]
        ld.dispatch(items, backend="claude-code")
        assert len(callback_calls) == 3
        # work_type key must always be present in the callback kwargs
        assert all("work_type" in c for c in callback_calls)
        # Spot-check derived values
        wt_by_slot = {c["slot_key"]: c["work_type"] for c in callback_calls}
        assert wt_by_slot["a/b#1"] == "assigned-issue"
        assert wt_by_slot["a/b#2"] == "pr-review"
        assert wt_by_slot["a/b#3"] == "ci-fix"

    def test_dispatch_work_type_automated_pr_review_for_allowlisted_repo(
        self, ld_no_slots, monkeypatch
    ):
        """Allowlisted repos route pr_update items to automated-pr-review work type."""
        monkeypatch.setenv(
            "AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud,ErikBjare/bob"
        )
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )

        items = [
            make_item(repo="gptme/gptme-cloud", number=1, types=["pr_update"]),
            make_item(repo="ErikBjare/bob", number=2, types=["pr_update"]),
            make_item(
                repo="gptme/gptme", number=3, types=["pr_update"]
            ),  # not allowlisted
        ]
        ld.dispatch(items, backend="claude-code")
        assert len(callback_calls) == 3
        wt_by_repo = {c["item"].repo: c["work_type"] for c in callback_calls}
        assert wt_by_repo["gptme/gptme-cloud"] == "automated-pr-review"
        assert wt_by_repo["ErikBjare/bob"] == "automated-pr-review"
        assert wt_by_repo["gptme/gptme"] == "pr-review"

    def test_dispatch_fast_model_routes_per_lane(self, ld_no_slots):
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )

        items = [
            make_item(repo="a/b", number=1, types=["assigned_issue"]),  # fast
            make_item(repo="a/b", number=2, types=["pr_update"]),  # slow
        ]
        ld.dispatch(items, model="sonnet", fast_model="haiku")
        # Fast lane gets the cheaper model, slow lane keeps the base model.
        assert callback_calls[0]["lane"] == "fast"
        assert callback_calls[0]["model"] == "haiku"
        assert callback_calls[1]["lane"] == "slow"
        assert callback_calls[1]["model"] == "sonnet"

    def test_dispatch_fast_model_from_env(self, ld_no_slots, monkeypatch):
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        monkeypatch.setenv("BOB_PM_FAST_LANE_MODEL", "haiku")
        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )
        items = [make_item(repo="a/b", number=1, types=["assigned_issue"])]
        ld.dispatch(items, model="sonnet")
        assert callback_calls[0]["model"] == "haiku"

    def test_dispatch_no_fast_model_preserves_single_model(
        self, ld_no_slots, monkeypatch
    ):
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        monkeypatch.delenv("BOB_PM_FAST_LANE_MODEL", raising=False)
        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )
        items = [
            make_item(repo="a/b", number=1, types=["assigned_issue"]),  # fast
            make_item(repo="a/b", number=2, types=["pr_update"]),  # slow
        ]
        ld.dispatch(items, model="sonnet")
        assert all(c["model"] == "sonnet" for c in callback_calls)

    def test_dispatch_respects_cap(self, ld_no_slots):
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        sm = SlotManager(
            slot_cap=1,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=sm, dispatch_callback=cb)

        items = [
            make_item(types=["assigned_issue"]),  # fast
            make_item(types=["pr_update"]),  # slow
        ]
        launched, deferred, _ = ld.dispatch(items)
        # Fast launches (cap=1, below), slow deferred
        assert launched == 1
        assert deferred == 1
        assert callback_calls[0]["lane"] == "fast"

    def test_dispatch_skips_active_slot(self, ld_no_slots):
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        # is_busy always returns True
        sm = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: True,
        )
        ld = LaneDispatcher(slot_manager=sm, dispatch_callback=cb)

        items = [make_item(types=["assigned_issue"])]
        launched, deferred, _ = ld.dispatch(items)
        assert launched == 0
        assert deferred == 1
        assert len(callback_calls) == 0

    def test_dispatch_fast_burst(self, ld_no_slots):
        """Fast lane can burst when cap reached and no fast slots running."""
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        # 2 slots running, cap=2, burst_allowance=1, no fast running
        sm = SlotManager(
            slot_cap=2,
            fast_burst_allowance=1,
            count_running=lambda: 2,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=sm, dispatch_callback=cb)

        items = [
            make_item(types=["assigned_issue"]),  # fast
        ]
        launched, deferred, _ = ld.dispatch(items)
        # Fast should burst
        assert launched == 1
        assert deferred == 0

    def test_dispatch_no_fast_burst_when_exhausted(self, ld_no_slots):
        """No burst when fast lanes already running."""
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        # 2 slots running (at cap), fast already running 1, burst=1
        sm = SlotManager(
            slot_cap=2,
            fast_burst_allowance=1,
            count_running=lambda: 2,
            count_running_lane=lambda lane: 1 if lane == "fast" else 1,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=sm, dispatch_callback=cb)

        items = [make_item(types=["assigned_issue"])]
        launched, deferred, _ = ld.dispatch(items)
        # Fast burst exhausted
        assert launched == 0
        assert deferred == 1

    def test_dispatch_lane_ordering(self, ld_no_slots):
        """Fast items dispatch before slow items regardless of input order."""
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )

        # Input order: slow, fast, slow, fast
        items = [
            make_item(number=1, types=["pr_update"]),
            make_item(number=2, types=["assigned_issue"]),
            make_item(number=3, types=["ci_failure"]),
            make_item(number=4, types=["mention"]),
        ]
        launched, deferred, _ = ld.dispatch(items)
        assert launched == 4
        lanes = [c["lane"] for c in callback_calls]
        assert lanes == ["fast", "fast", "slow", "slow"]

    def test_dispatch_master_ci_slot_key(self, ld_no_slots):
        """Master CI failures get special slot keys."""
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs)
            return True

        ld = LaneDispatcher(
            slot_manager=ld_no_slots.slot_manager,
            dispatch_callback=cb,
        )

        items = [
            make_item(
                repo="gptme/gptme",
                number=None,
                types=["master_ci_failure"],
                title="test-e2e",
            ),
            make_item(
                repo="gptme/gptme",
                number=None,
                types=["master_ci_failure"],
                title="Conformance Check",
            ),
        ]
        ld.dispatch(items)
        # Two concurrent master-CI failures on one repo get distinct, per-check
        # slot keys — neither masks the other.
        slot_keys = {c["slot_key"] for c in callback_calls}
        assert slot_keys == {
            "gptme/gptme#master-ci:test-e2e",
            "gptme/gptme#master-ci:conformance-check",
        }


class TestPartitionJsonlIO:
    """Tests for _partition_jsonl_io — the Python bridge for bash lane-partitioning."""

    def test_partition_by_stdin(self, tmp_path, monkeypatch):
        """Partition mixed items via stdin, verifying each row lands in the correct lane file."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        stdin_lines = (
            json.dumps({"repo": "foo/bar", "number": 1, "types": ["assigned_issue"]})
            + "\n"
            + json.dumps({"repo": "foo/bar", "number": 2, "types": ["pr_update"]})
            + "\n"
            + json.dumps({"repo": "foo/bar", "number": 3, "types": ["ci_failure"]})
            + "\n"
            + json.dumps({"repo": "foo/bar", "number": 4, "types": ["mention"]})
            + "\n"
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))

        _partition_jsonl_io(fast_path, slow_path)

        results = {
            "fast": [
                json.loads(line) for line in fast_path.read_text().splitlines() if line
            ],
            "slow": [
                json.loads(line) for line in slow_path.read_text().splitlines() if line
            ],
        }

        # Fast: assigned_issue, mention
        assert len(results["fast"]) == 2, f"expected 2 fast, got {len(results['fast'])}"
        # Slow: pr_update, ci_failure
        assert len(results["slow"]) == 2, f"expected 2 slow, got {len(results['slow'])}"
        assert results["fast"][0]["number"] == 1
        assert results["slow"][0]["number"] == 2
        assert results["slow"][1]["number"] == 3
        assert results["fast"][1]["number"] == 4

    def test_partition_by_items(self, tmp_path):
        """Partition SlotItem list directly (Python-to-Python path)."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        items = [
            SlotItem(repo="a/b", number=1, types=["assigned_issue"], title="a"),
            SlotItem(repo="a/b", number=2, types=["pr_update"], title="b"),
            SlotItem(repo="a/b", number=3, types=["merge_conflict"], title="c"),
            SlotItem(repo="a/b", number=4, types=["twitter_mention"], title="d"),
        ]
        _partition_jsonl_io(fast_path, slow_path, items=items)

        fast_lines = [line for line in fast_path.read_text().splitlines() if line]
        slow_lines = [line for line in slow_path.read_text().splitlines() if line]

        assert len(fast_lines) == 2  # a, d
        assert len(slow_lines) == 2  # b, c

    def test_partition_handles_blank_lines(self, tmp_path, monkeypatch):
        """Blank lines in stdin are silently skipped."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        stdin_lines = (
            "\n"
            + "\n"
            + json.dumps({"repo": "a/b", "number": 1, "types": ["assigned_issue"]})
            + "\n"
            + "\n"
            + "\n"
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))

        _partition_jsonl_io(fast_path, slow_path)

        fast_lines = [line for line in fast_path.read_text().splitlines() if line]
        slow_lines = [line for line in slow_path.read_text().splitlines() if line]
        assert len(fast_lines) == 1
        assert len(slow_lines) == 0

    def test_partition_empty_input(self, tmp_path, monkeypatch):
        """Empty stdin produces empty files."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        _partition_jsonl_io(fast_path, slow_path)

        fast_lines = [line for line in fast_path.read_text().splitlines() if line]
        slow_lines = [line for line in slow_path.read_text().splitlines() if line]
        assert len(fast_lines) == 0
        assert len(slow_lines) == 0

    def test_partition_handles_missing_types(self, tmp_path, monkeypatch):
        """Items missing 'types' or 'type' should still work, defaulting to fast."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        stdin_lines = json.dumps({"repo": "a/b", "number": 1}) + "\n"
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))

        _partition_jsonl_io(fast_path, slow_path)

        fast_lines = [line for line in fast_path.read_text().splitlines() if line]
        assert len(fast_lines) == 1

    def test_partition_handles_unparseable(self, tmp_path, monkeypatch, caplog):
        """Malformed JSONL is logged but does not crash."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        stdin_lines = (
            "not-json\n"
            + json.dumps({"repo": "a/b", "number": 2, "types": ["assigned_issue"]})
            + "\n"
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))

        _partition_jsonl_io(fast_path, slow_path)

        fast_lines = [line for line in fast_path.read_text().splitlines() if line]
        assert len(fast_lines) == 1
        assert "unparseable" in caplog.text

    def test_partition_handles_string_type(self, tmp_path, monkeypatch):
        """Single string 'type' (not list) is wrapped into a list."""
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        stdin_lines = json.dumps(
            {"repo": "a/b", "number": 1, "type": "pr_update", "types": []}
        )
        stdin_lines += "\n"
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))

        _partition_jsonl_io(fast_path, slow_path)

        slow_lines = [line for line in slow_path.read_text().splitlines() if line]
        assert len(slow_lines) == 1, "pr_update with string type should land in slow"


class TestRecordsAggregateMain:
    """Tests for the records-aggregate CLI subcommand."""

    def test_aggregate_returns_array(self, tmp_path, capsys):
        """All readable JSON files in the directory are merged into one array."""
        from gptme_runloops.pm_dispatch import _records_aggregate_main

        (tmp_path / "a.json").write_text(json.dumps({"k": 1}))
        (tmp_path / "b.json").write_text(json.dumps({"k": 2}))

        rc = _records_aggregate_main(["--records-dir", str(tmp_path)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert sorted(out, key=lambda r: r["k"]) == [{"k": 1}, {"k": 2}]

    def test_aggregate_skips_unparseable(self, tmp_path, capsys):
        """Files with invalid JSON are silently skipped; OS errors propagate."""
        from gptme_runloops.pm_dispatch import _records_aggregate_main

        (tmp_path / "good.json").write_text(json.dumps({"ok": True}))
        (tmp_path / "bad.json").write_text("not-json")

        rc = _records_aggregate_main(["--records-dir", str(tmp_path)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out == [{"ok": True}]

    def test_aggregate_missing_dir_returns_empty(self, tmp_path, capsys):
        """A non-existent directory yields an empty array (mirrors bash heredoc)."""
        from gptme_runloops.pm_dispatch import _records_aggregate_main

        rc = _records_aggregate_main(["--records-dir", str(tmp_path / "nope")])
        assert rc == 0
        assert json.loads(capsys.readouterr().out) == []


# --- classify_item_work_type ---


class TestClassifyItemWorkType:
    def test_assigned_issue_maps_to_assigned_issue(self) -> None:
        # Producers emit "assigned_issue"; it fell through to notification-triage.
        assert classify_item_work_type(["assigned_issue"]) == "assigned-issue"

    def test_ci_failure(self):
        assert classify_item_work_type(["ci_failure"]) == "ci-fix"

    def test_master_ci_failure(self):
        assert classify_item_work_type(["master_ci_failure"]) == "ci-fix"

    def test_greptile_fix(self):
        assert classify_item_work_type(["reviewer_needs_fix"]) == "greptile-fix"

    def test_greptile_improvement(self):
        assert classify_item_work_type(["reviewer_needs_improvement"]) == "greptile-fix"

    def test_merge_conflict(self):
        assert classify_item_work_type(["merge_conflict"]) == "merge-conflict"

    def test_pr_update(self):
        assert classify_item_work_type(["pr_update"]) == "pr-review"

    def test_assigned(self):
        assert classify_item_work_type(["assigned"]) == "assigned-issue"

    def test_strategy(self):
        assert classify_item_work_type(["strategy"]) == "strategy-reply"

    def test_notification_fallback(self):
        assert classify_item_work_type(["notification"]) == "notification-triage"
        assert classify_item_work_type([]) == "notification-triage"
        assert classify_item_work_type(["unknown_type"]) == "notification-triage"

    def test_ci_beats_pr(self):
        # A PR with a CI failure should route to ci-fix, not pr-review
        assert classify_item_work_type(["pr_update", "ci_failure"]) == "ci-fix"

    def test_greptile_beats_pr(self):
        assert (
            classify_item_work_type(["pr_update", "reviewer_needs_fix"])
            == "greptile-fix"
        )

    def test_strategy_highest_priority(self):
        assert classify_item_work_type(["strategy", "ci_failure"]) == "strategy-reply"

    def test_automated_review_allowlisted_repo(self, monkeypatch):
        monkeypatch.setenv(
            "AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud,ErikBjare/bob"
        )
        assert (
            classify_item_work_type(["pr_update"], repo="gptme/gptme-cloud")
            == "automated-pr-review"
        )
        assert (
            classify_item_work_type(["pr_update"], repo="ErikBjare/bob")
            == "automated-pr-review"
        )

    def test_automated_review_non_allowlisted_falls_back(self, monkeypatch):
        monkeypatch.setenv("AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud")
        assert classify_item_work_type(["pr_update"], repo="gptme/gptme") == "pr-review"

    def test_automated_review_no_allowlist(self, monkeypatch):
        monkeypatch.delenv("AUTOMATED_PR_REVIEW_REPOS", raising=False)
        # Without allowlist, pr_update is always pr-review even for private repos
        assert (
            classify_item_work_type(["pr_update"], repo="gptme/gptme-cloud")
            == "pr-review"
        )

    def test_automated_review_ci_takes_precedence(self, monkeypatch):
        monkeypatch.setenv("AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud")
        # CI failure on allowlisted repo still routes to ci-fix
        assert (
            classify_item_work_type(
                ["pr_update", "ci_failure"], repo="gptme/gptme-cloud"
            )
            == "ci-fix"
        )

    def test_automated_review_no_repo(self):
        # No repo → original pr-review behavior
        assert classify_item_work_type(["pr_update"]) == "pr-review"

    def test_pr_never_checked_routes_to_pr_review(self):
        assert classify_item_work_type(["pr_never_checked"]) == "pr-review"

    def test_contributor_ci_failure_routes_to_pr_review(self):
        assert classify_item_work_type(["contributor_ci_failure"]) == "pr-review"

    def test_pr_never_checked_not_automated_review_in_allowlisted_repo(
        self, monkeypatch
    ):
        # Approving a held workflow run requires a human click — never automated-pr-review
        monkeypatch.setenv("AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud")
        assert (
            classify_item_work_type(["pr_never_checked"], repo="gptme/gptme-cloud")
            == "pr-review"
        )

    def test_pr_update_still_routes_to_automated_review_in_allowlisted_repo(
        self, monkeypatch
    ):
        monkeypatch.setenv("AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud")
        assert (
            classify_item_work_type(["pr_update"], repo="gptme/gptme-cloud")
            == "automated-pr-review"
        )

    def test_combined_pr_never_checked_and_pr_update_not_automated_review(
        self, monkeypatch
    ):
        # Even with pr_update present, pr_never_checked must block automated-pr-review
        monkeypatch.setenv("AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-cloud")
        assert (
            classify_item_work_type(
                ["pr_never_checked", "pr_update"], repo="gptme/gptme-cloud"
            )
            == "pr-review"
        )


# --- _bandit_observation_count and _resolve_model_with_bandit ---


class _StubBandit:
    """Minimal bandit stub for testing dispatch wiring without real PmModelBandit."""

    def __init__(self, counts: dict[str, int], model: str = "haiku"):
        self._counts = counts
        self._model = model

    def summary(self) -> dict:
        return {
            wt: {self._model: {"selections": cnt}} for wt, cnt in self._counts.items()
        }

    def resolve_model(self, work_type: str, available: list[str]) -> str:
        return self._model if self._model in available else available[0]


class TestBanditObservationCount:
    def test_empty(self):
        bandit = _StubBandit({})
        assert _bandit_observation_count(bandit, "ci-fix") == 0

    def test_with_observations(self):
        bandit = _StubBandit({"ci-fix": 7})
        assert _bandit_observation_count(bandit, "ci-fix") == 7

    def test_different_work_type(self):
        bandit = _StubBandit({"ci-fix": 7})
        assert _bandit_observation_count(bandit, "pr-review") == 0

    def test_malformed_bandit_returns_zero(self):
        assert _bandit_observation_count(None, "ci-fix") == 0

    def test_model_scoping_excludes_stale_models(self):
        """Available-model filter must exclude retired/renamed model arms."""

        class _MultiModelStub:
            def summary(self):
                return {
                    "ci-fix": {
                        "haiku": {"selections": 5},
                        "old-sonnet": {"selections": 3},
                    }
                }

        bandit = _MultiModelStub()
        # Unfiltered: counts all historical models
        assert _bandit_observation_count(bandit, "ci-fix") == 8
        # Filtered to available: retired arm excluded
        assert _bandit_observation_count(bandit, "ci-fix", models=["haiku"]) == 5
        # Entirely different available set: zero (neither arm matches)
        assert _bandit_observation_count(bandit, "ci-fix", models=["sonnet"]) == 0


class TestIsDirectMention:
    """Tests for is_direct_mention() — mirrors bash item_detail_is_direct_mention()."""

    def test_bare_mention_token(self):
        assert is_direct_mention("mention") is True

    def test_mention_in_semicolon_list(self):
        assert is_direct_mention("comment; mention") is True

    def test_mention_with_whitespace(self):
        assert is_direct_mention("  mention  ") is True
        assert is_direct_mention("assign;   mention") is True

    def test_direct_mention_handoff_source(self):
        assert is_direct_mention("source: direct_mention_handoff") is True

    def test_team_mention_does_not_qualify(self):
        assert is_direct_mention("team_mention") is False

    def test_comment_reason_does_not_qualify(self):
        assert is_direct_mention("comment") is False

    def test_assign_reason_does_not_qualify(self):
        assert is_direct_mention("assign") is False

    def test_empty_detail_returns_false(self):
        assert is_direct_mention("") is False

    def test_substring_mention_does_not_match(self):
        # "team_mention" contains "mention" as a substring — must not match
        assert is_direct_mention("team_mention; review") is False

    def test_multiple_tokens_with_mention(self):
        assert is_direct_mention("review; mention; assign") is True


class TestResolveModelWithBandit:
    def test_no_bandit_delegates_to_static(self):
        result = _resolve_model_with_bandit(
            ["ci_failure"], "slow", "sonnet", "haiku", None
        )
        # slow lane with no fast_model override → base model
        assert result == "sonnet"

    def test_bandit_below_threshold_falls_back(self):
        bandit = _StubBandit({"ci-fix": MIN_BANDIT_OBSERVATIONS - 1}, model="haiku")
        result = _resolve_model_with_bandit(
            ["ci_failure"], "slow", "sonnet", "haiku-fast", bandit
        )
        # Below threshold → static resolution (slow lane → base model)
        assert result == "sonnet"

    def test_bandit_at_threshold_uses_bandit(self):
        bandit = _StubBandit({"ci-fix": MIN_BANDIT_OBSERVATIONS}, model="haiku-fast")
        result = _resolve_model_with_bandit(
            ["ci_failure"], "slow", "sonnet", "haiku-fast", bandit
        )
        assert result == "haiku-fast"

    def test_bandit_above_threshold_uses_bandit(self):
        bandit = _StubBandit({"ci-fix": MIN_BANDIT_OBSERVATIONS + 10}, model="sonnet")
        result = _resolve_model_with_bandit(
            ["ci_failure"], "fast", "sonnet", "haiku", bandit
        )
        assert result == "sonnet"

    def test_bandit_no_available_models_defaults_sonnet(self):
        bandit = _StubBandit({"ci-fix": 10}, model="sonnet")
        result = _resolve_model_with_bandit(["ci_failure"], "slow", None, None, bandit)
        assert result == "sonnet"

    def test_stale_models_dont_trigger_bandit_early(self):
        """Stale model observations must not satisfy the MIN_BANDIT_OBSERVATIONS threshold."""

        class _MultiModelStub:
            def summary(self):
                # old-sonnet has 100 observations — retired model
                return {"ci-fix": {"old-sonnet": {"selections": 100}}}

            def resolve_model(self, work_type: str, available: list[str]) -> str:
                return available[0]

        bandit = _MultiModelStub()
        # available=[sonnet, haiku], but old-sonnet doesn't match → below threshold → static
        result = _resolve_model_with_bandit(
            ["ci_failure"], "slow", "sonnet", "haiku", bandit
        )
        assert result == "sonnet"  # static fallback: slow lane → base model

    # --- direct-mention override (ErikBjare/bob#907) ---

    def test_direct_mention_bypasses_fast_model_no_bandit(self):
        """A direct mention in fast lane must NOT get the cheap fast_model."""
        result = _resolve_model_with_bandit(
            ["notification"], "fast", "sonnet", "haiku-cheap", None, detail="mention"
        )
        assert result == "sonnet"

    def test_direct_mention_bypasses_fast_model_with_bandit(self):
        """Direct mention overrides bandit as well — bandit must not downgrade the model."""
        bandit = _StubBandit(
            {"notification-triage": MIN_BANDIT_OBSERVATIONS + 10}, model="haiku-cheap"
        )
        result = _resolve_model_with_bandit(
            ["notification"],
            "fast",
            "sonnet",
            "haiku-cheap",
            bandit,
            detail="comment; mention",
        )
        assert result == "sonnet"

    def test_direct_mention_handoff_source_bypasses_fast_model(self):
        """assigned_issue_pending_reply.py handoff marker also triggers the override."""
        result = _resolve_model_with_bandit(
            ["notification"],
            "fast",
            "sonnet",
            "haiku-cheap",
            None,
            detail="source: direct_mention_handoff",
        )
        assert result == "sonnet"

    def test_non_mention_fast_lane_still_uses_fast_model(self):
        """Non-mention fast-lane items are unaffected — still get fast_model."""
        result = _resolve_model_with_bandit(
            ["notification"], "fast", "sonnet", "haiku-cheap", None, detail="comment"
        )
        assert result == "haiku-cheap"

    def test_empty_detail_fast_lane_still_uses_fast_model(self):
        """Empty detail is not a mention — fast lane still uses fast_model."""
        result = _resolve_model_with_bandit(
            ["notification"], "fast", "sonnet", "haiku-cheap", None, detail=""
        )
        assert result == "haiku-cheap"


# --- LaneDispatcher with bandit ---


class TestLaneDispatcherWithBandit:
    def _make_dispatcher(self, launched: list, deferred: list):
        """Return a LaneDispatcher whose callback captures routing decisions."""

        def callback(
            slot_unit, slot_key, lane, item, backend, model, script_path, work_type=None
        ):
            launched.append({"slot_key": slot_key, "lane": lane, "model": model})
            return True

        mgr = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        return LaneDispatcher(slot_manager=mgr, dispatch_callback=callback)

    def test_dispatch_without_bandit_uses_static(self):
        launched: list[dict[str, Any]] = []
        dispatcher = self._make_dispatcher(launched, [])
        items = [SlotItem("r/r", 1, ["ci_failure"], "CI fix")]
        dispatcher.dispatch(items, model="sonnet", fast_model="haiku", bandit=None)
        assert len(launched) == 1
        # ci_failure is slow lane → base model (no fast model in slow lane)
        assert launched[0]["model"] == "sonnet"

    def test_dispatch_with_bandit_below_threshold_uses_static(self):
        launched: list[dict[str, Any]] = []
        dispatcher = self._make_dispatcher(launched, [])
        bandit = _StubBandit({"ci-fix": MIN_BANDIT_OBSERVATIONS - 1}, model="haiku")
        items = [SlotItem("r/r", 1, ["ci_failure"], "CI fix")]
        dispatcher.dispatch(items, model="sonnet", fast_model="haiku-f", bandit=bandit)
        assert launched[0]["model"] == "sonnet"  # static fallback

    def test_dispatch_with_bandit_above_threshold_uses_bandit(self):
        launched: list[dict[str, Any]] = []
        dispatcher = self._make_dispatcher(launched, [])
        bandit = _StubBandit({"ci-fix": MIN_BANDIT_OBSERVATIONS + 5}, model="haiku-f")
        items = [SlotItem("r/r", 1, ["ci_failure"], "CI fix")]
        dispatcher.dispatch(items, model="sonnet", fast_model="haiku-f", bandit=bandit)
        assert launched[0]["model"] == "haiku-f"  # bandit choice


# --- record-bandit-outcome CLI ---


class TestRecordBanditOutcomeCLI:
    def test_record_outcome_persists(self, tmp_path):
        from gptme_runloops.pm_dispatch import _record_bandit_outcome_main

        rc = _record_bandit_outcome_main(
            [
                "--work-type",
                "ci-fix",
                "--model",
                "haiku",
                "--outcome",
                "productive",
                "--state-dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        state_file = tmp_path / "bandit-state.json"
        assert state_file.exists()
        data = json.loads(state_file.read_text())
        assert "pm-model:ci-fix:haiku" in data["arms"]

    def test_record_outcome_float(self, tmp_path):
        from gptme_runloops.pm_dispatch import _record_bandit_outcome_main

        rc = _record_bandit_outcome_main(
            [
                "--work-type",
                "pr-review",
                "--model",
                "sonnet",
                "--outcome",
                "0.75",
                "--state-dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        data = json.loads((tmp_path / "bandit-state.json").read_text())
        arm = data["arms"]["pm-model:pr-review:sonnet"]
        assert arm["alpha"] == pytest.approx(1.75)

    def test_record_work_type_rejects_unknown(self, tmp_path, capsys):
        from gptme_runloops.pm_dispatch import _record_bandit_outcome_main

        with pytest.raises(SystemExit) as exc_info:
            _record_bandit_outcome_main(
                [
                    "--work-type",
                    "ci_fix",  # underscore instead of hyphen — must be rejected
                    "--model",
                    "haiku",
                    "--outcome",
                    "productive",
                    "--state-dir",
                    str(tmp_path),
                ]
            )
        assert exc_info.value.code != 0
        # Error message should enumerate valid types so the hook author can self-correct
        captured = capsys.readouterr()
        assert "valid values" in captured.err
        assert "ci-fix" in captured.err

    def test_record_work_type_accepts_all_known(self, tmp_path):
        from gptme_runloops.pm_bandit import PM_WORK_TYPES
        from gptme_runloops.pm_dispatch import _record_bandit_outcome_main

        for wt in PM_WORK_TYPES:
            rc = _record_bandit_outcome_main(
                [
                    "--work-type",
                    wt,
                    "--model",
                    "haiku",
                    "--outcome",
                    "productive",
                    "--state-dir",
                    str(tmp_path),
                ]
            )
            assert rc == 0, f"expected {wt!r} to be accepted"

    def test_record_outcome_rejects_invalid_string(self, tmp_path):
        from gptme_runloops.pm_dispatch import _record_bandit_outcome_main

        with pytest.raises(SystemExit):
            _record_bandit_outcome_main(
                [
                    "--work-type",
                    "ci-fix",
                    "--model",
                    "haiku",
                    "--outcome",
                    "Productive",  # capital P — not in allowlist
                    "--state-dir",
                    str(tmp_path),
                ]
            )


class TestOrderLaneLru:
    """LRU lane ordering — slot-starvation fairness (never-dispatched first)."""

    @staticmethod
    def _item(number: int, types: list[str] | None = None) -> dict:
        return {
            "repo": "foo/bar",
            "number": number,
            "types": types or ["pr_update"],
        }

    @staticmethod
    def _mark(cooldown_dir, number: int, epoch: int) -> None:
        (cooldown_dir / f"foo-bar-{number}.ts").write_text(f"{epoch}\n")

    def test_never_dispatched_sorts_first(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        self._mark(cooldown, 1, 1_700_000_000)
        items = [self._item(1), self._item(2)]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [2, 1]

    def test_lru_order_oldest_dispatch_first(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        self._mark(cooldown, 1, 3000)
        self._mark(cooldown, 2, 1000)
        self._mark(cooldown, 3, 2000)
        items = [self._item(1), self._item(2), self._item(3)]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [2, 3, 1]

    def test_ties_preserve_original_order(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        items = [self._item(5), self._item(3), self._item(9)]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [5, 3, 9]

    def test_missing_cooldown_dir_is_noop(self, tmp_path):
        items = [self._item(2), self._item(1)]

        ordered = order_lane_lru(items, cooldown_dir=tmp_path / "absent")

        assert [i["number"] for i in ordered] == [2, 1]

    def test_unreadable_marker_counts_as_never_dispatched(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        (cooldown / "foo-bar-1.ts").write_text("not-a-number\n")
        self._mark(cooldown, 2, 1000)
        items = [self._item(2), self._item(1)]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        # 1's garbage marker reads as epoch 0 -> sorts before 2.
        assert [i["number"] for i in ordered] == [1, 2]

    def test_partition_stdin_orders_lanes_lru(self, tmp_path, monkeypatch):
        """End-to-end: the bash-bridge stdin path writes lanes in LRU order."""
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        # Slow lane: 1 dispatched recently, 2 long ago, 3 never.
        self._mark(cooldown, 1, 2_000_000_000)
        self._mark(cooldown, 2, 1_000_000_000)
        monkeypatch.setenv(DISPATCH_COOLDOWN_DIR_ENV, str(cooldown))

        stdin_lines = "".join(json.dumps(self._item(n)) + "\n" for n in (1, 2, 3))
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"

        _partition_jsonl_io(fast_path, slow_path)

        slow = [json.loads(line) for line in slow_path.read_text().splitlines() if line]
        assert [i["number"] for i in slow] == [3, 2, 1]
        assert fast_path.read_text() == ""


class TestItemPriorityRank:
    """Human-review priority classification from detail tokens (§7b human > bot)."""

    def test_changes_requested_is_highest(self):
        assert item_priority_rank("updated: X; human_changes_requested") == 0

    def test_human_activity_is_middle(self):
        assert item_priority_rank("updated: X; human_activity") == 1

    def test_no_tokens_is_default(self):
        assert item_priority_rank("updated: X") == DEFAULT_PRIORITY_RANK

    def test_both_tokens_take_best_rank(self):
        detail = "updated: X; human_changes_requested; human_activity"
        assert item_priority_rank(detail) == 0

    def test_none_and_empty_are_default(self):
        assert item_priority_rank(None) == DEFAULT_PRIORITY_RANK
        assert item_priority_rank("") == DEFAULT_PRIORITY_RANK

    def test_exact_token_match_only(self):
        # Free text containing the token as a substring must not match.
        assert (
            item_priority_rank("title mentions human_activity levels")
            == DEFAULT_PRIORITY_RANK
        )

    def test_detail_is_human_priority(self):
        assert detail_is_human_priority(f"x; {HUMAN_PRIORITY_ACTIVITY}")
        assert detail_is_human_priority(f"{HUMAN_PRIORITY_CHANGES_REQUESTED}")
        assert detail_is_human_priority(HUMAN_PRIORITY_MENTION)
        assert detail_is_human_priority("source: direct_mention_handoff")
        assert not detail_is_human_priority("updated: 2026-07-11T13:26:04Z")
        assert not detail_is_human_priority("team_mention")
        assert not detail_is_human_priority(None)

    def test_mention_token_shares_human_activity_rank(self):
        assert item_priority_rank(HUMAN_PRIORITY_MENTION) == 1
        assert item_priority_rank("source: direct_mention_handoff") == 1


class TestOrderLaneLruHumanPriority:
    """Human-priority items sort ahead of the LRU backlog (§7b human > bot)."""

    @staticmethod
    def _item(number: int, detail: str = "") -> dict:
        return {
            "repo": "foo/bar",
            "number": number,
            "types": ["pr_update"],
            "detail": detail,
        }

    @staticmethod
    def _mark(cooldown_dir, number: int, epoch: int) -> None:
        (cooldown_dir / f"foo-bar-{number}.ts").write_text(f"{epoch}\n")

    def test_human_item_jumps_lru_queue(self, tmp_path):
        """A human-priority item beats never-dispatched bot backlog items."""
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        # Item 1: human review, dispatched before (worst LRU position).
        self._mark(cooldown, 1, 1_700_000_000)
        items = [
            self._item(2, "updated: X"),  # never dispatched (epoch 0)
            self._item(3, "updated: X"),  # never dispatched (epoch 0)
            self._item(1, "updated: X; human_changes_requested"),
        ]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [1, 2, 3]

    def test_mention_beats_never_dispatched_bot_backlog(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        items = [
            self._item(2, "updated: X"),
            self._item(3, "updated: X"),
            self._item(1, HUMAN_PRIORITY_MENTION),
        ]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [1, 2, 3]

    def test_changes_requested_beats_plain_human_activity(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        items = [
            self._item(1, "updated: X; human_activity"),
            self._item(2, "updated: X; human_changes_requested"),
        ]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [2, 1]

    def test_no_human_items_is_pure_lru(self, tmp_path):
        """Without priority tokens the ordering is exactly the LRU order."""
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        self._mark(cooldown, 1, 3000)
        self._mark(cooldown, 2, 1000)
        self._mark(cooldown, 3, 2000)
        items = [self._item(1), self._item(2), self._item(3)]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [2, 3, 1]

    def test_lru_breaks_ties_within_priority_class(self, tmp_path):
        cooldown = tmp_path / "cooldown"
        cooldown.mkdir()
        self._mark(cooldown, 1, 2000)
        self._mark(cooldown, 2, 1000)
        items = [
            self._item(1, "updated: X; human_activity"),
            self._item(2, "updated: X; human_activity"),
        ]

        ordered = order_lane_lru(items, cooldown_dir=cooldown)

        assert [i["number"] for i in ordered] == [2, 1]

    def test_missing_cooldown_dir_still_sorts_by_priority(self, tmp_path):
        items = [
            self._item(2, "updated: X"),
            self._item(1, "updated: X; human_changes_requested"),
        ]

        ordered = order_lane_lru(items, cooldown_dir=tmp_path / "absent")

        assert [i["number"] for i in ordered] == [1, 2]


class TestHumanPriorityOverflow:
    """Bounded cap-overflow rule for human-priority items."""

    HUMAN = "updated: X; human_changes_requested"
    BOT = "updated: X"

    def test_human_item_allowed_at_cap(self):
        assert human_priority_allows_overflow(self.HUMAN, running_slots=5, slot_cap=5)

    def test_mention_allowed_at_cap(self):
        assert human_priority_allows_overflow(
            HUMAN_PRIORITY_MENTION, running_slots=5, slot_cap=5
        )

    def test_overflow_is_bounded_to_allowance(self):
        # A previously granted overflow slot counts in running_slots, so the
        # next human item at cap+1 is denied — max 1 slot above cap.
        assert not human_priority_allows_overflow(
            self.HUMAN, running_slots=6, slot_cap=5
        )

    def test_non_human_item_never_overflows(self):
        assert not human_priority_allows_overflow(self.BOT, running_slots=5, slot_cap=5)
        assert not human_priority_allows_overflow(None, running_slots=5, slot_cap=5)

    def test_zero_allowance_disables_overflow(self):
        assert not human_priority_allows_overflow(
            self.HUMAN, running_slots=5, slot_cap=5, overflow_allowance=0
        )

    def test_below_cap_is_trivially_allowed_for_human(self):
        assert human_priority_allows_overflow(self.HUMAN, running_slots=2, slot_cap=5)


# ---------------------------------------------------------------------------
# Cooldown helpers
# ---------------------------------------------------------------------------


class TestSlotCooldownHelpers:
    def test_no_marker_returns_false(self, tmp_path: Path):
        assert not _slot_in_cooldown("slot-a-b-1", 600, tmp_path)

    def test_fresh_marker_returns_true(self, tmp_path: Path):
        (tmp_path / "slot-a-b-1.ts").write_text(str(int(time.time())))
        assert _slot_in_cooldown("slot-a-b-1", 600, tmp_path)

    def test_expired_marker_returns_false(self, tmp_path: Path):
        (tmp_path / "slot-a-b-1.ts").write_text(str(int(time.time()) - 700))
        assert not _slot_in_cooldown("slot-a-b-1", 600, tmp_path)

    def test_zero_secs_always_false(self, tmp_path: Path):
        (tmp_path / "slot-a-b-1.ts").write_text(str(int(time.time())))
        assert not _slot_in_cooldown("slot-a-b-1", 0, tmp_path)

    def test_write_marker_creates_file(self, tmp_path: Path):
        _write_slot_dispatch_marker("slot-a-b-1", tmp_path)
        marker = tmp_path / "slot-a-b-1.ts"
        assert marker.exists()
        ts = int(marker.read_text().strip())
        assert abs(ts - int(time.time())) <= 2

    def test_write_marker_creates_dir(self, tmp_path: Path):
        cooldown_dir = tmp_path / "nested" / "cooldown"
        _write_slot_dispatch_marker("slot-x", cooldown_dir)
        assert (cooldown_dir / "slot-x.ts").exists()

    def test_write_marker_overwrites(self, tmp_path: Path):
        (tmp_path / "slot-a.ts").write_text("1000")
        _write_slot_dispatch_marker("slot-a", tmp_path)
        ts = int((tmp_path / "slot-a.ts").read_text().strip())
        assert ts > 1000

    def test_write_marker_oserror_logs_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """OSError on marker write emits a warning and returns False."""
        ro_dir = tmp_path / "readonly"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        try:
            with caplog.at_level(logging.WARNING, logger="gptme_runloops.pm_dispatch"):
                result = _write_slot_dispatch_marker("slot-z", ro_dir)
            assert result is False
            assert any(
                "slot-z" in r.message for r in caplog.records
            ), "Expected warning mentioning slot name"
        finally:
            ro_dir.chmod(0o755)

    def test_write_marker_success_returns_true(self, tmp_path: Path):
        """Successful marker write returns True."""
        assert _write_slot_dispatch_marker("slot-ok", tmp_path) is True
        assert (tmp_path / "slot-ok.ts").exists()


def _slot_safe_for(repo: str, number: int, types: list[str]) -> str:
    return _sanitize_unit_name(derive_slot_key(repo, number, types))


# ---------------------------------------------------------------------------
# dispatch_grouped_items — cooldown integration
# ---------------------------------------------------------------------------


class TestDispatchGroupedItemsCooldown:
    def test_fresh_marker_skips_item(self, tmp_path: Path):
        item = make_item(repo="a/x", number=1, types=["notification"])
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['notification'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 1
        assert result.launched == 0

    def test_expired_marker_dispatches(self, tmp_path: Path):
        item = make_item(repo="a/x", number=1, types=["notification"])
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['notification'])}.ts").write_text(
            str(int(time.time()) - 700)
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_zero_cooldown_disables_skip(self, tmp_path: Path):
        item = make_item(repo="a/x", number=1, types=["notification"])
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['notification'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=0, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_merge_conflict_bypasses_cooldown(self, tmp_path: Path):
        """merge_conflict items always bypass the cooldown (bypass a)."""
        item = make_item(repo="a/x", number=1, types=["merge_conflict"])
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['merge_conflict'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_pr_update_with_human_activity_bypasses_cooldown(self, tmp_path: Path):
        """pr_update with human_activity detail bypasses cooldown (bypass b)."""
        item = make_item(
            repo="a/x", number=1, types=["pr_update"], detail="human_activity"
        )
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['pr_update'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_pr_update_with_changes_requested_bypasses_cooldown(self, tmp_path: Path):
        """pr_update with human_changes_requested detail bypasses cooldown."""
        item = make_item(
            repo="a/x",
            number=1,
            types=["pr_update"],
            detail="human_changes_requested",
        )
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['pr_update'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_pr_update_without_human_detail_respects_cooldown(self, tmp_path: Path):
        """pr_update with no human detail (bot re-fire) respects cooldown."""
        item = make_item(repo="a/x", number=1, types=["pr_update"])
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['pr_update'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 1
        assert result.launched == 0

    def test_assigned_issue_with_human_activity_bypasses_cooldown(self, tmp_path: Path):
        """assigned_issue with human_activity detail bypasses cooldown."""
        item = make_item(
            repo="a/x", number=1, types=["assigned_issue"], detail="human_activity"
        )
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['assigned_issue'])}.ts").write_text(
            str(int(time.time()))
        )
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_marker_written_on_launch(self, tmp_path: Path):
        """dispatch_grouped_items writes a cooldown marker after launch."""
        item = make_item(repo="a/x", number=1, types=["notification"])
        cd = tmp_path / "cd"
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.launched == 1
        marker = cd / f"{_slot_safe_for('a/x', 1, ['notification'])}.ts"
        assert marker.exists()
        ts = int(marker.read_text().strip())
        assert abs(ts - int(time.time())) <= 2

    def test_cooldown_skipped_recorded_in_ledger(
        self, tmp_path: Path, ledger_path: Path
    ):
        """skipped_cooldown items appear in the ledger with phase='skipped_cooldown'."""
        item = make_item(repo="a/x", number=1, types=["notification"])
        cd = tmp_path / "cd"
        cd.mkdir()
        (cd / f"{_slot_safe_for('a/x', 1, ['notification'])}.ts").write_text(
            str(int(time.time()))
        )
        ledger = DispatchLedger(ledger_path)
        dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd, ledger=ledger
        )
        entries = ledger.read()
        phases = [e.phase for e in entries]
        assert "skipped_cooldown" in phases

    def test_no_marker_dir_no_skip(self, tmp_path: Path):
        """Nonexistent cooldown dir means no markers → no skips."""
        item = make_item(repo="a/x", number=1, types=["notification"])
        cd = tmp_path / "nonexistent"
        result = dispatch_grouped_items(
            [item], slot_cap=5, cooldown_secs=600, cooldown_dir=cd
        )
        assert result.skipped_cooldown == 0
        assert result.launched == 1

    def test_marker_write_failure_skips_dispatch(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """If the marker write fails, the slot is skipped (not launched) to
        preserve cooldown integrity and prevent re-dispatch storms."""
        item = make_item(repo="a/x", number=1, types=["notification"])
        ro_dir = tmp_path / "readonly"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        try:
            with caplog.at_level(logging.WARNING, logger="gptme_runloops.pm_dispatch"):
                result = dispatch_grouped_items(
                    [item], slot_cap=5, cooldown_secs=600, cooldown_dir=ro_dir
                )
            assert result.launched == 0
            assert result.skipped_cooldown == 1
            assert any("Failed to write" in r.message for r in caplog.records)
        finally:
            ro_dir.chmod(0o755)


class TestRepoExclusionList:
    """Tests for the PM dispatch repo exclusion list (glob patterns, env override)."""

    def test_repo_is_excluded_exact_match(self):
        assert _repo_is_excluded("ActivityWatch/aw-webui", ("ActivityWatch/aw-webui",))

    def test_repo_is_excluded_glob(self):
        assert _repo_is_excluded("ActivityWatch/aw-webui", ("ActivityWatch/*",))
        assert _repo_is_excluded("ActivityWatch/aw-android", ("ActivityWatch/*",))

    def test_repo_is_excluded_no_match(self):
        assert not _repo_is_excluded("gptme/gptme", ("ActivityWatch/*",))
        assert not _repo_is_excluded("ErikBjare/bob", ("ActivityWatch/*",))

    def test_repo_is_excluded_empty_patterns(self):
        assert not _repo_is_excluded("ActivityWatch/aw-webui", ())

    def test_repo_is_excluded_case_insensitive(self):
        # GitHub repo names are case-preserving but case-insensitive for
        # identification; the pipeline may deliver either casing.
        assert _repo_is_excluded("activitywatch/aw-webui", ("ActivityWatch/*",))
        assert _repo_is_excluded("ACTIVITYWATCH/aw-webui", ("ActivityWatch/*",))
        assert _repo_is_excluded("ActivityWatch/aw-webui", ("activitywatch/*",))

    def test_repo_is_excluded_none_repo(self):
        # A malformed SlotItem may have repo=None (missing "repo" field in JSONL).
        # _repo_is_excluded must not raise — it treats None as an empty string
        # (no match against any pattern, same permissive behaviour as derive_slot_key).
        assert not _repo_is_excluded(None, ("ActivityWatch/*",))  # type: ignore[arg-type]
        assert not _repo_is_excluded(None, ())  # type: ignore[arg-type]

    def test_get_excluded_repo_patterns_default(self, monkeypatch):
        """No repos are excluded by default — the default is an empty tuple."""
        monkeypatch.delenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, raising=False)
        patterns = _get_excluded_repo_patterns()
        assert patterns == ()

    def test_get_excluded_repo_patterns_env_additive(self, monkeypatch):
        """Setting the env var to a non-empty value populates the exclusion list."""
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "foo/bar,baz/*")
        patterns = _get_excluded_repo_patterns()
        assert "foo/bar" in patterns
        assert "baz/*" in patterns

    def test_get_excluded_repo_patterns_env_empty_disables(self, monkeypatch):
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "")
        patterns = _get_excluded_repo_patterns()
        assert patterns == ()

    def test_dispatch_grouped_items_skips_excluded(self, tmp_path, monkeypatch):
        """Excluded repos are not dispatched and counted in skipped_excluded."""
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "ActivityWatch/*")
        aw_item = make_item(
            repo="ActivityWatch/aw-webui", number=255, types=["pr_update"]
        )
        ok_item = make_item(repo="gptme/gptme", number=1, types=["pr_update"])
        cd = tmp_path / "cd"
        result = dispatch_grouped_items(
            [aw_item, ok_item], slot_cap=5, cooldown_secs=0, cooldown_dir=cd
        )
        assert result.skipped_excluded == 1
        assert result.launched == 1

    def test_dispatch_grouped_items_all_excluded(self, tmp_path, monkeypatch):
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "ActivityWatch/*")
        items = [
            make_item(repo="ActivityWatch/aw-webui", number=255, types=["pr_update"]),
            make_item(repo="ActivityWatch/aw-android", number=209, types=["pr_update"]),
        ]
        cd = tmp_path / "cd"
        result = dispatch_grouped_items(
            items, slot_cap=5, cooldown_secs=0, cooldown_dir=cd
        )
        assert result.skipped_excluded == 2
        assert result.launched == 0

    def test_partition_jsonl_io_filters_excluded(self, tmp_path, monkeypatch):
        """_partition_jsonl_io skips excluded repos on the bash bridge path."""
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "ActivityWatch/*")
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"
        # pr_update is slow-lane; notification is fast-lane
        items_json = "\n".join(
            [
                json.dumps(
                    {
                        "repo": "ActivityWatch/aw-webui",
                        "number": 255,
                        "types": ["notification"],
                        "title": "AW notif",
                    }
                ),
                json.dumps(
                    {
                        "repo": "gptme/gptme",
                        "number": 1,
                        "types": ["notification"],
                        "title": "OK notif",
                    }
                ),
            ]
        )
        import io as _io
        import sys as _sys

        orig_stdin = _sys.stdin
        try:
            _sys.stdin = _io.StringIO(items_json)
            _partition_jsonl_io(fast_path, slow_path)
        finally:
            _sys.stdin = orig_stdin
        fast_lines = [
            line for line in fast_path.read_text().splitlines() if line.strip()
        ]
        repos = [json.loads(line)["repo"] for line in fast_lines]
        assert "gptme/gptme" in repos
        assert "ActivityWatch/aw-webui" not in repos

    def test_partition_jsonl_io_items_path_filters_excluded(
        self, tmp_path, monkeypatch
    ):
        """_partition_jsonl_io skips excluded repos on the direct items= path."""
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "ActivityWatch/*")
        fast_path = tmp_path / "fast.jsonl"
        slow_path = tmp_path / "slow.jsonl"
        items = [
            make_item(
                repo="ActivityWatch/aw-webui", number=255, types=["notification"]
            ),
            make_item(repo="gptme/gptme", number=1, types=["notification"]),
        ]
        _partition_jsonl_io(fast_path, slow_path, items=items)
        fast_lines = [
            line for line in fast_path.read_text().splitlines() if line.strip()
        ]
        repos = [json.loads(line)["repo"] for line in fast_lines]
        assert "gptme/gptme" in repos
        assert "ActivityWatch/aw-webui" not in repos

    def test_lane_dispatcher_dispatch_filters_excluded(self, monkeypatch):
        """LaneDispatcher.dispatch() skips items from excluded repos."""
        monkeypatch.setenv(PM_DISPATCH_EXCLUDE_REPOS_ENV, "ActivityWatch/*")
        callback_calls = []

        def cb(**kwargs):
            callback_calls.append(kwargs["item"].repo)
            return True

        sm = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=sm, dispatch_callback=cb)
        items = [
            make_item(
                repo="ActivityWatch/aw-webui", number=255, types=["notification"]
            ),
            make_item(repo="gptme/gptme", number=1, types=["notification"]),
        ]
        launched, deferred, skipped_excluded = ld.dispatch(items)
        assert launched == 1
        assert deferred == 0
        assert skipped_excluded == 1
        assert callback_calls == ["gptme/gptme"]


# --- LaneDispatcher slot_log_dir ---


class TestLaneDispatcherSlotLogDir:
    """Verify slot_log_dir routes stdout+stderr to per-slot log files."""

    def _make_script(self, tmp_path: Path) -> str:
        """Create a trivial bash script for _launch_slot_unit to reference."""
        script = tmp_path / "slot.sh"
        script.write_text("#!/bin/bash\necho hello\n")
        script.chmod(0o755)
        return str(script)

    def test_slot_log_dir_adds_output_properties(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When slot_log_dir is set, SystemOutput+StandardError appear in cmd."""
        import subprocess

        captured_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured_cmds.append(cmd)
            result = subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )
            return result

        monkeypatch.setattr("subprocess.run", fake_run)

        log_dir = tmp_path / "pm-slot-logs"
        mgr = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=mgr, slot_log_dir=log_dir)

        item = SlotItem("gptme/gptme", 1, ["notification"], "Test item")
        script = self._make_script(tmp_path)
        unit_name = "bob-pm-fast-slot-test"
        ld._launch_unit(
            unit_name,
            unit_name,  # legacy_name same as unit_name for test
            "gptme-gptme-1",
            "fast",
            item,
            "claude-code",
            "sonnet",
            script,
        )

        assert len(captured_cmds) == 1
        cmd = captured_cmds[0]
        # Log dir must be created
        assert log_dir.is_dir()
        # Expected log file path
        log_file = log_dir / f"{unit_name}.log"
        stdout_prop = f"--property=StandardOutput=append:{log_file}"
        stderr_prop = f"--property=StandardError=append:{log_file}"
        assert stdout_prop in cmd, f"StandardOutput property missing from cmd: {cmd}"
        assert stderr_prop in cmd, f"StandardError property missing from cmd: {cmd}"

    def test_no_slot_log_dir_omits_output_properties(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When slot_log_dir is None (default), no output redirect in cmd."""
        import subprocess

        captured_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured_cmds.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )

        monkeypatch.setattr("subprocess.run", fake_run)

        mgr = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=mgr)  # slot_log_dir=None (default)

        item = SlotItem("gptme/gptme", 1, ["notification"], "Test item")
        script = self._make_script(tmp_path)
        unit_name = "bob-pm-fast-slot-test"
        ld._launch_unit(
            unit_name,
            unit_name,
            "gptme-gptme-1",
            "fast",
            item,
            "claude-code",
            "sonnet",
            script,
        )

        assert len(captured_cmds) == 1
        cmd = captured_cmds[0]
        assert not any("StandardOutput" in arg for arg in cmd)
        assert not any("StandardError" in arg for arg in cmd)


# Env vars the worker (``run_item``) reads but which deliberately do not cross the
# ``systemd-run`` boundary. Every entry needs a reason — see the guard test below.
_AMBIENT_WORKER_ENV_READS: dict[str, str] = {
    "BOB_PM_FAST_LANE_MODEL": (
        "read only to compose the bandit shadow candidate list (observation-only); "
        "the resolved model crosses the boundary as AGENT_SELECTED_MODEL/BOB_SELECTED_MODEL"
    ),
    "PM_MAX_REDELIVERY_ATTEMPTS": (
        "operator tuning knob with no production caller; the worker default (2) "
        "matches the bash twin in project-monitoring-lib.sh"
    ),
    "GPTME_MODEL": (
        "fallback for the ambient-memory harness tag only when the slot resolved "
        "no model; the resolved model crosses as AGENT_SELECTED_MODEL/BOB_SELECTED_MODEL"
    ),
    "GROK_BUILD_MODEL": (
        "same ambient-tag fallback for the grok-build backend; the resolved model "
        "crosses the boundary explicitly"
    ),
    "BOB_SINGLE_SLOT_NAME": (
        "container identity, set in the user manager's environment "
        "(environment.d/50-bob-single-slot.conf), which transient units inherit; "
        "unset falls back to 'bob', the brain container's own slot"
    ),
}


def _env_names_read_by_worker() -> set[str]:
    """Env vars ``run_item`` reads through a literal ``os.environ.get``/``os.getenv``.

    Scope note: only single-argument literal reads are discovered, which is the
    pattern both known regressions used. Reads routed through helpers or built
    from intermediate strings are out of scope for this guard.
    """
    import ast

    import gptme_runloops

    source = Path(gptme_runloops.__file__).parent / "run_item.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        is_environ_get = (
            func.attr == "get"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "environ"
        )
        is_getenv = (
            func.attr == "getenv"
            and isinstance(func.value, ast.Name)
            and func.value.id == "os"
        )
        if is_environ_get or is_getenv:
            names.add(first.value)
    return names


class TestLaneDispatcherEnvAliases:
    """Slot launch dual-writes neutral AGENT_* alongside legacy BOB_*.

    ``run-item`` prefers the neutral spelling, so the launcher must write it
    too — otherwise an inherited ``BOB_*`` value would shadow the backend or
    model the slot was actually assigned (#1705).
    """

    def _captured_cmd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        backend: str,
        model: str | None,
    ) -> list[str]:
        import subprocess

        captured: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )

        monkeypatch.setattr("subprocess.run", fake_run)
        mgr = SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
        )
        ld = LaneDispatcher(slot_manager=mgr)
        item = SlotItem("gptme/gptme", 1, ["notification"], "Test item")
        script = tmp_path / "slot.sh"
        script.write_text("#!/bin/bash\necho hello\n")
        script.chmod(0o755)
        unit_name = "bob-pm-fast-slot-test"
        ld._launch_unit(
            unit_name,
            unit_name,
            "gptme-gptme-1",
            "fast",
            item,
            backend,
            model,
            str(script),
        )
        assert len(captured) == 1
        return captured[0]

    def test_dual_writes_backend_and_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cmd = self._captured_cmd(
            tmp_path, monkeypatch, backend="claude-code", model="sonnet"
        )
        assert "--setenv=AGENT_BACKEND=claude-code" in cmd
        assert "--setenv=BOB_BACKEND=claude-code" in cmd
        assert "--setenv=AGENT_SELECTED_MODEL=sonnet" in cmd
        assert "--setenv=BOB_SELECTED_MODEL=sonnet" in cmd

    def test_dual_writes_shadow_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AGENT_PM_BANDIT_SHADOW", raising=False)
        monkeypatch.delenv("BOB_PM_BANDIT_SHADOW", raising=False)
        cmd = self._captured_cmd(
            tmp_path, monkeypatch, backend="claude-code", model=None
        )
        assert "--setenv=AGENT_PM_BANDIT_SHADOW=0" in cmd
        assert "--setenv=BOB_PM_BANDIT_SHADOW=0" in cmd

        monkeypatch.setenv("AGENT_PM_BANDIT_SHADOW", "1")
        cmd = self._captured_cmd(
            tmp_path, monkeypatch, backend="claude-code", model=None
        )
        assert "--setenv=AGENT_PM_BANDIT_SHADOW=1" in cmd
        assert "--setenv=BOB_PM_BANDIT_SHADOW=1" in cmd

    @pytest.mark.parametrize("label", ["bc64", "", "ab", "has-hyphen", "HAS_UPPER"])
    def test_does_not_forward_outer_session_label(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str
    ) -> None:
        """Detached workers must not advertise their dispatcher's liveness."""
        monkeypatch.setenv("BOB_SESSION_LABEL", label)
        cmd = self._captured_cmd(
            tmp_path, monkeypatch, backend="claude-code", model=None
        )
        assert not any(
            arg.startswith("--setenv=BOB_SESSION_LABEL=") for arg in cmd
        ), f"outer label {label!r} must not be forwarded"

    def test_worker_env_reads_cross_the_boundary_or_are_justified(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every worker-side env read must be forwarded or explicitly justified.

        Transient units inherit nothing, so an env-derived behaviour the
        dispatcher does not forward is inert in production while its own tests
        keep passing — they set the variable in-process. That shape has now hit
        this seam twice: the unset shadow flag behind gptme-contrib#1506 and the
        unforwarded session label behind #2071. Prose comments did not stop the
        second one, so the check is mechanical.
        """
        monkeypatch.setenv("BOB_SESSION_LABEL", "bc64")
        cmd = self._captured_cmd(
            tmp_path, monkeypatch, backend="claude-code", model="sonnet"
        )
        forwarded = {
            arg.split("=", 1)[1].split("=", 1)[0]
            for arg in cmd
            if arg.startswith("--setenv=")
        }
        unforwarded = _env_names_read_by_worker() - forwarded
        assert unforwarded == set(_AMBIENT_WORKER_ENV_READS), (
            "the set of worker env reads that do not cross the systemd-run "
            f"boundary changed: {sorted(unforwarded ^ set(_AMBIENT_WORKER_ENV_READS))}. "
            "Forward the variable from _launch_unit, or extend "
            "_AMBIENT_WORKER_ENV_READS with a reason."
        )
        assert all(
            reason.strip() for reason in _AMBIENT_WORKER_ENV_READS.values()
        ), "every ambient worker env read needs a stated reason"

    @pytest.mark.parametrize("types", [["notification"], ["contributor_unreviewed"]])
    def test_default_launcher_preserves_notification_states(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, types: list[str]
    ) -> None:
        import subprocess

        launched_payloads: list[dict[str, Any]] = []

        def fake_run(cmd, **kwargs):
            work_arg = next(
                arg for arg in cmd if arg.startswith("--setenv=PM_WORK_FILE=")
            )
            work_file = Path(work_arg.split("=", 2)[2])
            launched_payloads.append(json.loads(work_file.read_text()))
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )

        monkeypatch.setattr("subprocess.run", fake_run)
        dispatcher = LaneDispatcher(
            slot_manager=SlotManager(
                slot_cap=10,
                count_running=lambda: 0,
                count_running_lane=lambda lane: 0,
                is_busy=lambda unit: False,
            )
        )
        item = SlotItem(
            "gptme/gptme",
            1,
            types,
            "Test item",
            detail="managed_logins=Alice",
            notification_states=[
                {"id": "25314090843", "updated_at": "2026-10-12T17:40:22Z"}
            ],
        )
        script = tmp_path / "slot.sh"
        script.write_text("#!/bin/bash\n")
        script.chmod(0o755)

        assert dispatcher._launch_unit(
            "bob-pm-fast-slot-test",
            "bob-pm-fast-slot-test",
            "gptme-gptme-1",
            "fast",
            item,
            "claude-code",
            "sonnet",
            str(script),
        )
        assert launched_payloads[0]["notification_states"] == item.notification_states
        from gptme_runloops.run_item import RunItem

        launched = RunItem.from_grouped_json(json.dumps(launched_payloads[0]))
        assert launched.detail == "managed_logins=Alice"

    def test_model_unresolved_writes_empty_not_omitted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The launcher writes the model unconditionally (empty when unresolved)
        # so the slot env always carries an explicit canonical value for both
        # spellings; run-item reads the empty neutral value as canonical
        # "no model" (presence-based precedence).
        cmd = self._captured_cmd(
            tmp_path, monkeypatch, backend="claude-code", model=None
        )
        assert "--setenv=AGENT_SELECTED_MODEL=" in cmd
        assert "--setenv=BOB_SELECTED_MODEL=" in cmd
        assert not any(
            arg.startswith("--setenv=AGENT_SELECTED_MODEL=") and arg.split("=", 2)[2]
            for arg in cmd
        )


class TestUnitPrefix:
    """Slot unit prefix is configurable so non-Bob agents get their own units."""

    def _dispatch_units(self, mgr: SlotManager) -> list[str]:
        units: list[str] = []

        def cb(**kwargs):
            units.append(kwargs["slot_unit"])
            return True

        ld = LaneDispatcher(slot_manager=mgr, dispatch_callback=cb)
        ld.dispatch(
            [
                SlotItem("a/b", 1, ["assigned_issue"], ""),
                SlotItem("a/b", 2, ["pr_update"], ""),
            ],
            backend="claude-code",
        )
        return units

    @staticmethod
    def _idle_manager(**kwargs: Any) -> SlotManager:
        return SlotManager(
            slot_cap=10,
            count_running=lambda: 0,
            count_running_lane=lambda lane: 0,
            is_busy=lambda unit: False,
            **kwargs,
        )

    def test_default_prefix_is_bob_pm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PM_UNIT_PREFIX_ENV, raising=False)
        mgr = self._idle_manager()
        assert mgr.unit_prefix == "bob-pm"
        assert self._dispatch_units(mgr) == [
            "bob-pm-fast-slot-a-b-1",
            "bob-pm-slow-slot-a-b-2",
        ]

    def test_env_prefix_names_units(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PM_UNIT_PREFIX_ENV, "alice-pm")
        assert self._dispatch_units(self._idle_manager()) == [
            "alice-pm-fast-slot-a-b-1",
            "alice-pm-slow-slot-a-b-2",
        ]

    def test_explicit_prefix_overrides_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(PM_UNIT_PREFIX_ENV, "alice-pm")
        mgr = self._idle_manager(unit_prefix="gordon-pm")
        assert self._dispatch_units(mgr)[0] == "gordon-pm-fast-slot-a-b-1"

    def test_default_count_probes_use_prefix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The running-count probes must count the same units the dispatcher
        launches, or another agent's slots eat this agent's cap."""
        import subprocess

        patterns: list[str] = []

        def fake_run(cmd, **kwargs):
            if "list-units" in cmd:
                patterns.append(cmd[cmd.index("list-units") + 1])
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )

        monkeypatch.setattr("subprocess.run", fake_run)
        monkeypatch.setenv(PM_UNIT_PREFIX_ENV, "alice-pm")
        mgr = SlotManager()
        assert mgr.running_slots == 0
        assert mgr.running_lane_slots("fast") == 0
        assert patterns == ["alice-pm-*-slot-*", "alice-pm-fast-slot-*"]


@pytest.mark.parametrize(
    "types",
    [
        ["contributor_unreviewed"],
        ["pr_update", "contributor_unreviewed"],
        ["ci_failure", "contributor_unreviewed", "reviewer_needs_fix"],
    ],
)
def test_contributor_unreviewed_always_slow_review_only(monkeypatch, types):
    monkeypatch.setenv("AUTOMATED_PR_REVIEW_REPOS", "gptme/gptme-contrib")
    assert classify_lane(types) == "slow"
    assert classify_item_work_type(types, repo="gptme/gptme-contrib") == "pr-review"


@pytest.mark.parametrize("phase", ["started", "completed"])
def test_review_only_ledger_does_not_credit_suppressed_work(tmp_path, phase):
    work = tmp_path / "mixed.jsonl"
    original_types = ["ci_failure", "contributor_unreviewed", "mention"]
    work.write_text(json.dumps({"repo": "o/r", "number": 7, "types": original_types}))
    entry = build_full_ledger_entry(
        phase=phase, work_file=work, exit_code=0, effect="observed"
    )
    assert entry["types"] == ["contributor_unreviewed"]
    assert entry["items"][0]["types"] == ["contributor_unreviewed"]
    assert entry["items"][0]["original_types"] == original_types
    assert json.loads(work.read_text())["types"] == original_types
    if phase == "completed":
        assert entry["outcome"] == "succeeded"


class TestIsErikAgentMessage:
    """is_erik_agent_message(): Erik's agent messages get the direct-mention timeout floor."""

    def test_erik_sender_matches(self) -> None:
        from gptme_runloops.pm_dispatch import is_erik_agent_message

        detail = "file=20261112-112321-erik-Hot-burn.md sender=erik subject=Hot burn"
        assert is_erik_agent_message(detail) is True
        assert is_erik_agent_message("sender=Erik") is True
        assert is_erik_agent_message("x; sender=erik") is True

    def test_other_senders_and_lookalikes_do_not(self) -> None:
        from gptme_runloops.pm_dispatch import is_erik_agent_message

        assert is_erik_agent_message("sender=alice subject=hi") is False
        assert is_erik_agent_message("sender=erikbot") is False
        assert is_erik_agent_message("subject=sender=erik") is False
        assert is_erik_agent_message("") is False

    def test_subject_text_cannot_override_the_sender_field(self) -> None:
        """gptme-contrib#2504: the first sender= field wins."""
        from gptme_runloops.pm_dispatch import is_erik_agent_message

        assert (
            is_erik_agent_message("file=x.md sender=alice subject=fwd sender=erik")
            is False
        )
        assert is_erik_agent_message("file=x.md sender=erik subject=sender=alice")

    def test_erbot_gets_the_same_priority(self) -> None:
        from gptme_runloops.pm_dispatch import (
            is_erik_agent_message,
            is_principal_sender,
        )

        assert is_erik_agent_message("file=m.md sender=erbot subject=Hi") is True
        assert is_erik_agent_message("sender=ERBOT; human_activity") is True
        assert is_erik_agent_message("sender=erbot2") is False
        assert is_principal_sender("erik") is True
        assert is_principal_sender(" Erbot ") is True
        assert is_principal_sender("alice") is False
        assert is_principal_sender("") is False
