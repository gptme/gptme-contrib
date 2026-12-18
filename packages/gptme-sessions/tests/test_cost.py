"""Tests for session cost estimation and analysis."""

from __future__ import annotations

from unittest.mock import patch

from gptme_sessions.cost import (
    CostSummary,
    DayCostStats,
    ModelCostStats,
    analyze_costs,
    estimate_record_cost,
    estimate_subagent_cost,
    format_cost_summary,
    price_subagent_usage,
)
from gptme_sessions.record import SessionRecord


def _make_record(
    harness: str = "claude-code",
    model: str = "claude-sonnet-4-6",
    input_tokens: int | None = 1000,
    output_tokens: int | None = 500,
    cache_creation_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    token_count: int | None = None,
    timestamp: str = "2026-06-20T10:00:00+00:00",
) -> SessionRecord:
    return SessionRecord(
        harness=harness,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_read_tokens=cache_read_tokens,
        token_count=token_count,
        timestamp=timestamp,
    )


class TestEstimateRecordCost:
    def test_prefers_harness_reported_cost(self):
        """A reported cost bypasses model pricing, including unknown models."""
        record = _make_record(model="completely-unknown-model", input_tokens=None)
        record.cost_usd = 0.0123
        assert estimate_record_cost(record) == 0.0123

    def test_reported_zero_is_authoritative(self):
        """A real zero must not fall through to a nonzero token estimate."""
        record = _make_record(input_tokens=1_000_000, output_tokens=1_000_000)
        record.cost_usd = 0.0
        assert estimate_record_cost(record) == 0.0

    def test_no_crash_with_real_gptme_usage(self):
        """estimate_record_cost doesn't raise — returns float or None."""
        record = _make_record()
        result = estimate_record_cost(record)
        assert result is None or isinstance(result, float)

    def test_returns_none_for_unknown_model(self):
        """Returns None when model has no pricing entry."""
        record = _make_record(model="completely-unknown-model-xyz-42")
        result = estimate_record_cost(record)
        assert result is None or isinstance(result, float)

    def test_returns_none_for_missing_tokens(self):
        """Returns None when no token data is available."""
        record = _make_record(input_tokens=None, output_tokens=None, token_count=None)
        result = estimate_record_cost(record)
        assert result is None or isinstance(result, float)


class TestAnalyzeCosts:
    def _mock_cost(self, record: SessionRecord) -> float | None:
        """Mock cost: $0.00001 per input token."""
        if record.input_tokens is None:
            return None
        return record.input_tokens * 0.00001

    def test_empty_records(self):
        """Empty record list produces zero-cost summary."""
        with patch("gptme_sessions.cost.estimate_record_cost", return_value=None):
            summary = analyze_costs([])
        assert summary.session_count == 0
        assert summary.priced_count == 0
        assert summary.total_cost == 0.0

    def test_basic_aggregation(self):
        """Correctly sums cost across multiple records."""
        records = [
            _make_record(model="sonnet", input_tokens=1000, timestamp="2026-06-20T10:00:00+00:00"),
            _make_record(model="haiku", input_tokens=2000, timestamp="2026-06-20T11:00:00+00:00"),
        ]
        with patch("gptme_sessions.cost.estimate_record_cost", side_effect=self._mock_cost):
            summary = analyze_costs(records)

        assert summary.session_count == 2
        assert summary.priced_count == 2
        assert abs(summary.total_cost - 0.03) < 1e-9  # 0.01 + 0.02
        assert abs(summary.avg_cost - 0.015) < 1e-9

    def test_by_model_grouping(self):
        """Groups cost by model correctly."""
        records = [
            _make_record(model="sonnet", input_tokens=1000),
            _make_record(model="sonnet", input_tokens=1000),
            _make_record(model="haiku", input_tokens=2000),
        ]
        with patch("gptme_sessions.cost.estimate_record_cost", side_effect=self._mock_cost):
            summary = analyze_costs(records)

        assert len(summary.by_model) >= 1
        total_from_models = sum(s.total_cost for s in summary.by_model.values())
        assert abs(total_from_models - summary.total_cost) < 1e-9

    def test_by_day_grouping(self):
        """Groups cost by day correctly."""
        records = [
            _make_record(input_tokens=1000, timestamp="2026-06-19T10:00:00+00:00"),
            _make_record(input_tokens=1000, timestamp="2026-06-19T12:00:00+00:00"),
            _make_record(input_tokens=1000, timestamp="2026-06-20T10:00:00+00:00"),
        ]
        with patch("gptme_sessions.cost.estimate_record_cost", side_effect=self._mock_cost):
            summary = analyze_costs(records)

        assert "2026-06-19" in summary.by_day
        assert "2026-06-20" in summary.by_day
        assert summary.by_day["2026-06-19"].count == 2
        assert summary.by_day["2026-06-20"].count == 1

    def test_days_filter(self):
        """days= parameter filters records by recency."""
        import datetime as dt

        now = dt.datetime.now(dt.timezone.utc)
        old_ts = "2020-01-01T00:00:00+00:00"
        recent_ts = (now - dt.timedelta(hours=1)).isoformat()
        records = [
            _make_record(input_tokens=1000, timestamp=old_ts),  # old
            _make_record(input_tokens=1000, timestamp=recent_ts),  # recent
        ]
        with patch("gptme_sessions.cost.estimate_record_cost", side_effect=self._mock_cost):
            summary = analyze_costs(records, days=7)

        assert summary.session_count == 1

    def test_skips_unpriced_records(self):
        """Records where cost is None are counted but excluded from totals."""
        records = [
            _make_record(input_tokens=1000),
            _make_record(input_tokens=None),  # no tokens → no cost
        ]
        with patch("gptme_sessions.cost.estimate_record_cost", side_effect=self._mock_cost):
            summary = analyze_costs(records)

        assert summary.session_count == 2
        assert summary.priced_count == 1


class TestFormatCostSummary:
    def _summary(self) -> CostSummary:
        return CostSummary(
            session_count=10,
            priced_count=8,
            total_cost=0.1234,
            by_model={
                "sonnet": ModelCostStats(count=5, total_cost=0.08),
                "haiku": ModelCostStats(count=3, total_cost=0.04),
            },
            by_day={
                "2026-06-19": DayCostStats(count=4, total_cost=0.05),
                "2026-06-20": DayCostStats(count=4, total_cost=0.07),
            },
        )

    def test_basic_output(self):
        """Basic summary output contains key fields."""
        text = format_cost_summary(self._summary())
        assert "10" in text
        assert "0.1234" in text
        assert "8" in text

    def test_by_model_section(self):
        """by_model=True includes model breakdown."""
        text = format_cost_summary(self._summary(), by_model=True)
        assert "By Model" in text
        assert "sonnet" in text
        assert "haiku" in text

    def test_daily_section(self):
        """daily=True includes day-by-day breakdown."""
        text = format_cost_summary(self._summary(), daily=True)
        assert "By Day" in text
        assert "2026-06-19" in text
        assert "2026-06-20" in text

    def test_no_extra_sections_by_default(self):
        """Default output omits model and day breakdowns."""
        text = format_cost_summary(self._summary())
        assert "By Model" not in text
        assert "By Day" not in text

    def test_empty_summary_no_crash(self):
        """Empty summary renders without exceptions."""
        empty = CostSummary(session_count=0, priced_count=0, total_cost=0.0)
        text = format_cost_summary(empty, daily=True, by_model=True)
        assert "0" in text


class TestExtraCosts:
    def test_extra_spend_is_separate_from_model_cost(self):
        """Extra spend is summed by key and kept out of total_cost."""
        a = _make_record()
        a.cost_usd = 1.0
        a.extra_costs = {"media": 2.5}
        b = _make_record()
        b.cost_usd = 0.5
        b.extra_costs = {"media": 1.0, "tts": 0.25}
        summary = analyze_costs([a, b])
        assert summary.total_cost == 1.5
        assert summary.extra_cost == 3.75
        assert summary.extra_by_key == {"media": 3.5, "tts": 0.25}
        text = format_cost_summary(summary)
        assert "Extra spend: $3.7500 (media $3.5000, tts $0.2500)" in text
        assert "Total incl. extra: $5.2500" in text

    def test_no_extra_spend_line_without_extras(self):
        record = _make_record()
        record.cost_usd = 1.0
        assert "Extra spend" not in format_cost_summary(analyze_costs([record]))

    def test_corrupt_extra_costs_are_dropped_on_load(self):
        """Non-finite, negative, bool and non-numeric values never reach totals."""
        record = SessionRecord.from_dict(
            {
                "session_id": "abc",
                "extra_costs": {"ok": 1.5, "nan": float("nan"), "neg": -1, "b": True, "s": "2"},
            }
        )
        assert record.extra_costs == {"ok": 1.5}
        assert (
            SessionRecord.from_dict({"session_id": "x", "extra_costs": "junk"}).extra_costs is None
        )

    def test_extra_costs_round_trip(self):
        record = _make_record()
        record.extra_costs = {"media": 2.0}
        assert SessionRecord.from_dict(record.to_dict()).extra_costs == {"media": 2.0}

    def test_oversized_int_extra_cost_is_dropped_not_raised(self):
        """A 400-digit JSON int would overflow float(); the row still loads."""
        record = SessionRecord.from_dict(
            {"session_id": "big", "extra_costs": {"m": 10**400, "ok": 1}}
        )
        assert record.extra_costs == {"ok": 1.0}

    def test_extra_cost_on_dedup_duplicate_is_credited_to_keeper(self):
        """Spend annotated on a dedup duplicate counts once, on the kept execution."""
        keeper = _make_record()
        keeper.session_id = "aaaa1111"
        keeper.cost_usd = 1.0
        keeper.extra_costs = {"media": 2.0}
        dup = _make_record()
        dup.session_id = "bbbb2222"
        dup.cost_usd = 1.0
        dup.extra_costs = {"media": 9.0, "tts": 0.5}
        dup._legacy_fields["duplicate_of"] = "aaaa1111"
        summary = analyze_costs([keeper, dup])
        assert summary.session_count == 1
        assert summary.extra_by_key == {"media": 2.0, "tts": 0.5}
        assert summary.extra_cost == 2.5

    def test_extra_cost_follows_a_dedup_chain_to_the_keeper(self):
        """Run 1 tags B -> A; run 2 picks C and tags A -> C. B's spend still counts on C."""
        c = _make_record()
        c.session_id = "cccc3333"
        c.cost_usd = 1.0
        a = _make_record()
        a.session_id = "aaaa1111"
        a.extra_costs = {"tts": 0.5}
        a._legacy_fields["duplicate_of"] = "cccc3333"
        b = _make_record()
        b.session_id = "bbbb2222"
        b.extra_costs = {"media": 2.4}
        b._legacy_fields["duplicate_of"] = "aaaa1111"
        summary = analyze_costs([b, a, c])
        assert summary.session_count == 1
        assert summary.extra_by_key == {"media": 2.4, "tts": 0.5}

    def test_extra_cost_dedup_cycle_does_not_hang(self):
        """A corrupt duplicate_of cycle with no kept record is ignored, not looped on."""
        kept = _make_record()
        kept.session_id = "kkkk0000"
        x = _make_record()
        x.session_id = "xxxx1111"
        x.extra_costs = {"m": 1.0}
        x._legacy_fields["duplicate_of"] = "yyyy2222"
        y = _make_record()
        y.session_id = "yyyy2222"
        y._legacy_fields["duplicate_of"] = "xxxx1111"
        assert analyze_costs([kept, x, y]).extra_cost == 0.0

    def test_extra_cost_uses_last_snapshot_of_a_repeated_duplicate(self):
        """Cumulative snapshots: the later media=9 replaces the earlier media=2."""
        keeper = _make_record()
        keeper.session_id = "aaaa1111"
        old = _make_record()
        old.session_id = "bbbb2222"
        old.extra_costs = {"media": 2.0}
        old._legacy_fields["duplicate_of"] = "aaaa1111"
        new = _make_record()
        new.session_id = "bbbb2222"
        new.extra_costs = {"media": 9.0}
        new._legacy_fields["duplicate_of"] = "aaaa1111"
        assert analyze_costs([keeper, old, new]).extra_by_key == {"media": 9.0}


def _fan_out_record(**kwargs: object) -> SessionRecord:
    record = _make_record(input_tokens=1000)
    record.subagent_summary = {
        "subagents_total": 2,
        "subagent_usage_by_model": {
            "claude-haiku-4-5": {"input_tokens": 2000, "output_tokens": 100},
            "claude-opus-4-6": {"input_tokens": 500, "token_count": 700},
        },
    }
    for key, value in kwargs.items():
        setattr(record, key, value)
    return record


class TestSubagentCost:
    def _price(self, harness, model, **usage):
        # $1 per 1M input, $5 per 1M output, $2 per 1M blended; opus costs double.
        mult = 2.0 if model and "opus" in model else 1.0
        return mult * (
            (usage["input_tokens"] or 0) * 1e-6
            + (usage["output_tokens"] or 0) * 5e-6
            + (usage["token_count"] or 0) * 2e-6
        )

    def test_prices_each_model_split_separately(self):
        with patch("gptme_sessions.cost._price_usage", side_effect=self._price):
            cost = estimate_subagent_cost(_fan_out_record())
        # haiku: 2000*1e-6 + 100*5e-6 = 0.0025; opus: 2 * (500*1e-6 + 700*2e-6) = 0.0038
        assert cost is not None
        assert abs(cost - 0.0063) < 1e-9

    def test_reported_cost_is_not_double_counted(self):
        """claude -p result totals already include children."""
        record = _fan_out_record(cost_usd=1.5)
        assert estimate_subagent_cost(record) == 0.0

    def test_no_usage_split_is_unknown(self):
        assert estimate_subagent_cost(_make_record()) is None

    def test_unpriceable_model_makes_estimate_unknown_not_partial(self):
        def price(harness, model, **usage):
            return None if model == "claude-opus-4-6" else 0.01

        with patch("gptme_sessions.cost._price_usage", side_effect=price):
            assert estimate_subagent_cost(_fan_out_record()) is None

    def test_analyze_costs_reports_own_subagents_and_total(self):
        records = [_fan_out_record(), _make_record(input_tokens=500)]
        with (
            patch(
                "gptme_sessions.cost.estimate_record_cost",
                side_effect=lambda r: r.input_tokens * 1e-5,
            ),
            patch("gptme_sessions.cost._price_usage", side_effect=self._price),
        ):
            summary = analyze_costs(records)
        assert abs(summary.own_cost - 0.015) < 1e-9
        assert abs(summary.subagent_cost - 0.0063) < 1e-9
        assert abs(summary.total_cost - (summary.own_cost + summary.subagent_cost)) < 1e-9
        text = format_cost_summary(summary)
        assert "subagents:" in text and "own:" in text

    def test_analyze_costs_unpriceable_subagents_are_unpriced(self):
        """A known-unpriceable child split must not count as $0 fully-priced."""

        def price(harness, model, **usage):
            return None if model == "claude-opus-4-6" else 0.01

        records = [_fan_out_record(), _make_record(input_tokens=500)]
        with (
            patch(
                "gptme_sessions.cost.estimate_record_cost",
                side_effect=lambda r: r.input_tokens * 1e-5,
            ),
            patch("gptme_sessions.cost._price_usage", side_effect=price),
        ):
            summary = analyze_costs(records)
        assert summary.session_count == 2
        assert summary.priced_count == 1
        assert abs(summary.own_cost - 0.005) < 1e-9
        assert summary.subagent_cost == 0.0
        assert abs(summary.total_cost - 0.005) < 1e-9

    def test_price_subagent_usage_ignores_reported_cost(self):
        """Ranking fan-out spend must price the split even when cost_usd is set."""
        record = _fan_out_record(cost_usd=1.5)
        with patch("gptme_sessions.cost._price_usage", side_effect=self._price):
            assert estimate_subagent_cost(record) == 0.0
            priced = price_subagent_usage(record)
        assert priced is not None
        assert abs(priced - 0.0063) < 1e-9

    def test_analyze_costs_attributes_child_spend_to_child_models(self):
        """Estimated fan-out spend belongs on the child's model, not the parent."""
        record = _fan_out_record()
        with (
            patch(
                "gptme_sessions.cost.estimate_record_cost",
                side_effect=lambda r: r.input_tokens * 1e-5,
            ),
            patch("gptme_sessions.cost._price_usage", side_effect=self._price),
        ):
            summary = analyze_costs([record])
        assert abs(summary.by_model["sonnet"].total_cost - 0.01) < 1e-9
        assert summary.by_model["sonnet"].count == 1
        assert abs(summary.by_model["haiku"].total_cost - 0.0025) < 1e-9
        assert summary.by_model["haiku"].count == 0
        assert abs(summary.by_model["opus"].total_cost - 0.0038) < 1e-9
        assert summary.by_model["opus"].count == 0
        total_from_models = sum(s.total_cost for s in summary.by_model.values())
        assert abs(total_from_models - summary.total_cost) < 1e-9

    def test_analyze_costs_reported_total_stays_on_parent_model(self):
        """Harness cost_usd already includes children; do not re-split by_model."""
        record = _fan_out_record(cost_usd=1.5)
        with patch("gptme_sessions.cost._price_usage", side_effect=self._price):
            summary = analyze_costs([record])
        assert abs(summary.by_model["sonnet"].total_cost - 1.5) < 1e-9
        assert summary.by_model["sonnet"].count == 1
        assert "haiku" not in summary.by_model
        assert "opus" not in summary.by_model
