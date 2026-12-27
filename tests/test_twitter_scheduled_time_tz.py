"""Timezone-aware ``scheduled_time`` handling in ``workflow.post()`` and ``workflow.auto()``."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# Reuse the stubbed-module loader + fixture from the workflow draft tests
# (tests/ is not a package, so load it by path).
_spec = importlib.util.spec_from_file_location(
    "test_twitter_workflow_drafts",
    Path(__file__).resolve().parent / "test_twitter_workflow_drafts.py",
)
assert _spec and _spec.loader
_drafts = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("test_twitter_workflow_drafts", _drafts)
_spec.loader.exec_module(_drafts)
workflow_module = _drafts.workflow_module  # fixture
_set_status_dirs = _drafts._set_status_dirs


def test_post_skips_future_aware_scheduled_time_without_type_error(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "future-aware.yml"
    future_utc = datetime.now(timezone.utc) + timedelta(hours=1)
    workflow_module.TweetDraft(
        text="scheduled future tweet",
        scheduled_time=future_utc,
    ).save(approved_path)

    posted: list[str] = []

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            posted.append(kwargs["text"])
            return SimpleNamespace(data={"id": "1"})

    monkeypatch.setattr(
        workflow_module, "load_twitter_client", lambda *a, **k: PostingClient()
    )
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])
    monkeypatch.setattr(workflow_module, "_validate_draft_length", lambda draft: [])

    workflow_module.post(
        dry_run=False,
        yes=True,
        draft_id=None,
        max_posts=1,
        skip_url_check=False,
    )

    assert posted == []
    assert approved_path.exists()


def test_post_publishes_past_aware_scheduled_time_without_type_error(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "past-aware.yml"
    past_utc = datetime.now(timezone.utc) - timedelta(hours=1)
    workflow_module.TweetDraft(
        text="scheduled past tweet",
        scheduled_time=past_utc,
    ).save(approved_path)

    posted: list[str] = []

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            posted.append(kwargs["text"])
            return SimpleNamespace(data={"id": "42"})

    monkeypatch.setattr(
        workflow_module, "load_twitter_client", lambda *a, **k: PostingClient()
    )
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])
    monkeypatch.setattr(workflow_module, "_validate_draft_length", lambda draft: [])

    workflow_module.post(
        dry_run=False,
        yes=True,
        draft_id=None,
        max_posts=1,
        skip_url_check=False,
    )

    assert posted == ["scheduled past tweet"]
    assert not approved_path.exists()
    assert (workflow_module.POSTED_DIR / approved_path.name).exists()


def test_auto_skips_future_aware_scheduled_time_without_type_error(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "auto-future-aware.yml"
    future_utc = datetime.now(timezone.utc) + timedelta(hours=1)
    workflow_module.TweetDraft(
        text="auto scheduled future tweet",
        scheduled_time=future_utc,
    ).save(approved_path)

    posted: list[str] = []

    class PostingClient:
        def get_home_timeline(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(data=None)

        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            posted.append(kwargs["text"])
            return SimpleNamespace(data={"id": "1"})

    client = PostingClient()
    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda *a, **k: client)
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])

    workflow_module.auto(
        list_id=None,
        auto_approve=False,
        post_approved=True,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert posted == []
    assert approved_path.exists()


def test_auto_publishes_past_aware_scheduled_time_without_type_error(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "auto-past-aware.yml"
    past_utc = datetime.now(timezone.utc) - timedelta(hours=1)
    workflow_module.TweetDraft(
        text="auto scheduled past tweet",
        scheduled_time=past_utc,
    ).save(approved_path)

    posted: list[str] = []

    class PostingClient:
        def get_home_timeline(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(data=None)

        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            posted.append(kwargs["text"])
            return SimpleNamespace(data={"id": "99"})

    client = PostingClient()
    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda *a, **k: client)
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])

    workflow_module.auto(
        list_id=None,
        auto_approve=False,
        post_approved=True,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert posted == ["auto scheduled past tweet"]
    assert not approved_path.exists()
    assert (workflow_module.POSTED_DIR / approved_path.name).exists()
