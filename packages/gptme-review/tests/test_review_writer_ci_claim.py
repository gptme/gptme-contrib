"""Rule 1b: an "unrelated CI failure" claim is checked against the PR's real checks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def _bound_with(alice_io, **overrides):
    return writer.bind_io(SimpleNamespace(**{**vars(alice_io), **overrides}))


def test_unrelated_ci_claim_reads_checks_through_the_bound_gh_json(alice_io):
    seen: list[list[str]] = []

    def fake_gh_json(cmd):
        seen.append(cmd)
        return [
            {"name": "Test", "state": "FAILURE"},
            {"name": "Lint", "state": "SUCCESS"},
        ]

    w = _bound_with(alice_io, gh_json=fake_gh_json)
    assert (
        w._check_unrelated_ci_claim("unrelated to the version bump", "o/r", 5, []) == []
    )
    assert seen == []  # prose without a CI term is not a claim
    findings = w._check_unrelated_ci_claim(
        "The CI failure is unrelated.", "o/r", 5, ["a"]
    )
    assert seen == [["pr", "checks", "5", "--repo", "o/r", "--json", "name,state"]]
    assert len(findings) == 1 and "`Test`" in findings[0]["body"]


@pytest.mark.parametrize("response", [None, {}, "invalid", [None], [{}]])
def test_unrelated_ci_claim_refuses_unknown_check_state(alice_io, response):
    w = _bound_with(alice_io, gh_json=lambda cmd: response)
    with pytest.raises(writer.ReviewError, match="cannot verify CI checks"):
        w._check_unrelated_ci_claim("The CI failure is unrelated.", "o/r", 5, ["a"])


@pytest.mark.parametrize(
    ("rollup", "readable"),
    [
        ({"statusCheckRollup": []}, True),
        ({"statusCheckRollup": [{"name": "Test", "conclusion": "FAILURE"}]}, False),
        ({"statusCheckRollup": None}, False),
        ({}, False),
        (None, False),
    ],
)
def test_unrelated_ci_claim_on_a_pr_without_any_checks(alice_io, rollup, readable):
    # `gh pr checks` exits 1 when a PR has no checks yet, which reads as None.
    w = _bound_with(
        alice_io, gh_json=lambda cmd: None if cmd[1] == "checks" else rollup
    )
    if readable:
        assert w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"]) == []
    else:
        with pytest.raises(writer.ReviewError, match="cannot verify CI checks"):
            w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"])


@pytest.mark.parametrize("response", [[], [{"name": "Test", "state": "SUCCESS"}]])
def test_unrelated_ci_claim_accepts_known_nonfailing_checks(alice_io, response):
    w = _bound_with(alice_io, gh_json=lambda cmd: response)
    assert w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"]) == []


@pytest.mark.parametrize(
    "state", ["PENDING", "IN_PROGRESS", "QUEUED", "NEUTRAL", "SKIPPED", "STALE"]
)
def test_unrelated_ci_claim_pending_or_neutral_checks_are_not_failures(alice_io, state):
    w = _bound_with(alice_io, gh_json=lambda cmd: [{"name": "Test", "state": state}])
    assert w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"]) == []


@pytest.mark.parametrize("state", ["ACTION_REQUIRED", "STARTUP_FAILURE"])
def test_unrelated_ci_claim_counts_action_required_and_startup_failure(alice_io, state):
    w = _bound_with(alice_io, gh_json=lambda cmd: [{"name": "Test", "state": state}])
    findings = w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"])
    assert len(findings) == 1 and "`Test`" in findings[0]["body"]


def test_unrelated_ci_claim_refuses_an_unrecognised_state(alice_io):
    w = _bound_with(
        alice_io, gh_json=lambda cmd: [{"name": "Test", "state": "SOMETHING_NEW"}]
    )
    with pytest.raises(writer.ReviewError, match="unknown check state.*SOMETHING_NEW"):
        w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"])


@pytest.mark.parametrize("unknown_state", ["SOMETHING_NEW", "COMPLETED"])
def test_unrelated_ci_claim_known_failure_survives_unknown_peer(
    alice_io, unknown_state
):
    w = _bound_with(
        alice_io,
        gh_json=lambda cmd: [
            {"name": "Test", "state": "FAILURE"},
            {"name": "Other", "state": unknown_state},
        ],
    )
    findings = w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"])
    assert len(findings) == 1
    assert "1 check(s)" in findings[0]["body"]
    assert "`Test`" in findings[0]["body"]
    # The unknown state is not counted as a failing check, but it must not be
    # silently dropped either — the finding names it as unclassifiable.
    assert "Unrecognised check state(s)" in findings[0]["body"]
    assert unknown_state in findings[0]["body"]


@pytest.mark.parametrize("state", ["", None])
def test_unrelated_ci_claim_missing_state_is_unverifiable(alice_io, state):
    w = _bound_with(alice_io, gh_json=lambda cmd: [{"name": "Test", "state": state}])
    with pytest.raises(writer.ReviewError, match="cannot verify CI checks"):
        w._check_unrelated_ci_claim("Flaky test.", "o/r", 5, ["a"])
