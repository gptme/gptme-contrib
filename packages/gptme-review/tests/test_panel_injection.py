"""Host-provided panel execution stays local to the requesting call."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import MappingProxyType

import pytest
from gptme_review import panel
from gptme_review.core import ReviewDeadline, ReviewDeadlineExceeded, ReviewError

FIRST = panel.PanelReviewer(
    "host:first", "first", "host", "first", "host", "first", "pool"
)
SECOND = panel.PanelReviewer(
    "host:second", "second", "host", "second", "host", "second", "pool"
)
PRICES = {"host": {"first": (2.0, 10.0), "second": (2.0, 10.0)}}


def review_text():
    return json.dumps({"summary": "Reviewed.", "files": [], "findings": []})


def finding():
    return {
        "body": "`load()` returns None for an empty file, crashing the caller.",
        "file": "src/load.py",
        "line": 10,
        "quote": "value = load()",
        "severity": "P1",
        "class": "bug",
        "security": False,
        "verification": "",
        "suggestion": "",
    }


@pytest.fixture(autouse=True)
def no_live_transports(monkeypatch):
    # A missing injection must fail locally, never launch a subscription CLI.
    monkeypatch.setattr(panel, "TRANSPORTS", {})


def test_transport_mapping_is_call_local_and_default_remains_dynamic(monkeypatch):
    calls = []

    def custom(reviewer, prompt, timeout):
        calls.append((reviewer, prompt, timeout))
        return review_text(), {"input_tokens": 1000, "output_tokens": 100}, None

    def fallback(reviewer, prompt, timeout):
        return review_text(), {}, 0.25

    defaults = {"host": fallback}
    monkeypatch.setattr(panel, "TRANSPORTS", defaults)
    supplied = MappingProxyType({"host": custom})
    result = panel.run_reviewer(
        FIRST, "PROMPT", timeout=7, prices=PRICES, transports=supplied
    )
    assert result.ok
    assert calls == [(FIRST, "PROMPT", 7)]
    assert result.list_price_usd == pytest.approx(0.003)
    assert panel.TRANSPORTS is defaults
    assert dict(supplied) == {"host": custom}
    assert panel.run_reviewer(FIRST, "second").list_price_usd == 0.25
    monkeypatch.setattr(panel, "TRANSPORTS", {"host": custom})
    assert panel.run_reviewer(
        FIRST, "third", prices=PRICES
    ).list_price_usd == pytest.approx(0.003)


def test_empty_transport_mapping_does_not_fall_back(monkeypatch):
    called = []

    def fallback(*args):
        called.append(args)
        return review_text(), {}, None

    monkeypatch.setattr(panel, "TRANSPORTS", {"host": fallback})
    result = panel.run_reviewer(FIRST, "PROMPT", transports={})
    assert not result.ok
    assert "host" in result.error
    assert not called


def test_injected_transport_failure_is_a_reviewer_result():
    def unavailable(*args):
        raise ReviewError("host policy refused this request")

    result = panel.run_reviewer(FIRST, "PROMPT", transports={"host": unavailable})
    assert not result.ok
    assert result.reviewer is FIRST
    assert "host policy refused" in result.error
    assert result.row()["outcome"] == "failed"


NO_FINDINGS_KEY = json.dumps({"summary": "Reviewed.", "files": []})


def scripted(answers, *, seconds=0.0, monkeypatch=None):
    """A transport that plays *answers* in order, each taking *seconds*."""
    calls = []
    clock = [100.0]
    if monkeypatch is not None:
        monkeypatch.setattr(panel.time, "monotonic", lambda: clock[0])

    def transport(reviewer, prompt, timeout):
        calls.append(timeout)
        clock[0] += seconds
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer, {"input_tokens": 1000, "output_tokens": 100}, None

    return {"host": transport}, calls


def test_answer_without_findings_is_asked_for_once_more(monkeypatch):
    good = json.dumps({"summary": "S.", "files": [], "findings": [finding()]})
    transports, calls = scripted(
        [NO_FINDINGS_KEY, good], seconds=40, monkeypatch=monkeypatch
    )
    result = panel.run_reviewer(
        FIRST, "P", timeout=100, prices=PRICES, transports=transports
    )
    assert result.ok and len(result.findings) == 1
    assert calls == [100, 60]  # the second call only gets the time that is left
    row = result.row()
    assert row["attempts"] == 2
    assert row["tokens"] == {"input_tokens": 2000, "output_tokens": 200}
    assert row["list_price_usd"] == pytest.approx(0.006)


def test_two_unreadable_answers_fail_and_are_still_counted():
    transports, calls = scripted([NO_FINDINGS_KEY, NO_FINDINGS_KEY])
    result = panel.run_reviewer(FIRST, "P", prices=PRICES, transports=transports)
    assert not result.ok and "unparseable" in result.error
    assert len(calls) == 2
    assert result.row()["tokens"]["input_tokens"] == 2000
    assert result.list_price_usd == pytest.approx(0.006)


def test_no_second_try_without_time_for_it(monkeypatch):
    transports, calls = scripted(
        [NO_FINDINGS_KEY, review_text()], seconds=60, monkeypatch=monkeypatch
    )
    result = panel.run_reviewer(FIRST, "P", timeout=100, transports=transports)
    assert not result.ok and "unparseable" in result.error
    assert calls == [100]


def test_transport_failure_is_not_retried():
    transports, calls = scripted([ReviewError("504"), review_text()])
    result = panel.run_reviewer(FIRST, "P", transports=transports)
    assert not result.ok and len(calls) == 1
    assert result.list_price_usd is None


def test_unknown_token_counts_do_not_lose_the_review():
    """copilot reports None when its checkpoint has no token details."""

    def transport(reviewer, prompt, timeout):
        return review_text(), {"input_tokens": None, "output_tokens": 100}, None

    result = panel.run_reviewer(FIRST, "P", transports={"host": transport})
    assert result.ok, result.error
    assert result.tokens == {"input_tokens": None, "output_tokens": 100}


@pytest.mark.parametrize("counts", [(None, 30000), (30000, None)])
def test_a_count_unknown_in_one_call_stays_unknown(counts):
    answers = iter(zip([NO_FINDINGS_KEY, review_text()], counts, strict=True))

    def transport(reviewer, prompt, timeout):
        text, count = next(answers)
        return text, {"input_tokens": count}, None

    result = panel.run_reviewer(FIRST, "P", transports={"host": transport})
    assert result.ok and result.tokens == {"input_tokens": None}


@pytest.mark.parametrize(
    ("second", "reported"),
    [
        ("host timed out after 60s", "no second answer in the time left"),
        ("host HTTP 429 usage limit", "HTTP 429 usage limit"),
    ],
)
def test_failed_second_call_reports_both_faults(second, reported):
    """Quota errors stay visible; timeout text would trip the breaker."""
    transports, calls = scripted([NO_FINDINGS_KEY, ReviewError(second)])
    result = panel.run_reviewer(FIRST, "P", prices=PRICES, transports=transports)
    assert not result.ok and len(calls) == 2
    row = result.row()
    assert reported in row["error"] and "unparseable" in row["error"]
    assert "timed out" not in row["error"]
    assert row["attempts"] == 2
    assert row["tokens"]["input_tokens"] == 1000
    assert row["list_price_usd"] == pytest.approx(0.003)


def test_runner_forwards_inputs_and_preserves_consensus_accounting(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        raise AssertionError("custom runner must bypass the global runner")

    monkeypatch.setattr(panel, "run_reviewer", forbidden)

    def runner(reviewer, prompt, *, timeout, prices):
        calls.append((reviewer, prompt, timeout, prices))
        return panel.ReviewerResult(
            reviewer,
            True,
            findings=[finding()],
            tokens={"input_tokens": 1000, "output_tokens": 100},
            list_price_usd=0.003,
        )

    findings, usage = panel.panel_review(
        "PROMPT",
        [FIRST, SECOND],
        timeout=7,
        prices=PRICES,
        min_agreement=2,
        runner=runner,
    )
    assert {call[0].key for call in calls} == {FIRST.key, SECOND.key}
    assert all(
        call[1] == "PROMPT" and call[2] == 7 and call[3] is PRICES for call in calls
    )
    assert len(findings) == 1
    assert findings[0]["agreement"] == 2
    assert set(findings[0]["panel_models"]) == {FIRST.key, SECOND.key}
    assert usage["consensus_passes"] == usage["consensus_min_agreement"] == 2
    assert usage["completion_tokens"] == 200
    assert usage["panel"]["list_price_usd"] == pytest.approx(0.006)
    assert panel.run_reviewer is forbidden


def test_default_runner_is_resolved_at_call_time_after_custom_call(monkeypatch):
    calls = []

    def custom(reviewer, prompt, **kwargs):
        calls.append("custom")
        return panel.ReviewerResult(reviewer, True, list_price_usd=0.1)

    def first_default(reviewer, prompt, **kwargs):
        calls.append("first default")
        return panel.ReviewerResult(reviewer, True, list_price_usd=0.2)

    def second_default(reviewer, prompt, **kwargs):
        calls.append("second default")
        return panel.ReviewerResult(reviewer, True, list_price_usd=0.3)

    monkeypatch.setattr(panel, "run_reviewer", first_default)
    panel.panel_review("PROMPT", [FIRST], runner=custom)
    _, usage = panel.panel_review("PROMPT", [FIRST])
    assert usage["panel"]["list_price_usd"] == 0.2
    monkeypatch.setattr(panel, "run_reviewer", second_default)
    _, usage = panel.panel_review("PROMPT", [FIRST])
    assert usage["panel"]["list_price_usd"] == 0.3
    assert calls == ["custom", "first default", "second default"]


def test_custom_runner_receives_shared_deadline_cap():
    seen = []

    def runner(reviewer, prompt, *, timeout, prices):
        seen.append(timeout)
        return panel.ReviewerResult(reviewer, True)

    panel.panel_review(
        "PROMPT", [FIRST], timeout=420, deadline=ReviewDeadline(2), runner=runner
    )
    assert len(seen) == 1
    assert 0 < seen[0] <= 2


def test_custom_runner_failure_keeps_degraded_panel_accounting():
    def runner(reviewer, prompt, **kwargs):
        if reviewer is SECOND:
            return panel.ReviewerResult(reviewer, False, error="host policy refused")
        return panel.ReviewerResult(reviewer, True, findings=[finding()])

    findings, usage = panel.panel_review(
        "PROMPT", [FIRST, SECOND], min_agreement=2, runner=runner
    )
    assert len(findings) == 1
    assert usage["consensus_requested_passes"] == 2
    assert usage["consensus_passes"] == usage["consensus_min_agreement"] == 1
    assert usage["panel"]["reviewers"][1]["outcome"] == "failed"
    assert "host policy refused" in usage["pass_failures"][0]

    with pytest.raises(
        panel.PanelReviewError, match="all subscription panel reviewers failed"
    ) as exc:
        panel.panel_review("PROMPT", [SECOND], runner=runner)
    assert exc.value.reviewer_rows[0]["error"] == "host policy refused"


@pytest.mark.parametrize("healthy", ["absent", "clean", "finding"])
def test_raising_runner_records_failure_not_deadline_abandonment(monkeypatch, healthy):
    now = [100.0]
    monkeypatch.setattr(panel.time, "monotonic", lambda: now[0])
    thread_errors: list[object] = []
    monkeypatch.setattr(panel.threading, "excepthook", thread_errors.append)

    def runner(reviewer, prompt, *, timeout, prices):
        if reviewer is SECOND:
            now[0] += 0.25
            raise RuntimeError("host bug")
        return panel.ReviewerResult(
            reviewer, True, findings=[finding()] if healthy == "finding" else []
        )

    reviewers = [SECOND] if healthy == "absent" else [FIRST, SECOND]
    if healthy == "finding":
        findings, usage = panel.panel_review(
            "PROMPT", reviewers, timeout=7, min_agreement=2, runner=runner
        )
        assert len(findings) == 1
        assert usage["consensus_requested_passes"] == 2
        assert usage["consensus_passes"] == usage["consensus_min_agreement"] == 1
        assert usage["pass_failures"] == [
            "host:second: runner raised RuntimeError: host bug"
        ]
        rows = usage["panel"]["reviewers"]
    else:
        message = "all subscription" if healthy == "absent" else "degraded panel"
        with pytest.raises(panel.PanelReviewError, match=message) as exc:
            panel.panel_review("PROMPT", reviewers, timeout=7, runner=runner)
        rows = exc.value.reviewer_rows

    failed = rows[-1]
    assert failed["key"] == SECOND.key
    assert failed["outcome"] == "failed"
    assert failed["error"] == "runner raised RuntimeError: host bug"
    assert failed["wall_s"] == 0.25
    assert failed["tokens"] == {}
    assert failed["list_price_usd"] is None
    assert not thread_errors


def test_overlapping_hosts_keep_their_runner_and_transport_routes():
    entered = Barrier(2)
    original_runner = panel.run_reviewer
    original_transports = panel.TRANSPORTS

    def review_for_host(host, cost):
        def transport(reviewer, prompt, timeout):
            entered.wait(timeout=2)
            assert prompt == host
            return review_text(), {"output_tokens": len(host)}, cost

        transports = MappingProxyType({"host": transport})

        def runner(reviewer, prompt, *, timeout, prices):
            return panel.run_reviewer(
                reviewer, prompt, timeout=timeout, prices=prices, transports=transports
            )

        return panel.panel_review(host, [FIRST], runner=runner, prices=PRICES)

    with ThreadPoolExecutor(max_workers=2) as pool:
        bob = pool.submit(review_for_host, "bob", 0.1)
        alice = pool.submit(review_for_host, "alice", 0.2)
        _, bob_usage = bob.result(timeout=5)
        _, alice_usage = alice.result(timeout=5)

    assert bob_usage["panel"]["list_price_usd"] == 0.1
    assert alice_usage["panel"]["list_price_usd"] == 0.2
    assert bob_usage["completion_tokens"] == 3
    assert alice_usage["completion_tokens"] == 5
    assert panel.run_reviewer is original_runner
    assert panel.TRANSPORTS is original_transports
    assert panel.TRANSPORTS == {}


def test_expired_deadline_does_not_invoke_custom_runner():
    called = []
    now = [0.0]
    deadline = ReviewDeadline(1, clock=lambda: now[0])
    now[0] = 2.0

    def runner(reviewer, prompt, **kwargs):
        called.append(reviewer)
        return panel.ReviewerResult(reviewer, True)

    with pytest.raises(ReviewDeadlineExceeded):
        panel.panel_review("PROMPT", [FIRST], runner=runner, deadline=deadline)
    assert not called
