from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# Share the stubbed workflow module with the drafts tests; tests/ is not a package.
_spec = importlib.util.spec_from_file_location(
    "twitter_drafts_helpers",
    Path(__file__).with_name("test_twitter_workflow_drafts.py"),
)
assert _spec and _spec.loader
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
_set_status_dirs = _helpers._set_status_dirs
workflow_module = _helpers.workflow_module


# One author splitting a correction over two tweets, under our announcement.
def _thread_entry(tweet_id: str, author: str, replied_to: str | None) -> dict[str, Any]:
    return {
        "id": tweet_id,
        "author": author,
        "replied_to_id": replied_to,
        "text": f"tweet {tweet_id}",
    }


_ANNOUNCEMENT = _thread_entry("100", "TimeToBuildBob", None)
_FIRST = _thread_entry("200", "ErikBjare", "100")
_SECOND = _thread_entry("300", "ErikBjare", "200")


@pytest.mark.parametrize(
    "order, seen, posts, trusted, drafts",
    [
        # Both halves were visible: one reply, whichever is processed first.
        (["300", "200"], [_ANNOUNCEMENT, _FIRST, _SECOND], ["300"], True, 0),
        (["200", "300"], [_ANNOUNCEMENT, _FIRST, _SECOND], ["200"], True, 0),
        # Sibling self-replies are separate messages, not one split correction.
        (
            ["200", "300"],
            [_FIRST, _SECOND, _thread_entry("400", "ErikBjare", "200")],
            ["200", "300"],
            True,
            0,
        ),
        # The second tweet arrived after we answered the first: still answerable.
        (["200", "300"], None, ["200", "300"], True, 0),
        # An unposted draft can expire, be rejected or fail to post, so it must
        # not suppress the draft for the other half of the message.
        (["200", "300"], [_ANNOUNCEMENT, _FIRST, _SECOND], [], False, 2),
    ],
)
def test_autopost_replies_once_to_one_message_split_over_tweets(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: list[str],
    seen: list[dict[str, Any]] | None,
    posts: list[str],
    trusted: bool,
    drafts: int,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)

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

    posted: list[str] = []

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            posted.append(str(kwargs["in_reply_to_tweet_id"]))
            return SimpleNamespace(data={"id": f"90{len(posted)}"})

    def fake_thread(client: Any, tweet_id: Any, **kwargs: Any) -> list[dict]:
        if seen is not None:
            return seen
        # The thread as it stood when this tweet was processed.
        history = [_ANNOUNCEMENT, _FIRST, _SECOND]
        return history[: 2 if str(tweet_id) == "200" else 3]

    for name, stub in {
        "cached_get_me": lambda *a, **k: SimpleNamespace(
            data=SimpleNamespace(id="999")
        ),
        "should_evaluate_tweet": lambda *a, **k: (True, ""),
        "is_reply_restricted": lambda *a, **k: False,
        "is_tweet_cached": lambda *a, **k: False,
        "get_conversation_thread": fake_thread,
        "process_tweet": lambda *a, **k: (
            EvalResult("respond", 100, 100),
            Response("Yep, wrong baseline.", "reply", False, None),
        ),
        "save_to_cache": lambda *a, **k: None,
        "is_trusted_user": lambda username: trusted and username == "ErikBjare",
        "_validate_draft_urls": lambda draft: [],
        "load_twitter_client": lambda *a, **k: PostingClient(),
        "_git_commit_posted": lambda *a: None,
        "verify_draft": lambda draft: (
            True,
            SimpleNamespace(
                criteria_results={
                    "Natural writing style": SimpleNamespace(passed=True, notes="ok")
                },
                recommendation="approve",
                improvements=[],
            ),
        ),
    }.items():
        monkeypatch.setattr(workflow_module, name, stub)

    user = SimpleNamespace(
        id="7", username="ErikBjare", public_metrics={"followers_count": 1}
    )
    for tweet_id in order:
        tweet = SimpleNamespace(
            id=tweet_id,
            author_id="7",
            text=f"tweet {tweet_id}",
            created_at=datetime.now(timezone.utc),
            public_metrics={},
            conversation_id="100",
        )
        workflow_module.process_timeline_tweets(
            [tweet],
            [user],
            source="mentions",
            client=object(),
            times=1,
            dry_run=False,
            max_drafts=10,
        )

    assert posted == posts
    pending = [
        path
        for directory in (workflow_module.NEW_DIR, workflow_module.REVIEW_DIR)
        for path in workflow_module._list_draft_files(directory)
    ]
    assert len(pending) == drafts


def test_same_author_run_stops_at_other_authors(
    workflow_module: Any,
) -> None:
    same_author_run = workflow_module.find_replies_covering_message.__globals__[
        "same_author_run"
    ]
    thread = [
        _ANNOUNCEMENT,
        _FIRST,
        _SECOND,
        _thread_entry("400", "TimeToBuildBob", "300"),
        _thread_entry("500", "ErikBjare", "400"),
        _thread_entry("600", "Unknown", None),
        _thread_entry("700", "Unknown", "600"),
    ]

    assert same_author_run(thread, "200") == {"200", "300"}
    assert same_author_run(thread, "500") == {"500"}
    assert same_author_run(thread, "700") == {"700"}


@pytest.mark.parametrize("mode", ["post-id", "post-all", "auto"])
def test_covered_approved_reply_records_why_it_was_rejected(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    posted_path = workflow_module.POSTED_DIR / "first.yml"
    workflow_module.TweetDraft(
        text="Already answered both halves.",
        type="reply",
        in_reply_to="200",
        context={"original_tweet": {"thread_context": [_FIRST, _SECOND]}},
    ).save(posted_path)
    approved_path = workflow_module.APPROVED_DIR / "second.yml"
    workflow_module.TweetDraft(
        text="Another answer to the second half.", type="reply", in_reply_to="300"
    ).save(approved_path)

    class Client:
        def get_users_mentions(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(data=[])

        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            pytest.fail("A covered reply must not be posted, even when approved")

    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda **kw: Client())
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **kw: SimpleNamespace(
            data=SimpleNamespace(id="999", username="TimeToBuildBob")
        ),
    )
    if mode == "auto":
        workflow_module.auto(
            list_id=None,
            auto_approve=False,
            post_approved=True,
            dry_run=False,
            max_tweets=10,
            max_drafts=5,
            skip_mentions=False,
            skip_timeline=True,
        )
    else:
        workflow_module.post(
            dry_run=False,
            yes=True,
            draft_id="second" if mode == "post-id" else None,
        )

    assert not approved_path.exists()
    rejected = workflow_module.TweetDraft.load(
        workflow_module.REJECTED_DIR / approved_path.name
    )
    assert rejected.reject_reason is not None
    assert "covering tweet 300" in rejected.reject_reason
    assert str(posted_path) in rejected.reject_reason


def test_sibling_self_replies_are_separate_messages(workflow_module: Any) -> None:
    same_author_run = workflow_module.find_replies_covering_message.__globals__[
        "same_author_run"
    ]

    thread = [
        {"id": "100", "author": "alice"},
        {"id": "200", "author": "alice", "replied_to_id": "100"},
        {"id": "300", "author": "alice", "replied_to_id": "100"},
        {"id": "400", "author": "alice", "replied_to_id": "300"},
    ]
    assert same_author_run(thread, "200") == {"200"}
    assert same_author_run(thread, "300") == {"300", "400"}
    assert same_author_run(thread, "100") == {"100"}


@pytest.mark.parametrize("cache_write_fails", [False, True])
def test_context_backfilled_onto_a_cached_reply_does_not_cover_a_follow_up(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache_write_fails: bool,
) -> None:
    """A legacy cached answer to 200 predates 300, whatever context is fetched now."""
    _set_status_dirs(workflow_module, tmp_path)
    history = [_ANNOUNCEMENT, _FIRST, _SECOND]
    posts: list[str] = []

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            posts.append(str(kwargs["in_reply_to_tweet_id"]))
            return SimpleNamespace(data={"id": f"90{len(posts)}"})

    # A cache entry written before thread context was persisted.
    workflow_module.CACHE_DIR.joinpath("200.json").write_text(
        json.dumps(
            {
                "tweet_id": "200",
                "evaluation": {
                    "reasoning": "r",
                    "relevance": 100,
                    "engagement_type": "reply",
                    "priority": 100,
                    "action": "respond",
                },
                "response": {
                    "reasoning": "r",
                    "text": "Yep, wrong baseline.",
                    "type": "reply",
                    "thread_needed": False,
                    "follow_up": None,
                },
            }
        )
    )

    @dataclass
    class CachedEval:
        action: str
        relevance: int
        priority: int

        @classmethod
        def from_dict(cls, data: dict[str, Any]) -> CachedEval:
            return cls(data["action"], data["relevance"], data["priority"])

    @dataclass
    class CachedResponse:
        text: str
        type: str
        thread_needed: bool
        follow_up: str | None

        @classmethod
        def from_dict(cls, data: dict[str, Any]) -> CachedResponse:
            return cls(
                data["text"], data["type"], data["thread_needed"], data["follow_up"]
            )

    for name, stub in {
        "EvaluationResponse": CachedEval,
        "TweetResponse": CachedResponse,
        "cached_get_me": lambda *a, **k: SimpleNamespace(
            data=SimpleNamespace(id="999")
        ),
        "should_evaluate_tweet": lambda *a, **k: (True, ""),
        "is_reply_restricted": lambda *a, **k: False,
        "get_conversation_thread": lambda *a, **k: history,
        "process_tweet": lambda *a, **k: (
            CachedEval("respond", 100, 100),
            CachedResponse("Fresh answer to 300.", "reply", False, None),
        ),
        "is_trusted_user": lambda username: username == "ErikBjare",
        "_validate_draft_urls": lambda draft: [],
        "load_twitter_client": lambda *a, **k: PostingClient(),
        "_git_commit_posted": lambda *a: None,
        "verify_draft": lambda draft: (
            True,
            SimpleNamespace(
                criteria_results={
                    "Natural writing style": SimpleNamespace(passed=True, notes="ok")
                },
                recommendation="approve",
                improvements=[],
            ),
        ),
    }.items():
        monkeypatch.setattr(workflow_module, name, stub)

    if cache_write_fails:
        real_save = workflow_module.save_to_cache

        def failing_save(*args: Any, **kwargs: Any) -> None:
            if kwargs.get("context_backfilled"):
                raise OSError("read-only cache")
            real_save(*args, **kwargs)

        monkeypatch.setattr(workflow_module, "save_to_cache", failing_save)

    user = SimpleNamespace(
        id="7", username="ErikBjare", public_metrics={"followers_count": 1}
    )
    for tweet_id in ("200", "300"):
        workflow_module.process_timeline_tweets(
            [
                SimpleNamespace(
                    id=tweet_id,
                    author_id="7",
                    text=f"tweet {tweet_id}",
                    created_at=datetime.now(timezone.utc),
                    public_metrics={},
                    conversation_id="100",
                )
            ],
            [user],
            source="mentions",
            client=object(),
            times=1,
            dry_run=False,
            max_drafts=10,
        )

    assert posts == ["200", "300"]


def test_a_quote_published_in_place_of_a_reply_covers_nothing(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    workflow_module.TweetDraft(
        text="Quoting something else.",
        type="reply",
        in_reply_to="200",
        quote_tweet_id="900",
        context={"original_tweet": {"thread_context": [_FIRST, _SECOND]}},
    ).save(workflow_module.POSTED_DIR / "quote.yml")

    assert workflow_module._find_replies_covering_message("300") == {}


def test_a_draft_published_as_a_quote_is_not_blocked_by_a_covering_reply(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    workflow_module.TweetDraft(
        text="Answered both halves.",
        type="reply",
        in_reply_to="200",
        context={"original_tweet": {"thread_context": [_FIRST, _SECOND]}},
    ).save(workflow_module.POSTED_DIR / "reply.yml")
    quote = workflow_module.TweetDraft(
        text="A quote.", type="reply", in_reply_to="300", quote_tweet_id="900"
    )
    reply = workflow_module.TweetDraft(text="A reply.", type="reply", in_reply_to="300")

    assert workflow_module._check_for_duplicate_replies_internal(quote) == {}
    assert "posted" in workflow_module._check_for_duplicate_replies_internal(reply)


@pytest.mark.parametrize("outcome", ["rejected", "expired", "posting-failed", "posted"])
def test_approved_coverage_does_not_discard_the_other_message_half(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Only a published reply can replace durable work for another tweet."""

    def setup_with_covering_reply(module: Any, path: Path) -> None:
        _helpers._set_status_dirs(module, path)
        status = "posted" if outcome == "posted" else "approved"
        module.TweetDraft(
            text="Answer to both halves, not necessarily published",
            type="reply",
            in_reply_to="200",
            context={"original_tweet": {"thread_context": [_FIRST, _SECOND]}},
        ).save(module.TWEETS_DIR / status / "first.yml")

    monkeypatch.setitem(globals(), "_set_status_dirs", setup_with_covering_reply)
    test_autopost_replies_once_to_one_message_split_over_tweets(
        workflow_module,
        tmp_path,
        monkeypatch,
        ["300"],
        [_ANNOUNCEMENT, _FIRST, _SECOND],
        [],
        False,
        0 if outcome == "posted" else 1,
    )
    if outcome == "posted":
        return

    # Exercise the real disposition helpers, without any later timeline fetch.
    first = workflow_module.APPROVED_DIR / "first.yml"
    if outcome == "rejected":
        workflow_module.move_draft(first, "rejected")
    elif outcome == "expired":
        parked = workflow_module.move_draft(first, "review")
        draft = workflow_module.TweetDraft.load(parked)
        draft.parked_at = datetime(2026, 11, 1)
        draft.save(parked)
        assert workflow_module.expire_review_drafts(7, now=datetime(2026, 11, 25)) == (
            1,
            0,
        )
    else:
        workflow_module._quarantine_tweet_post_failure(
            first,
            workflow_module.TweetDraft.load(first),
            RuntimeError("Permanent Twitter post rejection"),
        )
    assert not first.exists()
    pending = list(workflow_module.NEW_DIR.glob("*.yml"))
    assert len(pending) == 1
    assert str(workflow_module.TweetDraft.load(pending[0]).in_reply_to) == "300"


class _Evaluated(BaseException):
    """Raised by the process_tweet stub; BaseException escapes the loop's handlers."""


def _run_one_mention(
    workflow_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    tweet_id: str,
    called: list[str],
    *,
    from_mentions: bool = True,
) -> None:
    def must_not_evaluate(*a: Any, **k: Any) -> Any:
        called.append(tweet_id)
        raise _Evaluated()

    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(
            data=SimpleNamespace(id="999", username="TimeToBuildBob")
        ),
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda name: True)
    monkeypatch.setattr(
        workflow_module, "should_evaluate_tweet", lambda *a, **k: (True, "")
    )
    monkeypatch.setattr(workflow_module, "is_reply_restricted", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "process_tweet", must_not_evaluate)
    tweet = SimpleNamespace(
        id=tweet_id,
        author_id="7",
        text="@TimeToBuildBob q?",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="100",
    )
    user = SimpleNamespace(
        id="7", username="ErikBjare", public_metrics={"followers_count": 1}
    )
    workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="mentions" if from_mentions else "timeline",
        client=object(),
        times=1,
        dry_run=True,
        max_drafts=10,
        from_mentions=from_mentions,
    )


@pytest.mark.parametrize("from_mentions", [True, False])
@pytest.mark.parametrize(
    "status, env_set, evaluated",
    [
        ("session", True, False),  # PM owns it: this pipeline stays out
        ("untrusted", True, True),  # PM did not take it
        ("session", False, True),  # no ledger configured: unchanged behaviour
    ],
)
def test_mentions_owned_by_pm_session_are_skipped(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    env_set: bool,
    evaluated: bool,
    from_mentions: bool,
) -> None:
    # from_mentions=False is the auto()/monitor timeline pass: a followed trusted
    # user's "@handle ..." tweet reaches it too, so ownership must hold there.
    _set_status_dirs(workflow_module, tmp_path)
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"items": {"555": {"status": status}}}))
    if env_set:
        monkeypatch.setenv("TWITTER_PM_MENTIONS_LEDGER", str(ledger))
    else:
        monkeypatch.delenv("TWITTER_PM_MENTIONS_LEDGER", raising=False)
    called: list[str] = []
    try:
        _run_one_mention(
            workflow_module, monkeypatch, "555", called, from_mentions=from_mentions
        )
    except _Evaluated:
        pass
    assert bool(called) is evaluated


def test_pm_owned_ids_tolerate_bad_ledger(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    monkeypatch.setenv("TWITTER_PM_MENTIONS_LEDGER", str(bad))
    with caplog.at_level("WARNING"):
        assert workflow_module._pm_defers("1", True) is False
    assert "ledger unreadable" in caplog.text
    monkeypatch.setenv("TWITTER_PM_MENTIONS_LEDGER", str(tmp_path / "missing.json"))
    assert workflow_module._pm_defers("1", True) is False


@pytest.mark.parametrize("from_mentions", [True, False])
@pytest.mark.parametrize(
    "items, evaluated",
    [
        ({}, False),  # detector has not seen it yet: hold for classification
        ({"555": {"status": "banter"}}, True),  # classified, not a session: loop's
        ({"555": {"status": "untrusted"}}, True),
    ],
)
def test_trusted_mention_waits_for_pm_classification(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    items: dict,
    evaluated: bool,
    from_mentions: bool,
) -> None:
    # The loop polls every ~5 min, the PM detector every ~12 min: without the hold a
    # new trusted mention is answered here first and the session's reply is blocked.
    _set_status_dirs(workflow_module, tmp_path)
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"items": items}))
    monkeypatch.setenv("TWITTER_PM_MENTIONS_LEDGER", str(ledger))
    called: list[str] = []
    try:
        _run_one_mention(
            workflow_module, monkeypatch, "555", called, from_mentions=from_mentions
        )
    except _Evaluated:
        pass
    assert bool(called) is evaluated


@pytest.mark.parametrize(
    ("hours", "expected"),
    [
        ("48", 48),
        ("99999999999", 24 * 30),
        (None, None),
        ("0", None),
        ("x", None),
        ("-48", None),
    ],
)
def test_auto_bounds_the_mentions_poll_by_age(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hours: str | None,
    expected: int | None,
) -> None:
    """Old mentions are billed again each UTC day unless the poll excludes them."""
    _set_status_dirs(workflow_module, tmp_path)
    if hours is None:
        monkeypatch.delenv("TWITTER_MENTIONS_MAX_AGE_HOURS", raising=False)
    else:
        monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", hours)
    polls: list[dict[str, Any]] = []

    class Client:
        def get_users_mentions(self, *args: Any, **kwargs: Any) -> Any:
            polls.append(kwargs)
            return SimpleNamespace(data=[])

    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda **kw: Client())
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **kw: SimpleNamespace(
            data=SimpleNamespace(id="999", username="TimeToBuildBob")
        ),
    )
    workflow_module.auto(
        list_id=None,
        auto_approve=False,
        post_approved=False,
        dry_run=False,
        max_tweets=10,
        max_drafts=5,
        skip_mentions=False,
        skip_timeline=True,
    )

    assert len(polls) == 1
    if expected is None:
        assert "start_time" not in polls[0]
        return
    start_time = polls[0]["start_time"]
    # tweepy's Client._process_params converts a tz-aware datetime to the
    # "YYYY-MM-DDTHH:MM:SSZ" form X requires and leaves a naive one as-is, so the
    # window is only the intended instant if it is tz-aware UTC.
    assert start_time.tzinfo is not None
    assert start_time.utcoffset() == timedelta(0)
    age = datetime.now(timezone.utc) - start_time
    assert timedelta(hours=expected) <= age < timedelta(hours=expected, minutes=30)


def test_a_misconfigured_mentions_age_is_reported(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typo such as "48h" must not silently revert to the unbounded poll.

    The unbounded fallback is the safe default, but its only other symptom is the
    bill: X re-bills every returned mention each UTC day, which is what the bound
    exists to stop.
    """
    # The mentions window lives in its own module (workflow.py is over the
    # file-size ratchet); patching it there is what exercises the warning path.
    mentions_window_module = sys.modules["twitter.mentions_window"]
    printed: list[str] = []
    monkeypatch.setattr(
        mentions_window_module,
        "console",
        SimpleNamespace(print=lambda msg: printed.append(str(msg))),
    )

    monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", "48h")
    assert mentions_window_module.mentions_window() == {}
    assert any("Invalid TWITTER_MENTIONS_MAX_AGE_HOURS" in m for m in printed)

    # A negative value parses as an int, so it needs its own check: a sign slip
    # must not silently mean "unbounded" with no log line.
    printed.clear()
    monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", "-48")
    assert mentions_window_module.mentions_window() == {}
    assert any("Invalid TWITTER_MENTIONS_MAX_AGE_HOURS" in m for m in printed)

    # Rich interprets [blue] as markup; the operator value must be escaped or
    # the warning line is styled away instead of printed as configured.
    printed.clear()
    from rich.markup import escape as escape_markup

    monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", "[blue]48h")
    assert mentions_window_module.mentions_window() == {}
    assert any(repr(escape_markup("[blue]48h")) in m for m in printed)

    printed.clear()
    monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", "99999999999")
    window = mentions_window_module.mentions_window()
    assert any("exceeds" in m for m in printed)
    age = datetime.now(timezone.utc) - window["start_time"]
    assert timedelta(hours=24 * 30) <= age < timedelta(hours=24 * 30, minutes=30)

    printed.clear()
    monkeypatch.setenv("TWITTER_MENTIONS_MAX_AGE_HOURS", "0")
    assert mentions_window_module.mentions_window() == {}
    assert printed == []
