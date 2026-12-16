"""Editorial provenance persists through edits and queue moves."""

from types import SimpleNamespace

pytest_plugins = ["tests.test_twitter_workflow_drafts"]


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
