from __future__ import annotations

import json

import pytest

from gptme_sessions.session_rows import (
    dedupe_monitoring_pairs,
    load_session_rows,
    load_session_rows_all,
    read_jsonl_rows,
)


def _pm_pair(controller_id: str, worker_id: str, tokens: int = 1000) -> list[dict]:
    return [
        {
            "session_id": controller_id,
            "execution_role": "controller",
            "child_session_ids": [worker_id],
            "token_count": tokens,
            "dispatch_cause": {"id": "pm-slot-gptme-gptme-4856"},
        },
        {
            "session_id": worker_id,
            "execution_role": "worker",
            "parent_session_id": controller_id,
            "token_count": tokens,
            "cost_usd": 0.3,
        },
    ]


def test_keeps_controller_by_default():
    rows = [{"session_id": "auto1", "token_count": 5}, *_pm_pair("c1", "w1")]
    out = dedupe_monitoring_pairs(rows)
    assert [r["session_id"] for r in out] == ["auto1", "c1"]
    assert sum(r["token_count"] for r in out) == 1005


def test_keep_worker():
    out = dedupe_monitoring_pairs(_pm_pair("c1", "w1"), keep="worker")
    assert [r["session_id"] for r in out] == ["w1"]
    assert out[0]["cost_usd"] == 0.3


def test_keeps_unpaired_rows():
    orphan_worker = {"session_id": "w9", "execution_role": "worker"}
    childless = {
        "session_id": "c9",
        "execution_role": "controller",
        "child_session_ids": [],
    }
    lone = _pm_pair("c2", "w2")[0]
    assert dedupe_monitoring_pairs([orphan_worker, childless]) == [
        orphan_worker,
        childless,
    ]
    # a controller whose worker rotated out of the window stays under keep=worker
    assert dedupe_monitoring_pairs([lone], keep="worker") == [lone]


def test_collapses_roleless_child():
    controller, _ = _pm_pair("c1", "w1")
    roleless = {"session_id": "w1", "run_type": "interactive", "token_count": 1000}
    assert [r["session_id"] for r in dedupe_monitoring_pairs([controller, roleless])] == ["c1"]
    assert [
        r["session_id"] for r in dedupe_monitoring_pairs([controller, roleless], keep="worker")
    ] == ["w1"]


@pytest.mark.parametrize("keep", ["controller", "worker"])
def test_recurring_label_children_are_preserved_without_unique_identity(keep):
    controller, worker = _pm_pair("c1", "4033")
    controller["timestamp"] = "2026-03-12T12:00:00Z"
    worker["timestamp"] = "2026-03-12T12:00:00Z"
    unrelated = {"session_id": "4033", "timestamp": "2026-02-01T12:00:00Z"}
    rows = [controller, worker, unrelated]
    assert dedupe_monitoring_pairs(rows, keep=keep) == rows
    assert dedupe_monitoring_pairs([controller, unrelated], keep=keep) == [controller, unrelated]


def test_partial_multi_child_dispatch_keeps_controller_until_all_children_present():
    controller, worker = _pm_pair("c1", "w1")
    controller["child_session_ids"] = ["w1", "w2"]
    assert dedupe_monitoring_pairs([controller, worker], keep="worker") == [controller, worker]
    second = {"session_id": "w2", "token_count": 500}
    assert dedupe_monitoring_pairs([controller, worker, second], keep="worker") == [worker, second]


def test_rejects_bad_keep():
    with pytest.raises(ValueError):
        dedupe_monitoring_pairs([], keep="both")


def test_load_session_rows_one_row_per_session(tmp_path):
    p = tmp_path / "session-records.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in _pm_pair("c1", "w1")) + "\n")
    assert [r["session_id"] for r in load_session_rows(p)] == ["c1"]


def test_load_session_rows_excludes_tagged_duplicates(tmp_path):
    p = tmp_path / "session-records.jsonl"
    rows = [
        {"session_id": "aabbccdd", "token_count": 100},
        {"session_id": "11223344", "duplicate_of": "aabbccdd", "token_count": 0},
        {"session_id": "55667788", "duplicate_of": None, "token_count": 20},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    assert load_session_rows(p) == [rows[0], rows[2]]
    assert load_session_rows(p, include_duplicates=True) == rows
    assert read_jsonl_rows(p) == rows


def test_load_session_rows_keeps_last_unique_id_snapshot_not_recurring_labels(tmp_path):
    p = tmp_path / "session-records.jsonl"
    uuid = "01234567-89ab-cdef-0123-456789abcdef"
    rows = [
        {"session_id": "AABBCCDD", "token_count": 100},
        {"session_id": uuid, "token_count": 50},
        {"session_id": "4033", "token_count": 5},
        {"session_id": "aabbccdd", "token_count": 200, "unknown": "preserved"},
        {"session_id": "4033", "token_count": 10},
        {"token_count": 1},
        {"token_count": 2},
        {"session_id": uuid.upper(), "token_count": 150},
        {"session_id": "custom", "token_count": 3},
        {"session_id": "custom", "token_count": 4},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    assert load_session_rows(p) == rows[2:7] + rows[7:]
    assert sum(r["token_count"] for r in load_session_rows(p)) == 375
    assert load_session_rows(p, include_duplicates=True) == rows


def test_load_session_rows_missing_file(tmp_path):
    assert load_session_rows(tmp_path / "nope.jsonl") == []


def test_read_jsonl_rows_skips_bad_lines(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_text('{"session_id": "a"}\n\nnot json\n[1, 2]\n{"session_id": "b"}\n')
    assert [r["session_id"] for r in read_jsonl_rows(p)] == ["a", "b"]


def test_read_jsonl_rows_skips_undecodable_row(tmp_path):
    # SessionStore keeps a torn multibyte tail byte-for-byte; the reader must
    # skip that row like the store's own loader does, not raise.
    p = tmp_path / "session-records.jsonl"
    p.write_bytes(b'{"session_id":"aaaaaaaa"}\n{"session_id":"bb\xe2\x82\n')
    assert read_jsonl_rows(p) == [{"session_id": "aaaaaaaa"}]


def test_class_share_counts_classified_rows_and_reports_coverage() -> None:
    from gptme_sessions.session_rows import class_share

    rows = [
        {"outcome_class": "maintenance_motion", "dispatch_cause": {"kind": "fanout"}},
        {"outcome_class": "internal_code", "dispatch_cause": {"kind": "fanout"}},
        {"outcome_class": "noop", "dispatch_cause": {"kind": "pm"}},
        {"outcome_class": "external"},
        {"outcome": "productive"},  # unclassified: counts toward coverage only
    ]
    result = class_share(rows, ["maintenance_motion", "noop"])
    assert result["total"] == 5
    assert result["classified"] == 4
    assert result["coverage"] == 0.8
    assert result["non_worthwhile"] == 2
    assert result["share"] == 0.5
    assert result["by_dispatch_source"]["fanout"] == {
        "classified": 2,
        "non_worthwhile": 1,
        "share": 0.5,
    }
    assert result["by_dispatch_source"]["unknown"]["non_worthwhile"] == 0


def test_class_share_without_classified_rows_has_no_share() -> None:
    from gptme_sessions.session_rows import class_share

    result = class_share([{"outcome": "noop"}], ["noop"])
    assert result["share"] is None
    assert result["coverage"] == 0.0
    assert class_share([], ["noop"])["total"] == 0


def test_class_share_counts_a_monitoring_pair_once() -> None:
    from gptme_sessions.session_rows import class_share

    rows = _pm_pair("c1", "w1")
    rows[0]["outcome_class"] = "noop"
    rows[1]["outcome_class"] = "noop"
    assert class_share(dedupe_monitoring_pairs(rows), ["noop"])["classified"] == 1


def test_load_session_rows_all_includes_archived_sessions(tmp_path):
    # A window longer than the rotation keep-days spans the active file and a
    # rotated archive. Reading only the active file silently shrinks the
    # denominator (the P1 on PR #2639); load_session_rows_all must see both.
    archive = tmp_path / "session-records-archive-2026-10.jsonl"
    active = tmp_path / "session-records.jsonl"
    archive.write_text(
        json.dumps({"session_id": "aaaaaaaa", "outcome_class": "noop"}) + "\n",
        encoding="utf-8",
    )
    active.write_text(
        json.dumps({"session_id": "bbbbbbbb", "outcome_class": "internal_code"}) + "\n",
        encoding="utf-8",
    )
    rows = load_session_rows_all([archive, active])
    assert {r["session_id"] for r in rows} == {"aaaaaaaa", "bbbbbbbb"}
    # Reading only the active file, as the pre-fix call site did, loses the archive.
    assert [r["session_id"] for r in load_session_rows(active)] == ["bbbbbbbb"]


def test_load_session_rows_all_keeps_newest_snapshot_across_files(tmp_path):
    # Archives are oldest-first, active is newest: a resumed session must keep
    # its active-file snapshot, not the archived one.
    archive = tmp_path / "session-records-archive-2026-10.jsonl"
    active = tmp_path / "session-records.jsonl"
    archive.write_text(
        json.dumps({"session_id": "aaaaaaaa", "token_count": 100}) + "\n", encoding="utf-8"
    )
    active.write_text(
        json.dumps({"session_id": "aaaaaaaa", "token_count": 900}) + "\n", encoding="utf-8"
    )
    rows = load_session_rows_all([archive, active])
    assert len(rows) == 1
    assert rows[0]["token_count"] == 900


def test_load_session_rows_all_skips_missing_files(tmp_path):
    active = tmp_path / "session-records.jsonl"
    active.write_text(json.dumps({"session_id": "aaaaaaaa"}) + "\n", encoding="utf-8")
    missing = tmp_path / "session-records-archive-2026-09.jsonl"
    assert [r["session_id"] for r in load_session_rows_all([missing, active])] == ["aaaaaaaa"]


def test_load_session_rows_all_filters_to_window_before_pair_collapse(tmp_path):
    # A monitoring worker can finish inside the queried window while its
    # controller started before it. Filtering by id *after* pair collapsing
    # drops the worker (its controller exists in the file) and then filters the
    # kept controller out, so the session silently vanishes from the share.
    # The window filter must run first (the P1 on PR #2639's second review).
    active = tmp_path / "session-records.jsonl"
    rows = _pm_pair("c1", "w1")
    active.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    out = load_session_rows_all([active], session_ids={"w1"})
    assert [r["session_id"] for r in out] == ["w1"]
    # Both in the window: the pair still collapses to the controller.
    both = load_session_rows_all([active], session_ids={"c1", "w1"})
    assert [r["session_id"] for r in both] == ["c1"]
