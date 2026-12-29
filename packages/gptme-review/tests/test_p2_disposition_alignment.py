"""Reviewer and sweep agree with the deployed disposition-based merge gate."""

import pytest
from gptme_review import core, sweep, writer


@pytest.mark.parametrize("severity", ["P0", "P1", "P2", "P3"])
def test_verdict_names_the_actual_open_severity(severity):
    row = {"fp": "finding", "severity": severity}
    assert core.disposition_verdict([row]) == f"Not safe to merge — 1 {severity} open"


@pytest.mark.parametrize(
    "disposition",
    [{"reason": "fixed", "sha": "abcdef1"}, {"reason": "accepted tradeoff"}],
)
def test_disposed_p2_is_reported_as_disposed(disposition):
    verdict = core.disposition_verdict([{"severity": "P2", "disposition": disposition}])
    assert verdict.startswith("Safe to merge — 1 P2 disposed")


@pytest.mark.parametrize("non_blocking", [False, True])
def test_writer_projects_p2_demotion_without_exempting_p1(non_blocking):
    for severity in ("P1", "P2"):
        finding = {"fp": "finding", "severity": severity, "non_blocking": non_blocking}
        rows = writer.build_disposition_rows([], {}, [finding])
        assert rows[0]["blocking"] is (severity == "P1" or not non_blocking)
        verdict = core.disposition_verdict(rows)
        assert verdict.startswith("Not safe" if rows[0]["blocking"] else "Safe")


@pytest.mark.parametrize("severity", ["P1", "P2"])
@pytest.mark.parametrize("non_blocking", [False, True])
def test_sweep_requires_p2_disposition_but_keeps_explicit_demotion(
    severity, non_blocking
):
    marker: dict = {
        "findings": [
            {"fp": "finding", "severity": severity, "non_blocking": non_blocking}
        ],
        "dispositions": {},
    }
    assert sweep.marker_findings_non_blocking(marker) is (
        severity == "P2" and non_blocking
    )
    marker["dispositions"] = {"finding": {"reason": "accepted-tradeoff"}}
    assert sweep.marker_findings_non_blocking(marker)


def test_review_result_p2_blocks_without_changing_score(monkeypatch):
    finding = {"file": "a.py", "severity": "P2", "class": "bug", "body": "Bad counter"}
    monkeypatch.setattr(core, "fanout_llm_review", lambda **kw: ([finding], {}))
    monkeypatch.setattr(core, "repo_is_sensitive", lambda repo: False)
    monkeypatch.setattr(core, "select_aspects", lambda *args, **kwargs: ["general"])
    monkeypatch.setattr(core, "DEFAULT_MODEL", "openrouter/test-model")
    target = core.ReviewTarget(
        repo="o/r",
        number=1,
        title="Fix counter",
        body="",
        diff="+counter = 2",
        file_contents={"a.py": "counter = 2\n"},
    )
    config = core.ReviewConfig(passes=2, min_agreement=1, until_dry=False, route=None)
    result = core.review(target, config, api_key="test-key")
    assert result.score == 4
    assert result.blocking
    assert result.shortfalls[0]["severity"] == "P2"


def test_prompt_describes_p2_disposition_cost():
    prompt = core.build_review_prompt(
        owner="o", repo="r", pr_number=1, pr_title="Fix", pr_body="", diff="+value = 2"
    )
    assert "P2 does not block the merge gate" not in prompt
    assert "P2 requires a fix or a reasoned disposition" in prompt
