from __future__ import annotations

import importlib.util
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# Share the stubbed workflow module with the drafts tests; tests/ is not a package.
_spec = importlib.util.spec_from_file_location(
    "twitter_drafts_helpers_cache",
    Path(__file__).with_name("test_twitter_workflow_drafts.py"),
)
assert _spec and _spec.loader
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
_set_status_dirs = _helpers._set_status_dirs
workflow_module = _helpers.workflow_module


def test_standalone_tweet_cache_keeps_tweet_text_and_author(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tweet with no conversation has no thread_context, so the cache record
    must carry the tweet itself; otherwise its text and author are lost."""

    @dataclass
    class EvalResult:
        action: str
        relevance: float
        priority: int

    _set_status_dirs(workflow_module, tmp_path)
    tweet = SimpleNamespace(
        id=4242,
        author_id="7",
        text="A standalone post about agents in production, long enough to pass.",
        created_at=datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc),
        public_metrics={},
        conversation_id=None,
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
    monkeypatch.setattr(workflow_module, "is_reply_restricted", lambda *a, **k: True)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)
    monkeypatch.setattr(
        workflow_module,
        "process_tweet",
        lambda *a, **k: (EvalResult("respond", 0.75, 2), None),
    )

    workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="home timeline",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    cached = json.loads((workflow_module.CACHE_DIR / "4242.json").read_text())
    assert cached["thread_context"] is None
    assert cached["tweet"] == {
        "id": 4242,
        "text": tweet.text,
        "author": "someone",
        "created_at": "2026-12-20T09:00:00+00:00",
    }
