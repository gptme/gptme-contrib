"""Tests for request record persistence and resilience to corrupt JSON files."""

from __future__ import annotations

import json
import time

import pytest
from click.testing import CliRunner
from gptme_session_router import records
from gptme_session_router.cli import cli


@pytest.mark.parametrize(
    "rid,payload",
    [
        ("r-list", "[1, 2, 3]"),
        ("r-null", "null"),
        ("r-str", '"corrupt"'),
        ("r-int", "42"),
    ],
)
def test_load_returns_none_for_non_dict_json(rid: str, payload: str) -> None:
    (records.records_dir() / f"{rid}.json").write_text(payload, encoding="utf-8")
    assert records.load(rid) is None


def test_update_recovers_from_non_dict_json() -> None:
    (records.records_dir() / "r-bad.json").write_text("[1, 2, 3]", encoding="utf-8")
    before, after = records.update("r-bad", status="queued")
    assert before == {"id": "r-bad"}
    assert after["id"] == "r-bad"
    assert after["status"] == "queued"


def test_all_records_and_pending_for_skip_non_dict_json() -> None:
    good = {
        "id": "r-good",
        "created_at": 100.0,
        "status": "queued",
        "session_id": "sid-1",
    }
    records.save(good)
    for name, payload in [
        ("r-list.json", "[]"),
        ("r-null.json", "null"),
        ("r-str.json", '"oops"'),
        ("r-int.json", "123"),
    ]:
        (records.records_dir() / name).write_text(payload, encoding="utf-8")

    all_recs = records.all_records()
    assert [r["id"] for r in all_recs] == ["r-good"]

    pending = records.pending_for(session_id="sid-1", pane=None)
    assert [r["id"] for r in pending] == ["r-good"]


def test_all_records_and_pending_for_handle_null_or_non_numeric_created_at() -> None:
    sample_records: list[dict[str, object]] = [
        {"id": "r-older", "created_at": 100, "status": "queued", "session_id": "sid-1"},
        {
            "id": "r-newest",
            "created_at": 200.5,
            "status": "queued",
            "session_id": "sid-1",
        },
        {"id": "r-null", "created_at": None, "status": "queued", "session_id": "sid-1"},
        {
            "id": "r-str",
            "created_at": "2026-01-01",
            "status": "queued",
            "session_id": "sid-1",
        },
        {"id": "r-bool", "created_at": True, "status": "queued", "session_id": "sid-1"},
        {"id": "r-missing", "status": "queued", "session_id": "sid-1"},
    ]
    for rec in sample_records:
        (records.records_dir() / f"{rec['id']}.json").write_text(
            json.dumps(rec), encoding="utf-8"
        )

    all_recs = records.all_records()
    ids = [r["id"] for r in all_recs]
    assert ids[:2] == ["r-newest", "r-older"]
    assert set(ids[2:]) == {"r-null", "r-str", "r-bool", "r-missing"}

    pending = records.pending_for(session_id="sid-1", pane=None)
    assert len(pending) == 6


@pytest.mark.parametrize(
    "value",
    [None, "bad", True, float("nan"), float("inf"), float("-inf"), 10**400],
)
def test_created_at_timestamp_invalid_returns_none(value: object) -> None:
    assert records.created_at_timestamp({"created_at": value}) is None


def test_created_at_timestamp_missing_returns_none() -> None:
    assert records.created_at_timestamp({}) is None


def test_created_at_timestamp_valid_returns_float() -> None:
    assert records.created_at_timestamp({"created_at": 0}) == 0.0
    assert records.created_at_timestamp({"created_at": 150.5}) == 150.5


def test_all_records_handles_non_finite_and_huge_int_created_at() -> None:
    (records.records_dir() / "r-good.json").write_text(
        json.dumps({"id": "r-good", "created_at": 150.0, "status": "queued"}),
        encoding="utf-8",
    )
    for rid, raw in [
        ("r-nan", '{"id": "r-nan", "created_at": NaN, "status": "queued"}'),
        ("r-inf", '{"id": "r-inf", "created_at": Infinity, "status": "queued"}'),
        ("r-ninf", '{"id": "r-ninf", "created_at": -Infinity, "status": "queued"}'),
        (
            "r-huge",
            f'{{"id": "r-huge", "created_at": {10**400}, "status": "queued"}}',
        ),
    ]:
        (records.records_dir() / f"{rid}.json").write_text(raw, encoding="utf-8")

    ids = [r["id"] for r in records.all_records()]
    assert ids[0] == "r-good"
    assert set(ids[1:]) == {"r-nan", "r-inf", "r-ninf", "r-huge"}


def test_inbox_cmd_handles_invalid_and_out_of_range_created_at() -> None:
    valid_ts = 1_700_000_000.0
    valid_hhmm = time.strftime("%H:%M", time.localtime(valid_ts))
    for rid, raw in [
        (
            "r-valid",
            json.dumps(
                {
                    "id": "r-valid",
                    "created_at": valid_ts,
                    "status": "routed",
                    "text": "ok",
                }
            ),
        ),
        (
            "r-null",
            '{"id": "r-null", "created_at": null, "status": "routed", "text": "a"}',
        ),
        (
            "r-str",
            '{"id": "r-str", "created_at": "bad", "status": "routed", "text": "b"}',
        ),
        (
            "r-bool",
            '{"id": "r-bool", "created_at": true, "status": "routed", "text": "b2"}',
        ),
        (
            "r-missing",
            '{"id": "r-missing", "status": "routed", "text": "b3"}',
        ),
        (
            "r-nan",
            '{"id": "r-nan", "created_at": NaN, "status": "routed", "text": "c"}',
        ),
        (
            "r-inf",
            '{"id": "r-inf", "created_at": Infinity, "status": "routed", "text": "d"}',
        ),
        (
            "r-huge",
            f'{{"id": "r-huge", "created_at": {10**400}, "status": "routed", "text": "e"}}',
        ),
        (
            "r-oor",
            '{"id": "r-oor", "created_at": 1e20, "status": "routed", "text": "f"}',
        ),
    ]:
        (records.records_dir() / f"{rid}.json").write_text(raw, encoding="utf-8")

    res = CliRunner().invoke(cli, ["inbox"])
    assert res.exit_code == 0, res.output
    assert f"r-valid  {valid_hhmm}" in res.output
    for rid in (
        "r-null",
        "r-str",
        "r-bool",
        "r-missing",
        "r-nan",
        "r-inf",
        "r-huge",
        "r-oor",
    ):
        assert f"{rid}  ??:??" in res.output
