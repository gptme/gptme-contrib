"""Editorial provenance persists through edits and queue moves."""

from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.test_twitter_workflow_drafts import workflow_module as draft_fixture


@pytest.fixture
def workflow_module():
    yield from cast(Any, draft_fixture).__wrapped__()


def test_review_history_survives_edit_and_yaml_roundtrip(workflow_module, tmp_path):
    draft = workflow_module.TweetDraft(
        text="Original claim", context={"media": {"alt_text": "a chart"}}
    )
    draft.record_review(
        SimpleNamespace(
            editorial_decision="rework",
            recommendation="revise",
            reasoning="Missing denominator",
            improvements=["Keep the denominator"],
            criteria_results={
                "accuracy": SimpleNamespace(passed=False, notes="scope shifted")
            },
        )
    )
    draft.text = "Revised claim with denominator"
    path = tmp_path / "draft.yml"
    draft.save(path)
    restored = workflow_module.TweetDraft.load(path)
    assert restored.context["media"]["alt_text"] == "a chart"
    assert restored.review_history[0]["text"] == "Original claim"
    assert restored.review_history[0]["editorial_decision"] == "rework"
    assert restored.review_history[0]["criteria_results"]["accuracy"]["passed"] is False


def test_changing_reply_into_original_invalidates_saved_review(workflow_module):
    # The gate (review(), auto(), _defer_stale_review) compares scored_digest
    # with approval_digest(), so exercise that, not the raw helper.
    draft = workflow_module.TweetDraft(
        text="Agreed, exactly that.", type="reply", in_reply_to="123", quality_score=3
    )
    draft.scored_digest = draft.approval_digest()
    draft.type = "tweet"
    draft.in_reply_to = None
    assert draft.scored_digest != draft.approval_digest()


@pytest.mark.parametrize(
    "change",
    [
        {"type": "quote"},  # same reply target, different publication type
        {"in_reply_to": "456"},  # reply retargeted
        {"quote_tweet_id": "789"},  # reply turned into a quote
    ],
)
def test_each_approval_binding_invalidates_saved_review(workflow_module, change):
    draft = workflow_module.TweetDraft(
        text="Agreed, exactly that.", type="reply", in_reply_to="123", quality_score=3
    )
    draft.scored_digest = draft.approval_digest()
    for key, value in change.items():
        setattr(draft, key, value)
    assert draft.scored_digest != draft.approval_digest()
