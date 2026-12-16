"""Thread follow-ups stay with their reply; fetchers keep tweet media keys."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.test_twitter_workflow_drafts import _set_status_dirs
from tests.test_twitter_workflow_drafts import workflow_module as draft_fixture


@pytest.fixture
def workflow_module():
    yield from cast(Any, draft_fixture).__wrapped__()


def test_thread_follow_up_rides_with_its_reply_not_as_a_standalone_draft(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A follow-up continues its reply, so it is never a separate draft.

    A separate ``type="thread"`` draft has no ``in_reply_to``: it would post as
    a detached standalone tweet (duplicating the main draft's thread) and fail
    the original-only editorial checks by construction.
    """

    @dataclass
    class EvalResult:
        action: str
        relevance: int
        priority: int

    @dataclass
    class Response:
        text: str
        type: str
        thread_needed: bool
        follow_up: str | None

    _set_status_dirs(workflow_module, tmp_path)
    tweet = SimpleNamespace(
        id="4343",
        author_id="7",
        text="A previously evaluated tweet with enough text to pass filtering.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4343",
        attachments={"media_keys": ["3_1"]},
    )
    user = SimpleNamespace(
        id="7", username="someone", public_metrics={"followers_count": 1}
    )
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="999")),
    )
    monkeypatch.setattr(
        workflow_module, "should_evaluate_tweet", lambda *a, **k: (True, "")
    )
    monkeypatch.setattr(workflow_module, "is_reply_restricted", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: True)
    monkeypatch.setattr(
        workflow_module,
        "load_from_cache",
        lambda *a, **k: ({"action": "respond"}, {"text": "Cached reply"}),
    )
    monkeypatch.setattr(
        workflow_module, "load_cached_thread_context", lambda *a, **k: []
    )
    monkeypatch.setattr(
        workflow_module.EvaluationResponse,
        "from_dict",
        lambda *a, **k: EvalResult("respond", 90, 80),
        raising=False,
    )
    monkeypatch.setattr(
        workflow_module.TweetResponse,
        "from_dict",
        lambda *a, **k: Response("Cached reply", "reply", True, "The follow-up."),
        raising=False,
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda *a, **k: False)

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="mentions",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert drafts_generated == 1
    draft_paths = list(workflow_module.NEW_DIR.glob("*.yml"))
    assert len(draft_paths) == 1
    draft = workflow_module.TweetDraft.load(draft_paths[0])
    assert draft.type == "reply"
    assert draft.thread == ["The follow-up."]
    assert draft.context["original_tweet"]["media"] == {"media_keys": ["3_1"]}


def test_draft_fetchers_request_media_attachments(workflow_module: Any) -> None:
    """Without the `attachments` field tweepy leaves media unset on every tweet."""
    for command in (workflow_module.monitor, workflow_module.auto):
        source = inspect.getsource(getattr(command, "callback", command))
        fetches = source.count("tweet_fields=[")
        assert fetches and source.count('"attachments",') == fetches, command
        assert source.count('"entities",') == fetches, command


def test_retargeting_a_scored_draft_invalidates_its_approval(
    workflow_module: Any,
) -> None:
    draft = workflow_module.TweetDraft(text="Reply", type="reply", in_reply_to="1")
    reviewed = draft.approval_digest()
    draft.in_reply_to = "2"
    assert draft.approval_digest() != reviewed

    original = workflow_module.TweetDraft(text="Post")
    reviewed = original.approval_digest()
    original.type, original.quote_tweet_id = "quote", "3"
    assert original.approval_digest() != reviewed
