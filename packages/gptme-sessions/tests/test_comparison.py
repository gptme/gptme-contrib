"""Cross-harness comparisons keep own usage separate from descendant totals."""

import json
import time

import pytest
from click.testing import CliRunner

from gptme_session_records import comparison
from gptme_session_records.comparison import (
    compare_records,
    extract_comparison_metrics,
    link_codex_parents,
    validate_prices,
)
from gptme_session_records.record import SessionRecord
from gptme_session_records.signals import extract_from_path
from gptme_session_records.store import SessionStore
from gptme_sessions.reader_cli import cli


def event(second, total, pct=None, *, window=10080, reset=9999, last=None):
    payload = {
        "type": "token_count",
        "info": {"total_token_usage": total, "last_token_usage": last or total},
    }
    if pct is not None:
        payload["rate_limits"] = {
            "primary": {"used_percent": pct, "window_minutes": window, "resets_at": reset}
        }
    return {"type": "event_msg", "timestamp": f"2026-12-01T00:00:{second:02d}Z", "payload": payload}


def codex_rows(native="root", parent=None):
    meta = {"id": native, "originator": "codex_cli_rs"}
    if parent:
        meta["forked_from_id"] = parent
        meta["source"] = "subagent"
    return [
        {"type": "session_meta", "timestamp": "2026-12-01T00:00:00Z", "payload": meta},
        {"type": "turn_context", "payload": {"model": "custom"}},
        event(
            1,
            {
                "input_tokens": 100,
                "cached_input_tokens": 80,
                "output_tokens": 10,
                "total_tokens": 110,
            },
            10,
        ),
        event(
            3,
            {
                "input_tokens": 200,
                "cached_input_tokens": 160,
                "output_tokens": 20,
                "total_tokens": 220,
            },
            12,
            last={
                "input_tokens": 100,
                "cached_input_tokens": 80,
                "output_tokens": 10,
                "total_tokens": 110,
            },
        ),
    ]


def record(sid="r", **kwargs):
    rows = kwargs.pop("rows", codex_rows())
    return SessionRecord(
        session_id=sid,
        harness="codex",
        model="custom",
        timestamp="2026-12-01T00:00:00Z",
        comparison_metrics=extract_comparison_metrics(rows, "codex"),
        **kwargs,
    )


PRICES = {"custom": {"input": 8, "cache_read": 0.4, "output": 40}}


def test_codex_own_usage_and_explicit_cache_prices():
    r = record()
    r.cost_usd = 999  # A reported number must not override list price.
    row = compare_records([r], prices=PRICES)[0]
    assert row["input_tokens"] == 200
    assert row["list_price_usd"] == pytest.approx((40 * 8 + 160 * 0.4 + 20 * 40) / 1e6)
    assert row["reported_usd"] is None
    assert row["billed_usd"] is None
    assert row["subscription_equivalent_usd"] is None


def test_codex_long_context_is_priced_per_request():
    prices = {
        "custom": {
            **PRICES["custom"],
            "long_context_threshold": 90,
            "long_context": {"input": 16, "cache_read": 0.8, "output": 60},
        }
    }
    result = compare_records([record()], prices=prices)[0]
    assert result["list_price_usd"] == pytest.approx((40 * 16 + 160 * 0.8 + 20 * 60) / 1e6)


def test_codex_increment_over_an_unseen_request_has_no_known_tier():
    # 100 -> 300 tokens, but the last request had 50: another one had 150.
    rows = codex_rows()
    total = {"input_tokens": 300, "output_tokens": 20, "total_tokens": 320}
    last = {"input_tokens": 50, "output_tokens": 5, "total_tokens": 55}
    rows[-1] = event(3, total, 12, last=last)
    tiers = {
        "long_context_threshold": 120,
        "long_context": {"input": 16, "cache_read": 0.8, "output": 60},
    }
    tiered = compare_records([record(rows=rows)], prices={"custom": {**PRICES["custom"], **tiers}})
    assert tiered[0]["list_price_usd"] is None
    assert tiered[0]["input_tokens"] == 300
    flat = compare_records([record(rows=rows)], prices=PRICES)
    assert flat[0]["list_price_usd"] is not None


def test_root_rollup_counts_each_child_once_and_uses_wall_time():
    root = record("root")
    child = record("child", parent_session_id="root")
    grandchild = record("grandchild", parent_session_id="child")
    rows = compare_records([root, child, grandchild], roll_up=True, prices=PRICES)
    assert len(rows) == 1
    assert rows[0]["subagent_count"] == 2
    assert rows[0]["input_tokens"] == 600
    assert rows[0]["wall_seconds"] == 3
    assert rows[0]["session_seconds"] == 9
    assert rows[0]["list_price_usd"] == pytest.approx(3 * 0.001184)


def test_unknown_cost_or_tokens_never_becomes_a_partial_total():
    parent = record("root")
    child = record("child", parent_session_id="root")
    child.comparison_metrics["usage"]["model"] = "unpriced"
    for sample in child.comparison_metrics["turn_usage"]:
        sample["model"] = "unpriced"
    row = compare_records([parent, child], roll_up=True, prices=PRICES)[0]
    assert row["list_price_usd"] is None
    child.comparison_metrics = None
    row = compare_records([parent, child], roll_up=True, prices=PRICES)[0]
    assert row["input_tokens"] is None
    assert row["metrics_coverage"] == "1/2"


def test_shared_quota_is_allocated_once_and_short_windows_are_ignored():
    a, b = record("a"), record("b")
    rows = compare_records([a, b], prices=PRICES, monthly_usd=200)
    weekly = 200 * 12 * 7 / 365.25
    assert sum(r["subscription_equivalent_usd"] for r in rows) == pytest.approx(0.02 * weekly)
    assert rows[0]["subscription_equivalent_usd"] == pytest.approx(0.01 * weekly)
    short = record(
        rows=[
            *codex_rows()[:2],
            event(1, {"input_tokens": 100}, 10, window=300),
            event(3, {"input_tokens": 200}, 12, window=300),
        ]
    )
    assert (
        compare_records([short], prices=PRICES, monthly_usd=200)[0]["subscription_equivalent_usd"]
        is None
    )


def test_quota_is_unknown_when_a_codex_session_has_no_metrics():
    # It may have run at any time, so part of each increment could be its own.
    b = record("b")
    b.comparison_metrics = None
    rows = compare_records([record("a"), b], prices=PRICES, monthly_usd=200)
    assert [r["subscription_equivalent_usd"] for r in rows] == [None, None]


def test_quota_reset_is_unknown_instead_of_charged_as_usage():
    rows = codex_rows()
    rows[-1]["payload"]["rate_limits"]["primary"]["resets_at"] = 10000
    assert (
        compare_records([record(rows=rows)], prices=PRICES, monthly_usd=200)[0][
            "subscription_equivalent_usd"
        ]
        is None
    )


def test_gptme_billed_zero_and_cc_stream_usage_are_distinct():
    gptme = [
        {
            "role": "assistant",
            "timestamp": "2026-12-01T00:00:01Z",
            "metadata": {
                "model": "custom",
                "cost": 0,
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        }
    ]
    metrics = extract_comparison_metrics(gptme, "gptme")
    assert metrics["billed_usd"] == 0
    cc = [
        {
            "type": "assistant",
            "message": {
                "id": "x",
                "model": "custom",
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        }
    ]
    metrics = extract_comparison_metrics(cc + cc, "claude-code")
    assert metrics["usage"]["input_tokens"] == 100
    assert len(metrics["turn_usage"]) == 1
    assert metrics["billed_usd"] is None


def test_linkage_backfills_existing_records_and_both_parent_spellings(tmp_path):
    root, child, grandchild = [
        SessionRecord(session_id=n, harness="codex") for n in ("r", "c", "g")
    ]
    for rec, native, parent_key, parent in [
        (root, "native-r", None, None),
        (child, "native-c", "forked_from_id", "native-r"),
        (grandchild, "native-g", "parent_thread_id", "native-c"),
    ]:
        path = tmp_path / f"rollout-{native}.jsonl"
        meta = {"id": native}
        if parent_key:
            meta[parent_key] = parent
            meta["source"] = "subagent"
        path.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
        rec.trajectory_path = str(path)
    assert link_codex_parents([grandchild, root, child]) == {"c", "g"}
    assert child.parent_session_id == "r"
    assert grandchild.parent_session_id == "c"
    assert link_codex_parents([root, child, grandchild]) == set()


def test_compare_cli_json(tmp_path):
    SessionStore(sessions_dir=tmp_path).append(record())
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps(PRICES))
    result = CliRunner().invoke(
        cli,
        [
            "--sessions-dir",
            str(tmp_path),
            "compare",
            "--since",
            "all",
            "--pricing",
            str(prices),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["sessions"][0]["list_price_usd"] == pytest.approx(0.001184)


@pytest.mark.parametrize(
    "prices",
    [
        {"x": {"input": -1}},
        {"x": {"input": True}},
        {"x": {"input": float("nan")}},
        {"x": {"input": 1, "output": 1, "cache_read": 1, "long_context": {}}},
    ],
)
def test_invalid_pricing_rejected(prices):
    with pytest.raises(ValueError):
        validate_prices(prices)


def test_sync_links_and_comparison_report_end_to_end(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    day = logs / "2026" / "12" / "01"
    day.mkdir(parents=True)
    for native, parent in [("root", None), ("child", "root")]:
        rows = codex_rows(native, parent)
        path = day / f"rollout-2026-12-01T00-00-00-{native}.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    runner = CliRunner()
    store = tmp_path / "store"
    args = [
        "--sessions-dir",
        str(store),
        "sync",
        "--harness",
        "codex",
        "--root",
        f"codex={logs}",
        "--since",
        "all",
        "--comparison",
    ]
    first = runner.invoke(cli, args)
    assert first.exit_code == 0, first.output
    records = SessionStore(sessions_dir=store).load_all()
    assert len(records) == 2
    root = next(r for r in records if r.trajectory_path.endswith("root.jsonl"))
    child = next(r for r in records if r.trajectory_path.endswith("child.jsonl"))
    assert child.parent_session_id == root.session_id
    assert child.comparison_metrics["usage"]["input_tokens"] == 200
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps(PRICES))
    result = runner.invoke(
        cli,
        [
            "--sessions-dir",
            str(store),
            "compare",
            "--since",
            "all",
            "--roll-up",
            "--pricing",
            str(prices),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    (row,) = json.loads(result.output)["sessions"]
    assert row["input_tokens"] == 400
    assert row["subagent_count"] == 1
    assert runner.invoke(cli, args).exit_code == 0
    assert len(SessionStore(sessions_dir=store).load_all()) == 2

    # The root goes on: another run must not keep its first numbers.
    path = day / "rollout-2026-12-01T00-00-00-root.jsonl"
    total = {"input_tokens": 300, "output_tokens": 30, "total_tokens": 330}
    with path.open("a") as f:
        last = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
        f.write(json.dumps(event(5, total, last=last)) + "\n")
    assert runner.invoke(cli, args).exit_code == 0
    records = SessionStore(sessions_dir=store).load_all()
    root = next(r for r in records if r.trajectory_path.endswith("root.jsonl"))
    assert root.comparison_metrics["usage"]["input_tokens"] == 300


def test_plain_sync_leaves_the_comparison_data_out(tmp_path, monkeypatch):
    """It would nearly triple a ledger that every sync rewrites."""
    day = tmp_path / "logs" / "2026" / "12" / "01"
    day.mkdir(parents=True)
    path = day / "rollout-2026-12-01T00-00-00-root.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in codex_rows()))
    args = ["--sessions-dir", str(tmp_path), "sync", "--harness", "codex"]
    args += ["--root", f"codex={tmp_path / 'logs'}", "--since", "all"]
    linked: list = []
    monkeypatch.setattr(comparison, "link_codex_parents", lambda rows: linked.append(rows) or set())
    assert CliRunner().invoke(cli, [*args, "--signals"]).exit_code == 0
    (stored,) = SessionStore(sessions_dir=tmp_path).load_all()
    assert stored.input_tokens == 200
    assert stored.comparison_metrics is None
    assert not linked, "a plain sync leaves parent links alone"
    refused = CliRunner().invoke(cli, [*args, "--no-signals", "--comparison"])
    assert refused.exit_code == 2


def test_compare_links_a_parent_that_was_moved_to_an_archive(tmp_path):
    paths = {}
    for native, parent in (("root", None), ("child", "root")):
        paths[native] = tmp_path / f"rollout-2026-12-01T00-00-00-{native}.jsonl"
        rows = codex_rows(native, parent)
        paths[native].write_text("".join(json.dumps(row) + "\n" for row in rows))
    store = SessionStore(sessions_dir=tmp_path / "store")
    store.append(record("root", trajectory_path=str(paths["root"])))
    store.path.rename(store.path.with_name(f"{store.path.stem}-archive-2026-12.jsonl"))
    store.append(record("child", trajectory_path=str(paths["child"])))
    args = ["--sessions-dir", str(tmp_path / "store"), "compare", "--since", "all"]
    result = CliRunner().invoke(cli, [*args, "--roll-up", "--json"])
    assert result.exit_code == 0, result.output
    (row,) = json.loads(result.output)["sessions"]
    assert (row["session_id"], row["input_tokens"]) == ("root", 400)


def test_missing_usage_is_unknown_even_with_tool_metrics():
    r = record(rows=[{"type": "session_meta", "payload": {"originator": "codex_exec"}}])
    assert compare_records([r], prices=PRICES)[0]["input_tokens"] is None


def test_quota_gap_after_valid_increment_keeps_whole_estimate_unknown():
    rows = codex_rows()
    rows.append(event(5, {"input_tokens": 300, "output_tokens": 30}, 1, reset=10000))
    assert (
        compare_records([record(rows=rows)], prices=PRICES, monthly_usd=200)[0][
            "subscription_equivalent_usd"
        ]
        is None
    )


def test_embedded_cc_child_usage_never_replaces_parent(tmp_path):
    from gptme_session_records.signals import extract_from_path

    parent = tmp_path / "parent.jsonl"
    parent.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-01T00:00:00Z",
                "message": {
                    "id": "p",
                    "model": "custom",
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                    "content": [],
                },
            }
        )
        + "\n"
    )
    child_dir = tmp_path / "parent" / "subagents"
    child_dir.mkdir(parents=True)
    child_rows = [
        {
            "type": "assistant",
            "timestamp": "2026-12-01T00:00:01Z",
            "message": {
                "id": "c",
                "model": "cheap",
                "usage": {"input_tokens": 20, "output_tokens": 2},
                "content": [],
            },
        },
        {
            "type": "result",
            "timestamp": "2026-12-01T00:00:02Z",
            "usage": {"input_tokens": 20, "output_tokens": 2},
        },
    ]
    (child_dir / "agent-c.jsonl").write_text("\n".join(json.dumps(r) for r in child_rows) + "\n")
    result = extract_from_path(parent, comparison=True)
    r = SessionRecord(
        harness="claude-code", model="custom", comparison_metrics=result["comparison_metrics"]
    )
    rows = compare_records(
        [r], prices={**PRICES, "cheap": {"input": 1, "cache_read": 0.1, "output": 2}}
    )
    assert rows[0]["input_tokens"] == 120
    assert rows[0]["model"] == "custom"
    assert rows[0]["subagent_count"] == 1
    assert rows[0]["list_price_usd"] == pytest.approx((100 * 8 + 10 * 40 + 20 * 1 + 2 * 2) / 1e6)


def test_codex_inherited_history_is_excluded_at_native_ordinal_boundary():
    rows = codex_rows("child", "root")
    rows[0]["payload"]["subagent_history_start_ordinal"] = 4
    rows.insert(
        2,
        {
            "type": "response_item",
            "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "inherited"},
        },
    )
    rows.insert(
        4,
        {
            "type": "response_item",
            "payload": {"type": "function_call", "name": "view_image", "call_id": "own"},
        },
    )
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    metrics = extract_comparison_metrics(rows, "codex")
    assert metrics["tools"]["tool_calls"] == {"view_image": 1}
    # Cumulative usage continues from 100 at the inherited boundary to 200.
    assert metrics["usage"]["input_tokens"] == 100


def test_codex_child_is_priced_by_the_context_it_inherited():
    rows = codex_rows("child", "root")
    # The only turn_context (ordinal 1) lies before the history boundary.
    rows[0]["payload"]["subagent_history_start_ordinal"] = 2
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    assert not any(r.get("type") == "turn_context" for r in rows[2:])
    metrics = extract_comparison_metrics(rows, "codex")
    assert metrics["usage"]["model"] == "custom"
    assert {t["model"] for t in metrics["turn_usage"]} == {"custom"}
    r = record("child", rows=rows)
    assert compare_records([r], prices=PRICES)[0]["list_price_usd"] is not None


def test_codex_child_turns_before_its_own_turn_context_use_the_inherited_model():
    rows = codex_rows("child", "root")
    rows[0]["payload"]["subagent_history_start_ordinal"] = 2
    # The child switches model only after its first request.
    rows.insert(3, {"type": "turn_context", "payload": {"model": "switched"}})
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    metrics = extract_comparison_metrics(rows, "codex")
    assert [t["model"] for t in metrics["turn_usage"]] == ["custom", "switched"]


def test_codex_inherited_usage_can_reset_in_child():
    rows = codex_rows("child", "root")
    rows[0]["payload"]["subagent_history_start_ordinal"] = 3
    rows[-1]["payload"]["info"]["total_token_usage"] = {
        "input_tokens": 30,
        "output_tokens": 3,
        "total_tokens": 33,
    }
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    metrics = extract_comparison_metrics(rows, "codex")
    assert metrics["usage"]["input_tokens"] == 30


def test_codex_restart_with_the_same_counts_is_not_a_repeated_snapshot():
    def event(total, last):
        def usage(n):
            return {"input_tokens": n, "output_tokens": 0, "total_tokens": n}

        info = {"total_token_usage": usage(total), "last_token_usage": usage(last)}
        return {"type": "event_msg", "payload": {"type": "token_count", "info": info}}

    def tokens(*events):
        rows = [{"type": "session_meta", "payload": {"id": "s"}}, *(event(*e) for e in events)]
        return extract_comparison_metrics(rows, "codex")["usage"]["input_tokens"]

    # 60 + 40, then the count starts again with one request of 100.
    assert tokens((60, 60), (100, 40), (100, 100)) == 200
    assert tokens((60, 60), (100, 40), (100, 40)) == 100
    assert tokens((60, 60), (60, 60)) == 60


def test_embedded_child_is_not_also_counted_as_an_independent_import(tmp_path):
    root = record("root")
    child = record("child")
    child.trajectory_path = str(tmp_path / "child.jsonl")
    child_metrics = {**child.comparison_metrics, "trajectory_path": child.trajectory_path}
    root.comparison_metrics["embedded_children"] = [child_metrics]
    result = compare_records([root, child], prices=PRICES, roll_up=True)
    assert len(result) == 1
    assert result[0]["input_tokens"] == 400
    assert result[0]["subagent_count"] == 1
    assert result[0]["session_seconds"] == 6


def test_known_missing_descendants_make_root_totals_unknown():
    root = record("root", subagent_summary={"subagents_total": 2})
    row = compare_records([root], roll_up=True, prices=PRICES)[0]
    assert row["missing_subagent_count"] == 2
    assert row["input_tokens"] is None
    assert row["list_price_usd"] is None


def test_rollup_window_follows_the_root_so_a_straddling_run_is_never_partial(tmp_path):
    from datetime import datetime, timedelta, timezone

    def days_ago(days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    root = record("root")
    root.timestamp = days_ago(20)  # older than the default 14d window
    child = record("child", parent_session_id="root")
    child.timestamp = days_ago(1)
    store = SessionStore(sessions_dir=tmp_path)
    store.append(root)
    store.append(child)

    def run(*args):
        result = CliRunner().invoke(
            cli, ["--sessions-dir", str(tmp_path), "compare", "--json", *args]
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["sessions"]

    # Old root outside the window: its in-window child is not promoted to a root row.
    assert run("--roll-up") == []
    assert run("--roll-up", "--since", "all")[0]["member_session_ids"] == ["root", "child"]
    # A flat (per-session) report still filters each record on its own timestamp.
    assert [r["session_id"] for r in run()] == ["child"]


@pytest.mark.parametrize("old", ["a", "b"])
def test_rollup_window_resolves_a_team_cycle_from_every_start(tmp_path, old):
    from datetime import datetime, timedelta, timezone

    def days_ago(days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    a, b = record("a"), record("b")
    a.trajectory_path, b.trajectory_path = str(tmp_path / "a.jsonl"), str(tmp_path / "b.jsonl")
    a.timestamp, b.timestamp = (
        (days_ago(20), days_ago(1)) if old == "a" else (days_ago(1), days_ago(20))
    )
    a.comparison_metrics["embedded_children"] = [
        {**b.comparison_metrics, "trajectory_path": b.trajectory_path}
    ]
    b.comparison_metrics["embedded_children"] = [
        {**a.comparison_metrics, "trajectory_path": a.trajectory_path}
    ]
    store = SessionStore(sessions_dir=tmp_path)
    store.append(a)
    store.append(b)
    result = CliRunner().invoke(
        cli, ["--sessions-dir", str(tmp_path), "compare", "--json", "--roll-up"]
    )
    assert result.exit_code == 0, result.output
    # compare_records keeps the first trajectory, a: its age alone decides.
    rows = json.loads(result.output)["sessions"]
    assert [r["session_id"] for r in rows] == ([] if old == "a" else ["a"])


def test_rollup_harness_filter_follows_the_root(tmp_path):
    store = SessionStore(sessions_dir=tmp_path)
    store.append(record("root"))
    child = record("child", parent_session_id="root")
    child.harness = "claude-code"
    store.append(child)

    def members(*args):
        result = CliRunner().invoke(
            cli,
            ["--sessions-dir", str(tmp_path), "compare", "--json", "--since", "all", *args],
        )
        assert result.exit_code == 0, result.output
        return [r["member_session_ids"] for r in json.loads(result.output)["sessions"]]

    assert members("--roll-up", "--harness", "codex") == [["root", "child"]]
    assert members("--roll-up", "--harness", "claude-code") == []


@pytest.mark.parametrize("args", [["--roll-up"], []], ids=["rollup", "flat"])
def test_window_follows_the_lead_of_an_embedded_team(tmp_path, args):
    from datetime import datetime, timedelta, timezone

    def days_ago(days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    lead = record("lead", trajectory_path=str(tmp_path / "lead.jsonl"))
    lead.timestamp = days_ago(20)
    mate = record("mate", trajectory_path=str(tmp_path / "mate.jsonl"))
    mate.timestamp = days_ago(1)
    lead.comparison_metrics["embedded_children"] = [
        {**mate.comparison_metrics, "trajectory_path": str((tmp_path / "mate.jsonl").resolve())}
    ]
    store = SessionStore(sessions_dir=tmp_path)
    store.append(lead)
    store.append(mate)
    result = CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path), "compare", "--json", *args])
    assert result.exit_code == 0, result.output
    # The team belongs to its 20-day-old lead: no partial row for the teammate.
    assert json.loads(result.output)["sessions"] == []


def test_codex_child_that_only_repeats_the_inherited_counter_used_nothing():
    rows = codex_rows("child", "root")
    rows[0]["payload"]["subagent_history_start_ordinal"] = 3
    rows[-1]["payload"]["info"] = rows[-2]["payload"]["info"]
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    metrics = extract_comparison_metrics(rows, "codex")
    assert metrics["usage"]["input_tokens"] == 0
    assert metrics["usage"]["output_tokens"] == 0
    child = record("child", rows=rows, parent_session_id="root")
    row = compare_records([record("root"), child], roll_up=True, prices=PRICES)[0]
    assert row["input_tokens"] == 200
    assert row["list_price_usd"] == pytest.approx(0.001184)


@pytest.mark.parametrize(
    ("split", "hour_rate", "expected"),
    [
        (None, 16, None),  # unknown mix, different rates
        (None, None, None),  # unknown mix, no one-hour rate to compare with
        (None, 10, 1000),  # unknown mix, but both cost the same
        (0, None, 1000),  # known: no one-hour writes
        (40, 16, 60 * 10 + 40 * 16),
    ],
)
def test_unknown_cache_write_duration_is_not_priced_as_the_cheaper_one(split, hour_rate, expected):
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 100}
    if split is not None:
        usage["cache_creation"] = {
            "ephemeral_5m_input_tokens": 100 - split,
            "ephemeral_1h_input_tokens": split,
        }
    message = {"id": "m", "model": "custom", "usage": usage, "content": []}
    r = record()
    r.harness = "claude-code"
    r.comparison_metrics = extract_comparison_metrics(
        [{"type": "assistant", "message": message}], "claude-code"
    )
    rates = {**PRICES["custom"], "cache_write": 10}
    if hour_rate is not None:
        rates["cache_write_1h"] = hour_rate
    price = compare_records([r], prices={"custom": rates})[0]["list_price_usd"]
    assert price == (None if expected is None else pytest.approx(expected / 1e6))


def test_response_inherited_by_an_embedded_claude_child_is_counted_once(tmp_path):
    from gptme_session_records.signals import extract_from_path

    def message(mid, *tools):
        return {
            "type": "assistant",
            "timestamp": "2026-12-01T00:00:00Z",
            "message": {
                "id": mid,
                "model": "custom",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [
                    {"type": "tool_use", "id": tid, "name": name, "input": {}}
                    for tid, name in tools
                ],
            },
        }

    parent = tmp_path / "parent.jsonl"
    parent.write_text(json.dumps(message("p", ("a", "Agent"))) + "\n")
    child_dir = tmp_path / "parent" / "subagents"
    child_dir.mkdir(parents=True)
    child_rows = [message("p", ("a", "Agent")), message("c", ("b", "Bash"))]
    (child_dir / "agent-c.jsonl").write_text("\n".join(json.dumps(r) for r in child_rows) + "\n")
    r = SessionRecord(
        harness="claude-code",
        model="custom",
        comparison_metrics=extract_from_path(parent, comparison=True)["comparison_metrics"],
    )
    row = compare_records([r])[0]
    assert row["input_tokens"] == 2
    tools = row["tools"]
    assert tools["tool_calls"] == {"Agent": 1, "Bash": 1}
    assert tools["subagent_spawns"] == 1


def test_replayed_user_rows_do_not_stretch_a_child_into_the_parent_run():
    from gptme_session_records.signals import _without_inherited_responses

    def reply(mid, second, call):
        return {
            "type": "assistant",
            "timestamp": f"2026-12-01T00:00:{second:02d}Z",
            "message": {
                "id": mid,
                "model": "custom",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [{"type": "tool_use", "id": call, "name": "Agent", "input": {}}],
            },
        }

    def user(second, call=None):
        content = [{"type": "tool_result", "tool_use_id": call}] if call else "task"
        return {
            "type": "user",
            "timestamp": f"2026-12-01T00:00:{second:02d}Z",
            "message": {"content": content},
        }

    parent = [user(0), reply("p", 5, "spawn"), user(6, "spawn")]
    child = [user(1), reply("p", 5, "spawn"), user(6, "spawn"), reply("c", 50, "own")]
    kept_parent, kept_child = _without_inherited_responses([parent, child])
    assert kept_parent == parent
    assert kept_child == [child[3]]
    own = extract_comparison_metrics(kept_child, "claude-code")
    assert own["end"] - own["start"] == 0


def test_gptme_log_without_usage_records_is_unknown_not_free():
    r = record()
    r.harness = "gptme"
    r.comparison_metrics = extract_comparison_metrics(
        [{"role": "assistant", "content": "hello", "timestamp": "2026-12-01T00:00:00Z"}], "gptme"
    )
    row = compare_records([r], prices=PRICES)[0]
    assert row["input_tokens"] is None
    assert row["list_price_usd"] is None


def test_missing_descendant_known_only_to_a_child_makes_root_totals_unknown():
    root = record("root", subagent_summary={"subagents_total": 0})
    child = record("child", parent_session_id="root", subagent_summary={"subagents_total": 1})
    row = compare_records([root, child], roll_up=True, prices=PRICES)[0]
    assert row["missing_subagent_count"] == 1
    assert row["input_tokens"] is None
    sibling = record("sibling", parent_session_id="root", subagent_summary={"subagents_total": 1})
    row = compare_records([root, child, sibling], roll_up=True, prices=PRICES)[0]
    assert row["missing_subagent_count"] == 2
    grandchild = record("grandchild", parent_session_id="child")
    row = compare_records([root, child, grandchild], roll_up=True, prices=PRICES)[0]
    assert row["missing_subagent_count"] == 0
    assert row["input_tokens"] == 600


def test_codex_total_without_input_and_output_counts_has_no_price():
    rows = [
        {"type": "turn_context", "payload": {"model": "custom"}},
        event(1, {"total_tokens": 110}),
    ]
    row = compare_records([record(rows=rows)], prices=PRICES)[0]
    assert row["total_tokens"] == 110
    assert row["list_price_usd"] is None


def test_gptme_cost_missing_on_one_message_is_not_a_complete_total():
    def message(**metadata):
        usage = {"input_tokens": 10, "output_tokens": 1}
        return {"role": "assistant", "content": "x", "metadata": {"usage": usage, **metadata}}

    def costs(*messages):
        r = record()
        r.harness = "gptme"
        r.comparison_metrics = extract_comparison_metrics(list(messages), "gptme")
        row = compare_records([r])[0]
        return row["reported_usd"], row["billed_usd"]

    assert costs(message(cost=0.1), message(cost=0.2)) == pytest.approx((0.3, 0.3))
    assert costs(message(cost=0.1), message()) == (None, None)


@pytest.mark.parametrize(
    ("second_model", "expected"), [("model-b", None), ("model-a", pytest.approx(0.0003))]
)
def test_total_that_several_models_share_has_no_price(second_model, expected):
    # The result counts 100 tokens no snapshot has, so the split by model is unknown.
    def assistant(ident, model):
        usage = {"input_tokens": 100, "output_tokens": 0}
        return {"type": "assistant", "message": {"id": ident, "model": model, "usage": usage}}

    metrics = extract_comparison_metrics(
        [
            assistant("one", "model-a"),
            assistant("two", second_model),
            {"type": "result", "usage": {"input_tokens": 300, "output_tokens": 0}},
        ],
        "claude-code",
    )
    rates = {
        "model-a": {"input": 1, "cache_read": 0, "output": 0},
        "model-b": {"input": 10, "cache_read": 0, "output": 0},
    }
    row = compare_records(
        [SessionRecord(session_id="s", harness="claude-code", comparison_metrics=metrics)],
        prices=rates,
    )[0]
    assert row["input_tokens"] == 300
    assert row["list_price_usd"] == expected


@pytest.mark.parametrize("error_last", [True, False])
def test_claude_error_message_without_tokens_is_not_a_second_model(error_last):
    def assistant(ident, model, tokens):
        usage = {"input_tokens": tokens, "output_tokens": 0}
        return {"type": "assistant", "message": {"id": ident, "model": model, "usage": usage}}

    rows = [assistant("one", "model-a", 100), assistant("err", "<synthetic>", 0)]
    if not error_last:
        rows.reverse()
    result = {"type": "result", "usage": {"input_tokens": 300, "output_tokens": 0}}
    metrics = extract_comparison_metrics([*rows, result], "claude-code")
    row = compare_records(
        [SessionRecord(session_id="s", harness="claude-code", comparison_metrics=metrics)],
        prices={"model-a": {"input": 1, "cache_read": 0, "output": 0}},
    )[0]
    assert row["list_price_usd"] == pytest.approx(0.0003)


def test_counts_a_claude_log_does_not_state_are_unknown():
    def row(**usage):
        usage = {"input_tokens": 10, "output_tokens": 1, **usage}
        message = {"id": "m", "model": "custom", "usage": usage}
        metrics = extract_comparison_metrics(
            [{"type": "assistant", "message": message}], "claude-code"
        )
        r = SessionRecord(session_id="s", harness="claude-code", comparison_metrics=metrics)
        return compare_records([r])[0]

    unsplit = row(cache_creation_input_tokens=100)
    assert unsplit["cache_creation_tokens"] == 100
    assert unsplit["cache_creation_1h_tokens"] is None
    assert unsplit["reasoning_tokens"] is None
    assert row()["cache_creation_1h_tokens"] == 0  # no writes at all


def test_codex_parent_with_two_ledger_rows_is_not_ambiguous(tmp_path):
    def rollout(native, parent=None):
        path = tmp_path / f"rollout-{native}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in codex_rows(native, parent)))
        return str(path)

    root = rollout("native-r")
    rows = [
        record("r", trajectory_path=root),
        record("r", trajectory_path=root),
        record("c", trajectory_path=rollout("native-c", "native-r")),
    ]
    assert link_codex_parents(rows) == {"c"}
    assert rows[2].parent_session_id == "r"


def test_codex_child_that_starts_again_above_the_inherited_total():
    rows = codex_rows("child", "root")
    rows[0]["payload"]["subagent_history_start_ordinal"] = 3
    # More than the inherited 100, but the first count of the child's own.
    info = rows[-1]["payload"]["info"]
    info["total_token_usage"] = info["last_token_usage"] = {
        "input_tokens": 150,
        "output_tokens": 20,
        "total_tokens": 170,
    }
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    assert extract_comparison_metrics(rows, "codex")["usage"]["input_tokens"] == 150


def test_time_without_an_offset_is_local_time(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        naive, utc = (
            extract_comparison_metrics([{"role": "user", "timestamp": stamp}], "gptme")["start"]
            for stamp in ("2026-12-01T09:00:00", "2026-12-01T00:00:00Z")
        )
    finally:
        monkeypatch.undo()
        time.tzset()
    assert naive == utc


def test_codex_child_without_its_own_context_keeps_the_inherited_model():
    rows = codex_rows("child", "root")
    rows[0]["payload"]["subagent_history_start_ordinal"] = 3
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    child = record("child", rows=rows)
    assert child.comparison_metrics["usage"]["model"] == "custom"
    (row,) = compare_records([child], prices=PRICES)
    assert row["input_tokens"] == 100
    assert row["list_price_usd"] is not None


def test_rollup_window_agrees_on_the_lead_of_mutual_teams(tmp_path):
    from datetime import datetime, timedelta, timezone

    runs = []
    for name, days in (("a", 20), ("b", 1)):
        run = record(name, trajectory_path=str((tmp_path / f"{name}.jsonl").resolve()))
        when = datetime.now(timezone.utc) - timedelta(days=days)
        run.timestamp = when.strftime("%Y-%m-%dT%H:%M:%SZ")
        runs.append(run)
    children = [{**r.comparison_metrics, "trajectory_path": r.trajectory_path} for r in runs]
    store = SessionStore(sessions_dir=tmp_path)
    for run, child in zip(runs, reversed(children)):
        run.comparison_metrics["embedded_children"] = [child]
        store.append(run)

    def shown(*args):
        command = ["--sessions-dir", str(tmp_path), "compare", "--json", "--roll-up", *args]
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0, result.output
        return [row["session_id"] for row in json.loads(result.output)["sessions"]]

    # Run a leads and is 20 days old; b must not bring it back into the window.
    assert shown() == []
    assert shown("--since", "30d") == ["a"]


def test_sessions_that_embed_each_other_keep_one_row(tmp_path):
    a, b = record("a"), record("b")
    a.trajectory_path, b.trajectory_path = str(tmp_path / "a.jsonl"), str(tmp_path / "b.jsonl")
    a_child, b_child = (
        {**r.comparison_metrics, "trajectory_path": r.trajectory_path} for r in (a, b)
    )
    a.comparison_metrics["embedded_children"] = [b_child]
    b.comparison_metrics["embedded_children"] = [a_child]
    rows = compare_records([b, a], roll_up=True, prices=PRICES)
    assert [(row["session_id"], row["input_tokens"]) for row in rows] == [("a", 400)]


def test_claude_reply_split_by_a_tool_result_is_one_turn():
    # Parallel tool calls: a result can land between two blocks of one reply.
    def block(ident, model):
        usage = {"input_tokens": 100, "output_tokens": 5}
        return {"type": "assistant", "message": {"id": ident, "model": model, "usage": usage}}

    metrics = extract_comparison_metrics(
        [
            block("one", "model-a"),
            {"type": "user", "message": {"content": []}},
            block("one", "model-a"),
            block("two", "model-b"),
        ],
        "claude-code",
    )
    assert [turn["input_tokens"] for turn in metrics["turn_usage"]] == [100, 100]
    assert metrics["models_mixed"] is False


def _shifted(rows, seconds):
    """The same run starting `seconds` later, with its quota percentages continuing on."""
    out = []
    for row in rows:
        row = json.loads(json.dumps(row))
        if "timestamp" in row:
            second = int(row["timestamp"][-3:-1]) + seconds
            row["timestamp"] = f"2026-12-01T00:{second // 60:02d}:{second % 60:02d}Z"
        out.append(row)
    return out


def test_quota_used_between_sequential_sessions_is_not_charged_to_the_later_one():
    # A samples 10% then 12%. Account use outside the store lifts it to 20% before
    # B's first sample; B's own second sample reads 22%.
    first = codex_rows()
    second = _shifted(codex_rows(), 60)
    second[2]["payload"]["rate_limits"]["primary"]["used_percent"] = 20
    second[3]["payload"]["rate_limits"]["primary"]["used_percent"] = 22
    rows = compare_records(
        [record("a", rows=first), record("b", rows=second)], prices=PRICES, monthly_usd=200
    )
    weekly = 200 * 12 * 7 / 365.25
    by_id = {r["session_id"]: r["subscription_equivalent_usd"] for r in rows}
    assert by_id["a"] == pytest.approx(0.02 * weekly)
    assert by_id["b"] == pytest.approx(0.02 * weekly)  # never the 8% gap


def test_malformed_rows_do_not_abort_comparison_extraction():
    rows = codex_rows()
    rows[2]["payload"]["info"]["last_token_usage"] = "x"
    assert extract_comparison_metrics(rows, "codex")["usage"]["input_tokens"] == 200
    extract_comparison_metrics([{"type": "assistant", "message": "x"}], "claude-code")


def test_failed_comparison_keeps_the_ordinary_signals(tmp_path, monkeypatch):
    def broken(*_):
        raise TypeError("unexpected row")

    path = tmp_path / "session.jsonl"
    usage = {"input_tokens": 100, "output_tokens": 1}
    message = {"id": "m", "model": "model-a", "content": [], "usage": usage}
    path.write_text(json.dumps({"type": "assistant", "sessionId": "s", "message": message}) + "\n")
    monkeypatch.setattr("gptme_session_records.comparison.extract_comparison_metrics", broken)
    result = extract_from_path(path, comparison=True)
    assert "comparison_metrics" not in result
    assert result["usage"]["input_tokens"] == 100
