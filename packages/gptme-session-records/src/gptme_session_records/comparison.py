"""Per-session and root-run comparisons, with explicit cost provenance.

Quota allocation assumes the selected Codex sessions share one account. It is
an estimate from coarse account-wide observations, never a provider invoice.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from gptme_sessions.cc_usage import CCUsage
from gptme_sessions.session_tree import _codex_rollout_linkage_detail

from .cost import _price_usage
from .record import SessionRecord
from .session_rows import report_rows

_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_creation_1h_tokens",
    "total_tokens",
    "reasoning_tokens",
)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _timestamp(value: object) -> float | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.timestamp()  # gptme writes local time without an offset
    except (ValueError, OverflowError, OSError):
        return None


def extract_comparison_metrics(msgs: list[dict], harness: str) -> dict[str, Any]:
    """Retain own-transcript evidence without copying raw content into the ledger."""
    from .signals import extract_usage_cc, extract_usage_codex, extract_usage_gptme
    from .tool_breakdown import extract_tool_breakdown

    extractor = {"codex": extract_usage_codex, "claude-code": extract_usage_cc}.get(
        harness, extract_usage_gptme
    )
    previous: dict[str, int] = {}
    previous_last: object = None
    inherited_model = None
    if harness == "codex" and msgs and msgs[0].get("type") == "session_meta":
        boundary = (msgs[0].get("payload") or {}).get("subagent_history_start_ordinal")
        if isinstance(boundary, int) and not isinstance(boundary, bool) and boundary > 0:
            inherited = [r for i, r in enumerate(msgs[1:], 1) if r.get("ordinal", i) < boundary]
            prior = extract_usage_codex(inherited)
            previous = {k: prior[k] for k in _TOKEN_KEYS if k in prior}
            # The last inherited turn_context still describes what follows it.
            inherited_model = prior.get("model")
            msgs = [
                msgs[0],
                *(r for i, r in enumerate(msgs[1:], 1) if r.get("ordinal", i) >= boundary),
            ]
    usage = extractor(msgs)
    if inherited_model and usage:
        usage.setdefault("model", inherited_model)
    timestamps = [t for row in msgs if (t := _timestamp(row.get("timestamp"))) is not None]
    turns: list[dict] = []
    quotas: list[dict] = []
    model = inherited_model or usage.get("model")
    previous_cc = None
    counter_keys: set[str] = set()
    cost_complete = True
    for row in msgs:
        payload = _dict(row.get("payload"))
        if harness == "codex":
            if row.get("type") == "turn_context":
                model = payload.get("model") or model
            if row.get("type") != "event_msg" or payload.get("type") != "token_count":
                continue
            info = _dict(payload.get("info"))
            total = info.get("total_token_usage")
            if isinstance(total, dict):
                current = extract_usage_codex(
                    [
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {"total_token_usage": total},
                            },
                        }
                    ]
                )
                counters = {k: current[k] for k in _TOKEN_KEYS if k in current}
                counter_keys.update(counters)
                delta = {k: v - previous.get(k, 0) for k, v in counters.items()}
                last = info.get("last_token_usage")
                # Equal counts are a repeated snapshot only if the last request is
                # the same one too.
                repeated = counters == previous and previous_last in (None, last)
                restarted = total == last and not repeated
                if restarted or any(v < 0 for v in delta.values()):
                    # A cumulative reset is not evidence of negative spending. The
                    # total is that of the last request only when a count starts.
                    delta = counters
                if any(delta.values()):
                    context = _dict(last).get("input_tokens")
                    if context != delta.get("input_tokens"):
                        # Requests without a snapshot of their own are in here too,
                        # and the last one's context says nothing about theirs.
                        context = None
                    turns.append({**delta, "model": model, "context_tokens": context})
                previous, previous_last = counters, last
            limits = _dict(payload.get("rate_limits"))
            for name in ("primary", "secondary"):
                window = _dict(limits.get(name))
                pct = _number(window.get("used_percent"))
                ts = _timestamp(row.get("timestamp"))
                # Choose the actual 7-day window by duration, not its name.
                if (
                    window.get("window_minutes") == 10080
                    and pct is not None
                    and pct <= 100
                    and ts is not None
                ):
                    quotas.append(
                        {
                            "timestamp": ts,
                            "used_percent": pct,
                            "resets_at": _number(window.get("resets_at")),
                            "window": name,
                        }
                    )
        elif harness == "claude-code":
            if row.get("type") != "assistant":
                continue
            message = _dict(row.get("message"))
            key = CCUsage.parse(message.get("usage")).key(message.get("id"))
            if key is not None and key == previous_cc:
                continue
            previous_cc = key
            if message.get("usage"):
                sample = extract_usage_cc([row])
                turns.append({**sample, "context_tokens": sample.get("context_peak_tokens")})
        elif row.get("role") == "assistant":
            sample = extract_usage_gptme([row])
            if sample and sample.get("total_tokens"):
                cost_complete = cost_complete and "cost" in sample
                turns.append({**sample, "context_tokens": sample.get("context_peak_tokens")})
    # Child rollouts can carry inherited cumulative usage or reset it.
    # Add only increments after their explicit native history boundary. A child
    # that only repeats the inherited counter has no turns and used nothing.
    for counter_key in counter_keys:
        usage[counter_key] = sum(turn.get(counter_key) or 0 for turn in turns)
    if harness != "codex" and not usage.get("total_tokens"):
        # A transcript without usage records sums to zero: unknown, not free.
        for counter_key in _TOKEN_KEYS:
            usage.pop(counter_key, None)
    # Stream-json result totals can supersede incomplete assistant snapshots.
    # In that case per-request tiers cannot be inferred from those snapshots.
    models_mixed = False
    if any(
        sum(t.get(k) or 0 for t in turns) != (usage.get(k) or 0)
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
    ):
        # Nor can the total be split between models when the snapshots name several.
        # Claude Code's own error messages ("<synthetic>") used no tokens.
        models = {t.get("model") for t in turns if t.get("total_tokens")}
        models_mixed = len(models) > 1
        if len(models) == 1:
            usage["model"] = models.pop()
        turns = []
    reported = _number(usage.get("cost")) if cost_complete else None
    if harness == "claude-code":
        cc_costs = [_number(r.get("total_cost_usd")) for r in msgs if r.get("type") == "result"]
        if cc_costs and all(c is not None for c in cc_costs):
            reported = sum(c for c in cc_costs if c is not None)
    return {
        "version": 1,
        "usage": usage,
        "turn_usage": turns,
        "models_mixed": models_mixed,
        "reported_usd": reported,
        "billed_usd": reported if harness == "gptme" else None,
        "start": min(timestamps) if timestamps else None,
        "end": max(timestamps) if timestamps else None,
        "quota_samples": quotas,
        "tools": extract_tool_breakdown(msgs, harness),
    }


def link_codex_parents(records: list[SessionRecord]) -> set[str]:
    """Join native thread ids to ledger ids, including already-imported rows.

    Never overwrite explicit dispatcher lineage, guess ambiguous native ids,
    or create cycles. Missing ancestors remain absent rather than made-up rows.
    """
    by_native: dict[str, list[SessionRecord]] = defaultdict(list)
    parents: dict[str, str] = {}
    for record in records:
        if record.harness != "codex" or not record.trajectory_path:
            continue
        native, parent_native_id, _, _ = _codex_rollout_linkage_detail(Path(record.trajectory_path))
        if native:
            by_native[native].append(record)
        if parent_native_id:
            parents[record.session_id] = parent_native_id
    changed: set[str] = set()
    by_id = {r.session_id: r for r in records}
    for record in records:
        candidates = by_native.get(parents.get(record.session_id, ""), [])
        if record.parent_session_id or len({c.session_id for c in candidates}) != 1:
            continue
        parent = candidates[0]
        visited = {record.session_id}
        ancestor: SessionRecord | None = parent
        while ancestor is not None and ancestor.session_id not in visited:
            visited.add(ancestor.session_id)
            ancestor = by_id.get(ancestor.parent_session_id or "")
        if ancestor is None:
            record.parent_session_id = parent.session_id
            changed.add(record.session_id)
    return changed


def validate_prices(value: object) -> dict[str, dict[str, Any]]:
    """Validate explicit USD-per-million model rates and optional context tier."""
    if not isinstance(value, dict):
        raise ValueError("pricing must map model names to USD-per-million rates")
    for model, rates in value.items():
        if not isinstance(model, str) or not isinstance(rates, dict):
            raise ValueError("pricing must map model names to rate objects")
        for tier in (rates, *([rates["long_context"]] if "long_context" in rates else [])):
            if not isinstance(tier, dict) or any(
                _number(tier.get(k)) is None for k in ("input", "cache_read", "output")
            ):
                raise ValueError(
                    f"{model}: input, cache_read and output rates must be finite and non-negative"
                )
            for key in ("cache_write", "cache_write_1h"):
                if key in tier and _number(tier[key]) is None:
                    raise ValueError(f"{model}: invalid {key} rate")
        if "long_context" in rates and (_number(rates.get("long_context_threshold")) or 0) <= 0:
            raise ValueError(f"{model}: long_context requires a positive long_context_threshold")
    return value


def _list_price(metrics: dict, harness: str, prices: dict) -> float | None:
    if metrics.get("models_mixed"):
        return None
    usage = metrics.get("usage") or {}
    samples = metrics.get("turn_usage") or [usage]
    total = 0.0
    for sample in samples:
        if "input_tokens" in sample and not any(sample.get(k) for k in _TOKEN_KEYS):
            continue  # known to have used nothing: free at any rate
        rates = prices.get(sample.get("model"))
        if rates is None:
            amount = _price_usage(
                harness,
                sample.get("model"),
                **{
                    k: sample.get(k)
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_creation_tokens",
                        "cache_read_tokens",
                        "cache_creation_1h_tokens",
                    )
                },
                token_count=sample.get("total_tokens"),
            )
        else:
            if "input_tokens" not in sample or "output_tokens" not in sample:
                return None
            if "long_context" in rates:
                context = sample.get("context_tokens")
                if _number(context) is None:
                    return None
                if context > rates["long_context_threshold"]:
                    rates = rates["long_context"]
            inp = sample.get("input_tokens") or 0
            cached = sample.get("cache_read_tokens") or 0
            writes = sample.get("cache_creation_tokens") or 0
            hour = sample.get("cache_creation_1h_tokens") or 0
            if harness == "codex":
                inp = max(0, inp - cached)
            if writes and "cache_write" not in rates or hour and "cache_write_1h" not in rates:
                return None
            if (
                writes
                and sample.get("cache_creation_1h_tokens") is None
                and rates.get("cache_write_1h") != rates["cache_write"]
            ):
                return None  # which writes were one-hour is unknown, and it changes the price
            amount = (
                inp * rates["input"]
                + cached * rates["cache_read"]
                + (sample.get("output_tokens") or 0) * rates["output"]
                + (writes - hour) * rates.get("cache_write", 0)
                + hour * rates.get("cache_write_1h", 0)
            ) / 1e6
        if amount is None:
            return None
        total += amount
    return total


def _token_count(usage: dict, key: str) -> int | None:
    """A count the log states, or the zero that a missing cache count stands for."""
    if key in usage or not usage:
        return usage.get(key)
    if key == "cache_creation_1h_tokens":
        return None if usage.get("cache_creation_tokens") else 0
    return 0 if key in {"cache_read_tokens", "cache_creation_tokens"} else None


def _complete_sum(values: list[float | None]) -> float | None:
    return (
        sum(v for v in values if v is not None)
        if values and all(v is not None for v in values)
        else None
    )


def _subscription_costs(rows: list[dict], monthly_usd: float) -> dict[str, float | None]:
    """Allocate each account quota increment once by active list share.

    Only increments between two samples that every active session spans are
    charged, so the result is a lower bound: usage in gaps or at the edge of a
    session, which may belong to the account's other work, is left uncharged.
    """
    codex = [r for r in rows if r["harness"] == "codex"]
    allocations: dict[str, float | None] = {r["session_id"]: None for r in codex}
    samples: dict[float, list[dict]] = defaultdict(list)
    for row in codex:
        for sample in row["_quota"]:
            samples[sample["timestamp"]].append(sample)
    previous = None
    incomplete: set[str] = set()
    weekly_usd = monthly_usd * 12 * 7 / 365.25
    for timestamp, observations in sorted(samples.items()):
        signatures = {(s["used_percent"], s["resets_at"]) for s in observations}
        pct, reset = next(iter(signatures)) if len(signatures) == 1 else (None, None)
        if previous is not None:
            start, old_pct, old_reset = previous
            active = [
                r
                for r in codex
                if r["_start"] is not None
                and r["_end"] is not None
                and r["_start"] < timestamp
                and r["_end"] > start
            ]
            if any(r["_start"] > start or r["_end"] < timestamp for r in active):
                # Usage between samples that no selected session fully spans came
                # partly from outside the store; charge nobody instead of a neighbour.
                previous = (timestamp, pct, reset)
                continue
            valid = (
                pct is not None
                and old_pct is not None
                and reset is not None
                and reset == old_reset
                and pct >= old_pct
            )
            known = all(r["list_price_usd"] is not None for r in active)
            weight = sum(r["list_price_usd"] or 0 for r in active)
            if not valid or not known or weight <= 0:
                incomplete.update(r["session_id"] for r in active)
            else:
                assert pct is not None and old_pct is not None
                for row in active:
                    sid = row["session_id"]
                    allocations[sid] = (allocations[sid] or 0) + (
                        pct - old_pct
                    ) / 100 * weekly_usd * row["list_price_usd"] / weight
        previous = (timestamp, pct, reset)
    for sid in incomplete:
        allocations[sid] = None
    return allocations


def _sum_tools(parts: list[dict | None]) -> dict[str, Any] | None:
    if any(part is None for part in parts):
        return None
    tools: dict[str, Any] = {}
    for key in ("tool_calls", "nested_tool_calls"):
        counts: Counter = Counter()
        for part in parts:
            counts.update((part or {}).get(key) or {})
        tools[key] = dict(counts)
    for key in ("subagent_spawns", "compactions", "image_views"):
        tools[key] = sum((p or {}).get(key, 0) for p in parts)
    return tools


def _known_descendants(root: str, members: list[dict], by_id: dict[str, SessionRecord]) -> int:
    """Count descendants in the group plus those that only a member's summary knows of."""
    children: dict[str | None, list[str]] = defaultdict(list)
    for row in members:
        children[row["parent_session_id"]].append(row["session_id"])
    embedded = {row["session_id"]: row["_embedded_count"] for row in members}
    visited = {root}

    def below(session_id: str) -> int:
        count: int = embedded[session_id]
        for child in children[session_id]:
            if child not in visited:
                visited.add(child)
                count += 1 + below(child)
        known = (by_id[session_id].subagent_summary or {}).get("subagents_total", 0)
        return max(count, int(known or 0))

    return below(root)


def team_leads(records: list[SessionRecord]) -> dict[str, SessionRecord]:
    """The lead that owns each Claude teammate, by the teammate's transcript path.

    Teams that lead each other embed each other: the first path leads.
    """
    embeds: dict[str, dict[str, SessionRecord]] = defaultdict(dict)
    for r in records:
        own_path = str(Path(r.trajectory_path).resolve()) if r.trajectory_path else ""
        for child in (r.comparison_metrics or {}).get("embedded_children") or []:
            if child.get("trajectory_path"):
                embeds[own_path].setdefault(str(Path(child["trajectory_path"]).resolve()), r)
    leads: dict[str, SessionRecord] = {}
    for parent, children in embeds.items():
        for child, lead in children.items():
            if not (child < parent and parent in embeds.get(child, ())):
                leads.setdefault(child, lead)
    return leads


def compare_records(
    records: list[SessionRecord],
    *,
    roll_up: bool = False,
    prices: dict | None = None,
    monthly_usd: float | None = None,
) -> list[dict[str, Any]]:
    """Compare synced executions without adding an existing subagent summary twice."""
    prices = validate_prices(prices or {})
    if monthly_usd is not None and _number(monthly_usd) is None:
        raise ValueError("subscription monthly USD must be finite and non-negative")
    records = [row["_record"] for row in report_rows(records, since_days=None)]
    embedded_paths = team_leads(records).keys()
    embedded_extras = {
        str(Path(r.trajectory_path).resolve()): sum((r.extra_costs or {}).values())
        for r in records
        if r.trajectory_path and str(Path(r.trajectory_path).resolve()) in embedded_paths
    }
    records = [
        r
        for r in records
        if not r.trajectory_path or str(Path(r.trajectory_path).resolve()) not in embedded_paths
    ]
    by_id = {r.session_id: r for r in records}
    own: list[dict[str, Any]] = []
    for record in records:
        metrics = record.comparison_metrics or {}
        components = [metrics, *(metrics.get("embedded_children") or [])]
        usages = [m.get("usage") or {} for m in components]
        usage = metrics.get("usage") or {}
        tokens = {}
        for key in _TOKEN_KEYS:
            tokens[key] = _complete_sum([_token_count(u, key) for u in usages])
        starts = [m.get("start") for m in components]
        ends = [m.get("end") for m in components]
        start = min(starts) if all(t is not None for t in starts) else None
        end = max(ends) if all(t is not None for t in ends) else None
        own.append(
            {
                "session_id": record.session_id,
                "parent_session_id": record.parent_session_id,
                "harness": record.harness,
                "model": usage.get("model") or record.model,
                **tokens,
                "reported_usd": _complete_sum([m.get("reported_usd") for m in components]),
                "billed_usd": _complete_sum([m.get("billed_usd") for m in components]),
                "list_price_usd": _complete_sum(
                    [
                        _list_price(m, record.harness or "unknown", prices) if m else None
                        for m in components
                    ]
                ),
                "extra_cost_usd": sum((record.extra_costs or {}).values())
                + sum(embedded_extras.get(m.get("trajectory_path"), 0) for m in components),
                "tools": _sum_tools([m.get("tools") for m in components]),
                "_embedded_count": len(components) - 1,
                "_session_seconds": _complete_sum(
                    [
                        m["end"] - m["start"]
                        if m.get("end") is not None and m.get("start") is not None
                        else None
                        for m in components
                    ]
                ),
                "_start": start,
                "_end": end,
                "_quota": metrics.get("quota_samples") or [],
                "_covered": bool(metrics),
            }
        )
    allocated = _subscription_costs(own, monthly_usd) if monthly_usd is not None else {}
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in own:
        row["subscription_equivalent_usd"] = allocated.get(row["session_id"])
        root = row["session_id"]
        visited: set[str] = set()
        if roll_up:
            chain: list[str] = []
            while root in by_id and root not in visited:
                parent_id = by_id[root].parent_session_id
                if parent_id is None or parent_id not in by_id:
                    break
                visited.add(root)
                chain.append(root)
                root = parent_id
            if root in visited:
                root = min(chain[chain.index(root) :])  # one canonical row for a corrupt cycle
        groups[root].append(row)
    result = []
    for root, members in groups.items():
        record = by_id[root]
        starts = [r["_start"] for r in members if r["_start"] is not None]
        ends = [r["_end"] for r in members if r["_end"] is not None]
        tools = _sum_tools([r["tools"] for r in members])
        tokens = {key: _complete_sum([r[key] for r in members]) for key in _TOKEN_KEYS}
        observed_children = (len(members) - 1 if roll_up else 0) + sum(
            r["_embedded_count"] for r in members
        )
        missing_children = 0
        if roll_up:
            missing_children = _known_descendants(root, members, by_id) - observed_children
        result.append(
            {
                "session_id": root,
                "parent_session_id": record.parent_session_id,
                "harness": record.harness,
                "model": record.model,
                "member_session_ids": [r["session_id"] for r in members],
                "subagent_count": observed_children,
                "missing_subagent_count": missing_children,
                "metrics_coverage": f"{sum(r['_covered'] for r in members)}/{len(members)}",
                "wall_seconds": max(ends) - min(starts)
                if len(starts) == len(members) and len(ends) == len(members)
                else None,
                "session_seconds": _complete_sum([r["_session_seconds"] for r in members]),
                **tokens,
                **{
                    key: _complete_sum([r[key] for r in members])
                    for key in (
                        "reported_usd",
                        "billed_usd",
                        "list_price_usd",
                        "subscription_equivalent_usd",
                        "extra_cost_usd",
                    )
                },
                "tools": tools,
            }
        )
        if missing_children:
            for key in (
                *_TOKEN_KEYS,
                "reported_usd",
                "billed_usd",
                "list_price_usd",
                "subscription_equivalent_usd",
                "extra_cost_usd",
                "wall_seconds",
                "session_seconds",
                "tools",
            ):
                result[-1][key] = None
    return result
