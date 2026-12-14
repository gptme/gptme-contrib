"""Labelled synthetic intent/observation cases; no model or personal data."""

from datetime import date, timedelta

import pytest

from gptme_activity_summary.aw_data import AWActivity, CategoryUsage
from gptme_activity_summary.drift import Intent, detect_drift, load_intents

TODAY = date(2026, 12, 7)


def intent(**changes):
    fields = dict(
        id="ship",
        statement="Ship the release",
        category=("Work", "Release"),
        declared_on=date(2026, 12, 1),
        through=date(2026, 12, 10),
        min_share=0.5,
    )
    fields.update(changes)
    return Intent(**fields)


def timeline(shares, *, unknown=0, total=14400, **changes):
    days = []
    for i, share in enumerate(shares):
        day = TODAY - timedelta(days=len(shares) - i)
        fields = dict(
            start_date=day,
            end_date=day,
            available=True,
            hostname="synthetic",
            afk_filtered=True,
            total_active_seconds=total,
            category_source="saved classes",
            known_categories=[("Work", "Release", "Build"), ("Work", "Maintenance"), ("code",)],
            categories=[
                CategoryUsage(["Work", "Release", "Build"], share * total),
                CategoryUsage(["Work", "Maintenance"], (1 - share - unknown) * total),
                CategoryUsage(["Uncategorized"], unknown * total),
            ],
        )
        fields.update(changes)
        days.append(AWActivity(**fields))
    return days


@pytest.mark.parametrize(
    ("label", "shares", "target", "expected"),
    [
        ("fire-absent", [0, 0, 0], 0.5, "findings"),
        ("fire-descendant-shortfall", [0.1, 0.2, 0.1], 0.5, "findings"),
        ("fire-small-target", [0.05, 0.1, 0.05], 0.2, "findings"),
        ("silent-target-met", [0.7, 0.6, 0.8], 0.5, "silent"),
        ("silent-exact-target", [0.5, 0.5, 0.5], 0.5, "silent"),
        ("silent-one-off-day", [0.1, 0.7, 0.6], 0.5, "silent"),
    ],
)
def test_labelled_timelines(label, shares, target, expected):
    report = detect_drift([intent(min_share=target)], timeline(shares), today=TODAY)
    assert report.status == expected, label
    if expected == "findings":
        finding = report.findings[0]
        assert finding.intent_id == "ship"
        assert finding.question.endswith("?")
        assert "re-plan" in finding.question
        assert len(finding.evidence) == 3
        assert finding.evidence[0].day == date(2026, 12, 4)
        assert finding.evidence[0].total_seconds == 14400
        assert finding.evidence[0].matched_seconds == shares[0] * 14400


@pytest.mark.parametrize(
    "changes",
    [
        dict(available=False),
        dict(afk_filtered=False),
        dict(hostname=None),
        dict(categories=[]),
        dict(category_source=None),
    ],
)
def test_abstain_on_missing_coverage(changes):
    report = detect_drift([intent()], timeline([0, 0, 0], **changes), today=TODAY)
    assert report.status == "abstained"
    assert not report.findings
    assert report.abstentions


@pytest.mark.parametrize("unknown,total", [(0.8, 14400), (0, 120)])
def test_abstain_on_sparse_or_unclassified_data(unknown, total):
    assert (
        detect_drift(
            [intent()], timeline([0, 0, 0], unknown=unknown, total=total), today=TODAY
        ).status
        == "abstained"
    )


def test_stale_future_missing_duplicate_mixed_host_and_range_data_abstain():
    original = timeline([0, 0, 0])
    cases = [
        (original, TODAY + timedelta(days=7)),
        (original, TODAY - timedelta(days=1)),
        ([original[0], original[2]], TODAY),
        ([*original, original[0]], TODAY),
        ([original[0], *timeline([0, 0], hostname="other")], TODAY),
        (timeline([0, 0, 0], end_date=TODAY), TODAY),
    ]
    for days, today in cases:
        assert detect_drift([intent()], days, today=today).status == "abstained"


def test_intent_never_applies_before_declaration_or_after_horizon():
    assert (
        detect_drift([intent(declared_on=TODAY)], timeline([0, 0, 0]), today=TODAY).status
        == "silent"
    )
    assert (
        detect_drift([intent(through=date(2026, 12, 3))], timeline([0, 0, 0]), today=TODAY).status
        == "silent"
    )
    assert (
        detect_drift(
            [intent(declared_on=date(2026, 12, 5))], timeline([0, 0, 0]), today=TODAY
        ).status
        == "abstained"
    )


def test_findings_are_bounded_and_stable():
    intents = [intent(id=str(i)) for i in range(5)]
    report = detect_drift(intents, timeline([0, 0, 0]), today=TODAY)
    assert [f.intent_id for f in report.findings] == ["0", "1"]
    with pytest.raises(ValueError):
        detect_drift(intents, timeline([0, 0, 0]), today=TODAY, limit=4)


@pytest.mark.parametrize("duration", [-1, float("nan"), float("inf")])
def test_invalid_category_durations_abstain(duration):
    days = timeline([0, 0, 0])
    days[1].categories[1].duration = duration
    assert detect_drift([intent()], days, today=TODAY).status == "abstained"


def test_agent_time_is_explicit_and_never_treated_as_human_active_time():
    days = timeline([0, 0, 0], afk_filtered=False, time_basis="agent-session")
    for day in days:
        day.categories = [CategoryUsage(["maintenance"], 14400)]
    agent_intent = intent(category=("code",))
    report = detect_drift([agent_intent], days, today=TODAY)
    assert report.status == "findings"
    assert report.findings[0].time_basis == "agent-session"
    days[0].time_basis = "window"
    assert detect_drift([agent_intent], days, today=TODAY).status == "abstained"


def test_category_paths_match_components_not_string_prefixes():
    report = detect_drift([intent(category=("Work", "Re"))], timeline([0.9, 0.9, 0.9]), today=TODAY)
    assert report.status == "abstained"
    assert "unknown category" in report.abstentions[0]


LEDGER = """version: 1
intents:
  - id: ship
    statement: Ship the release
    category: [Work, Release]
    declared_on: 2026-12-01
    through: 2026-12-10
    min_share: 0.5
"""


def test_load_intent_ledger(tmp_path):
    path = tmp_path / "intent.yaml"
    path.write_text(LEDGER)
    assert load_intents(path) == [intent()]


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        "version: 2\nintents: []",
        LEDGER.replace("0.5", ".nan"),
        LEDGER.replace("0.5", "true"),
        LEDGER.replace("0.5", "2"),
        LEDGER.replace("[Work, Release]", "Work"),
        LEDGER.replace("2026-12-10", "2026-11-01"),
        LEDGER.replace("id: ship", "id: ''"),
        LEDGER.replace("min_share:", "typo:"),
        LEDGER + LEDGER.split("intents:\n")[1],
    ],
)
def test_reject_invalid_ledger(tmp_path, text):
    path = tmp_path / "intent.yaml"
    path.write_text(text)
    with pytest.raises(ValueError):
        load_intents(path)


def test_optional_browser_coverage_does_not_gate_category_drift():
    report = detect_drift(
        [intent()],
        timeline([0, 0, 0], warnings=["No browser source for host synthetic"]),
        today=TODAY,
    )
    assert report.status == "findings"


@pytest.mark.parametrize(
    "changes",
    [
        dict(category_source="aw-client defaults (category settings unreachable)"),
        dict(warnings=["1 category rule(s) skipped"]),
    ],
)
def test_abstain_on_lost_category_rules(changes):
    assert (
        detect_drift([intent()], timeline([0, 0, 0], **changes), today=TODAY).status == "abstained"
    )


@pytest.mark.parametrize(
    "text",
    [
        LEDGER + "intents: []\n",
        LEDGER.replace("min_share: 0.5", "min_share: 0.5\n    min_share: 0.1"),
    ],
)
def test_duplicate_yaml_keys_cannot_erase_or_change_an_intention(tmp_path, text):
    path = tmp_path / "duplicate.yaml"
    path.write_text(text)
    with pytest.raises(ValueError, match="Duplicate YAML key"):
        load_intents(path)


def test_coverage_before_declaration_cannot_hide_a_later_shortfall():
    days = timeline([0] * 7)
    days[0].available = False
    days[0].hostname = None
    days[0].time_basis = "agent-session"
    recent = intent(declared_on=date(2026, 12, 3))
    report = detect_drift([recent], days, today=TODAY)
    assert report.status == "findings"
    assert len(report.findings[0].evidence) == 3
    assert report.findings[0].hostname == "synthetic"
    assert report.findings[0].time_basis == "window"


def test_category_word_in_hostname_is_not_a_lost_category_rule():
    days = timeline(
        [0, 0, 0],
        hostname="category-laptop",
        warnings=["No browser source for host 'category-laptop'."],
    )
    assert detect_drift([intent()], days, today=TODAY).status == "findings"


def test_hierarchical_intent_cannot_judge_flat_agent_categories():
    days = timeline([0, 0, 0], afk_filtered=False, time_basis="agent-session")
    for day in days:
        day.categories = [CategoryUsage(["maintenance"], 14400)]
    report = detect_drift([intent()], days, today=TODAY)
    assert report.status == "abstained"
    assert "single-component" in report.abstentions[0]


def test_declaration_day_is_not_one_of_the_three_days():
    """README: three complete days *after* declaration; the declaration day is partial."""
    days = timeline([0, 0, 0])  # 2026-12-04 .. 2026-12-06
    declared_first_day = intent(declared_on=days[0].start_date)
    assert detect_drift([declared_first_day], days, today=TODAY).status == "abstained"
    declared_day_before = intent(declared_on=days[0].start_date - timedelta(days=1))
    report = detect_drift([declared_day_before], days, today=TODAY)
    assert report.status == "findings"
    assert [e.day for e in report.findings[0].evidence] == [d.start_date for d in days]


def test_unknown_intent_category_abstains_instead_of_reporting_zero_time():
    report = detect_drift([intent(category=("never-emitted",))], timeline([0, 0, 0]), today=TODAY)
    assert report.status == "abstained"
    assert not report.findings
    assert "unknown category" in report.abstentions[0]


def test_known_category_with_zero_time_is_still_a_shortfall():
    days = timeline([0, 0, 0])
    for day in days:
        day.categories = [CategoryUsage(["Work", "Maintenance"], 14400)]
        day.known_categories = [("Work", "Release"), ("Work", "Maintenance")]
    report = detect_drift([intent()], days, today=TODAY)
    assert report.status == "findings"
    assert all(e.matched_seconds == 0 for e in report.findings[0].evidence)


@pytest.mark.parametrize("time_basis", ["window", "agent-session"])
def test_unloaded_vocabulary_is_not_an_unknown_intent_category(time_basis):
    days = timeline([0, 0, 0], known_categories=None, time_basis=time_basis)
    target = intent(category=("code",)) if time_basis == "agent-session" else intent()
    report = detect_drift([target], days, today=TODAY)
    assert report.status == "abstained"
    assert not report.findings
    assert report.abstentions == ["ship: source category vocabulary is unavailable"]


def test_loaded_empty_vocabulary_still_reports_unknown_category():
    report = detect_drift([intent()], timeline([0, 0, 0], known_categories=[]), today=TODAY)
    assert report.status == "abstained"
    assert report.abstentions == ["ship: unknown category in source vocabulary"]


def test_one_loaded_vocabulary_can_certify_a_zero_time_category():
    days = timeline([0, 0, 0], known_categories=None)
    days[-1].known_categories = [("Work", "Release")]
    report = detect_drift([intent()], days, today=TODAY)
    assert report.status == "findings"
    assert all(e.matched_seconds == 0 for e in report.findings[0].evidence)
