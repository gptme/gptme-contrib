"""Ordinary wording must not dismiss or retract a finding that still stands."""

import pytest
from gptme_review.core import self_disclaims
from gptme_review.writer import is_rejection


@pytest.mark.parametrize(
    "reply",
    [
        "Good catch, fixing.",
        "Good catch, that was unintentional, fixing.",
        "Right, this does not work as intended. Will fix.",
        "It isn't working as intended, fixing.",
        "I don't disagree, will fix in the next push.",
        "I don’t disagree.",
        "That was not intentional.",
        "This is a real P2 bug, not a false positive. Fixed in abc123.",
    ],
)
def test_agreeing_reply_does_not_dismiss(reply):
    assert not is_rejection(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "This is intentional.",
        "Working as intended.",
        "It does not retry by design.",
        "This endpoint intentionally late-binds the environment.",
        "The recipe keeps the environment as intended.",
        "I disagree: the caller holds the lock.",
        "Not a bug, the input is validated above.",
        "False positive.",
        "Dismissed, wontfix.",
        "Not unintentional; this is by design.",
    ],
)
def test_rejecting_reply_still_dismisses(reply):
    assert is_rejection(reply)


@pytest.mark.parametrize(
    "body",
    [
        "On a full disk callers do not report the failure and the data is lost.",
        "An index built before this change will not report a version mismatch.",
        "The CLI will not report the failed write and exits 0.",
        "The hook is not reporting errors from the child.",
        "The error is caught here; not reporting it hides the data loss.",
        "save() returns early and don't report anything to the caller.",
    ],
)
def test_finding_about_an_unreported_error_is_kept(body):
    assert self_disclaims(body) == ""


@pytest.mark.parametrize(
    "body",
    [
        "I don't see a concrete problem here, so I won't report it.",
        "The guard covers this. I will not report this.",
        "The guard covers this, so won't report.",
        "The caller checks it. Not reporting.",
        "The caller checks it, so I'm not reporting this one.",
        "This is a trade-off, not a regression. I'll not report it.",
        "Not reporting this as a finding.",
    ],
)
def test_reviewer_retraction_is_still_dropped(body):
    assert self_disclaims(body)
