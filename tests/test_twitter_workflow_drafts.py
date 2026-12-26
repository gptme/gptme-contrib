from __future__ import annotations

import contextlib
import importlib.util
import logging
import os
import sys
import types
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / "scripts" / "twitter" / "workflow.py"
_MISSING = object()


def _make_pkg(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__path__ = []
    return mod


def _load_workflow_module() -> tuple[Any, dict[str, Any]]:
    class _Operation:
        def complete(self, *args, **kwargs) -> None:
            return None

    class _MetricsCollector:
        def start_operation(self, *args, **kwargs) -> _Operation:
            return _Operation()

    monitoring_stub: Any = types.ModuleType("gptmail.communication_utils.monitoring")
    monitoring_stub.MetricsCollector = _MetricsCollector
    monitoring_stub.get_logger = lambda *args, **kwargs: logging.getLogger(
        "twitter-test"
    )
    redact_stub: Any = types.ModuleType("gptmail.communication_utils.outbound_redact")
    redact_stub.guard_outbound = lambda *args, **kwargs: True

    gptmail_stub = _make_pkg("gptmail")
    gptmail_comm_stub = _make_pkg("gptmail.communication_utils")

    gptme_stub = _make_pkg("gptme")
    gptme_init_stub: Any = types.ModuleType("gptme.init")
    gptme_init_stub.init = lambda *args, **kwargs: None

    dotenv_stub: Any = types.ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda *args, **kwargs: None

    click_stub: Any = types.ModuleType("click")

    def _passthrough_decorator(*args, **kwargs):
        def _decorator(func):
            return func

        return _decorator

    def _group_decorator(*args, **kwargs):
        def _decorator(func):
            func.command = _passthrough_decorator
            return func

        return _decorator

    click_stub.group = _group_decorator
    click_stub.command = _passthrough_decorator
    click_stub.option = _passthrough_decorator
    click_stub.argument = _passthrough_decorator
    click_stub.Choice = lambda choices: choices
    click_stub.Path = lambda **kwargs: kwargs
    click_stub.echo = lambda *args, **kwargs: None

    rich_stub = _make_pkg("rich")
    rich_console_stub: Any = types.ModuleType("rich.console")
    rich_console_stub.Console = lambda *args, **kwargs: SimpleNamespace(
        print=lambda *print_args, **print_kwargs: None
    )
    rich_prompt_stub: Any = types.ModuleType("rich.prompt")
    rich_prompt_stub.Confirm = SimpleNamespace(ask=lambda *args, **kwargs: True)
    rich_prompt_stub.Prompt = SimpleNamespace(ask=lambda *args, **kwargs: "")
    rich_markup_stub: Any = types.ModuleType("rich.markup")
    # Same contract as rich.markup.escape: square brackets can no longer open a
    # markup tag once they are backslash-escaped.
    rich_markup_stub.escape = lambda text: text.replace("\\", "\\\\").replace(
        "[", "\\["
    )

    trusted_users_stub: Any = types.ModuleType("trusted_users")
    trusted_users_stub.is_trusted_user = lambda *args, **kwargs: False

    twitter_pkg_stub = _make_pkg("twitter")
    twitter_pkg_stub.__path__ = [str(WORKFLOW_PATH.parent)]
    twitter_llm_stub: Any = types.ModuleType("twitter.llm")
    twitter_llm_stub.EvaluationResponse = type("EvaluationResponse", (), {})
    twitter_llm_stub.TweetResponse = type("TweetResponse", (), {})
    twitter_llm_stub.process_tweet = lambda *args, **kwargs: None
    twitter_llm_stub.verify_draft = lambda *args, **kwargs: (
        True,
        SimpleNamespace(
            criteria_results={
                "Natural writing style": SimpleNamespace(passed=True, notes="clear")
            },
            recommendation="approve",
            improvements=[],
        ),
    )
    twitter_llm_stub._unescape_literal_newlines = lambda text: text.replace("\\n", "\n")

    twitter_api_stub: Any = types.ModuleType("twitter.twitter")
    twitter_api_stub.DailyReadLimitReached = type(
        "DailyReadLimitReached", (Exception,), {}
    )
    twitter_api_stub.cached_get_me = lambda *args, **kwargs: SimpleNamespace(
        data=SimpleNamespace(id=0)
    )
    twitter_api_stub.load_twitter_client = lambda *args, **kwargs: None
    twitter_api_stub._find_placeholder_in_text = lambda *args, **kwargs: None
    twitter_api_stub.POST_DEDUP_TTL = 24 * 60 * 60
    twitter_api_stub.current_account = lambda: ""
    twitter_api_stub._post_dedup_key = lambda *args: "|".join(map(str, args))

    @contextlib.contextmanager
    def _open_post_gate(key: str, force: bool) -> Any:
        yield lambda: None

    twitter_api_stub._post_dedup_gate = _open_post_gate

    stubbed_modules: dict[str, Any] = {
        "gptmail": gptmail_stub,
        "gptmail.communication_utils": gptmail_comm_stub,
        "gptmail.communication_utils.monitoring": monitoring_stub,
        "gptmail.communication_utils.outbound_redact": redact_stub,
        "gptme": gptme_stub,
        "gptme.init": gptme_init_stub,
        "dotenv": dotenv_stub,
        "click": click_stub,
        "rich": rich_stub,
        "rich.console": rich_console_stub,
        "rich.prompt": rich_prompt_stub,
        "rich.markup": rich_markup_stub,
        "trusted_users": trusted_users_stub,
        "twitter": twitter_pkg_stub,
        "twitter.llm": twitter_llm_stub,
        "twitter.twitter": twitter_api_stub,
    }

    original_modules = {
        name: sys.modules.get(name, _MISSING) for name in stubbed_modules
    }
    for name, stub in stubbed_modules.items():
        sys.modules[name] = stub

    # The mentions window is a real module of its own (workflow.py is over the
    # file-size ratchet), so load it rather than stubbing it: the test that
    # exercises its warning path must run the shipped code.
    original_modules["twitter.mentions_window"] = sys.modules.get(
        "twitter.mentions_window", _MISSING
    )
    mentions_spec = importlib.util.spec_from_file_location(
        "twitter.mentions_window",
        REPO_ROOT / "scripts" / "twitter" / "mentions_window.py",
    )
    assert mentions_spec and mentions_spec.loader
    mentions_module: Any = importlib.util.module_from_spec(mentions_spec)
    sys.modules["twitter.mentions_window"] = mentions_module
    mentions_spec.loader.exec_module(mentions_module)

    spec = importlib.util.spec_from_file_location(
        "twitter_workflow_under_test", WORKFLOW_PATH
    )
    assert spec and spec.loader
    module: Any = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, original_modules


@pytest.fixture(scope="module")
def workflow_module() -> Generator[Any, None, None]:
    module, original_modules = _load_workflow_module()
    yield module
    sys.modules.pop("twitter_workflow_under_test", None)
    for key, original in original_modules.items():
        if original is _MISSING:
            sys.modules.pop(key, None)
        else:
            sys.modules[key] = original


def _set_status_dirs(module: Any, tmp_path: Path) -> None:
    tweets_dir = tmp_path / "tweets"
    module.TWEETS_DIR = tweets_dir
    module.NEW_DIR = tweets_dir / "new"
    module.REVIEW_DIR = tweets_dir / "review"
    module.APPROVED_DIR = tweets_dir / "approved"
    module.POSTED_DIR = tweets_dir / "posted"
    module.REJECTED_DIR = tweets_dir / "rejected"
    module.CACHE_DIR = tweets_dir / "cache"
    for directory in (
        module.NEW_DIR,
        module.REVIEW_DIR,
        module.APPROVED_DIR,
        module.POSTED_DIR,
        module.REJECTED_DIR,
        module.CACHE_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)


def _write_markdown_draft(
    path: Path,
    *,
    body: str,
    draft_type: str = "tweet",
    in_reply_to: str | None = None,
) -> None:
    frontmatter = [
        "---",
        "status: draft",
        "created: 2026-03-19",
        f"type: {draft_type}",
    ]
    if in_reply_to is not None:
        frontmatter.append(f'in_reply_to: "{in_reply_to}"')
    frontmatter.extend(["---", "", body])
    path.write_text("\n".join(frontmatter) + "\n", encoding="utf-8")


def test_tweet_draft_loads_markdown_frontmatter_body_as_text(
    workflow_module: Any, tmp_path: Path
) -> None:
    draft_path = tmp_path / "manual-draft.md"
    _write_markdown_draft(
        draft_path,
        body="Manual markdown draft body.",
        draft_type="reply",
        in_reply_to="12345",
    )

    draft = workflow_module.TweetDraft.load(draft_path)

    assert draft.text == "Manual markdown draft body."
    assert draft.type == "reply"
    assert draft.in_reply_to == "12345"


def test_tweet_draft_loads_legacy_tweet_key_as_text(
    workflow_module: Any, tmp_path: Path
) -> None:
    # Legacy drafts used `tweet:` as the content key instead of `text:`.
    # Without a fallback, from_dict() blanks the content on load and a
    # subsequent save() overwrites the file with an empty tweet.
    draft_path = tmp_path / "legacy-draft.yml"
    draft_path.write_text(
        "tweet: |\n"
        "  Legacy content line one.\n"
        "  Legacy content line two.\n"
        "tags: [a, b]\n"
        "created: 2026-05-28\n"
    )

    draft = workflow_module.TweetDraft.load(draft_path)

    assert draft.text.strip() == "Legacy content line one.\nLegacy content line two."


def test_list_and_find_drafts_include_markdown_files(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    md_path = workflow_module.NEW_DIR / "manual-draft.md"
    yml_path = workflow_module.NEW_DIR / "tweet_20260319_120000.yml"

    _write_markdown_draft(md_path, body="Manual markdown draft body.")
    yml_path.write_text(
        "text: YAML draft body.\ntype: tweet\ncreated_at: 2026-03-19T12:00:00\n"
    )

    drafts = workflow_module.list_drafts("new")

    assert [path.name for path in drafts] == sorted([md_path.name, yml_path.name])
    assert (
        workflow_module.find_draft("manual-draft", "new", show_error=False) == md_path
    )


def test_move_draft_preserves_markdown_round_trip(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "manual-draft.md"
    _write_markdown_draft(draft_path, body="Keep this markdown body intact.")

    moved_path = workflow_module.move_draft(draft_path, "approved")
    moved = workflow_module.TweetDraft.load(moved_path)

    assert moved_path == workflow_module.APPROVED_DIR / "manual-draft.md"
    assert moved.text == "Keep this markdown body intact."


def test_mark_posted_persists_posted_id_and_timestamp(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "posted-draft.yml"
    draft = workflow_module.TweetDraft(text="Ship it")
    draft.save(draft_path)

    moved_path = workflow_module._mark_posted(draft, draft_path, "1234567890")
    moved = workflow_module.TweetDraft.load(moved_path)

    assert moved_path == workflow_module.POSTED_DIR / "posted-draft.yml"
    assert moved.posted_id == "1234567890"
    assert moved.posted_at is not None
    assert not draft_path.exists()


def test_tweet_draft_round_trips_posting_evidence(workflow_module: Any) -> None:
    draft = workflow_module.TweetDraft(
        text="Grounded post",
        posted_id="987654321",
        posted_at=datetime(2026, 11, 21, 9, 30, tzinfo=timezone.utc),
    )

    restored = workflow_module.TweetDraft.from_dict(draft.to_dict())

    assert restored.posted_id == "987654321"
    assert restored.posted_at == datetime(2026, 11, 21, 9, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("posted_at", [None, ""])
def test_tweet_draft_loads_unset_posting_timestamp(
    workflow_module: Any, posted_at: str | None
) -> None:
    draft = workflow_module.TweetDraft.from_dict(
        {"text": "Not posted yet", "posted_at": posted_at}
    )

    assert draft.posted_at is None
    assert "posted_at" not in draft.to_dict()


def test_duplicate_reply_detection_reads_markdown_drafts(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    existing_path = workflow_module.APPROVED_DIR / "reply_existing.md"
    _write_markdown_draft(
        existing_path,
        body="Existing reply body.",
        draft_type="reply",
        in_reply_to="4242",
    )

    draft = workflow_module.TweetDraft(
        text="New reply",
        type="reply",
        in_reply_to="4242",
    )
    duplicates = workflow_module._check_for_duplicate_replies_internal(draft)

    assert duplicates == {"approved": [existing_path]}


def test_duplicate_reply_detection_includes_rejected_and_review(
    workflow_module: Any, tmp_path: Path
) -> None:
    """A previously rejected draft must surface as a duplicate.

    Otherwise the dispatch loop keeps regenerating drafts for the same tweet
    every cycle, burning LLM calls and piling up rejected/ files. Same for
    drafts pending review.
    """
    _set_status_dirs(workflow_module, tmp_path)
    rejected_path = workflow_module.REJECTED_DIR / "reply_rejected.md"
    review_path = workflow_module.REVIEW_DIR / "reply_review.md"
    _write_markdown_draft(
        rejected_path,
        body="Earlier rejected reply.",
        draft_type="reply",
        in_reply_to="4242",
    )
    _write_markdown_draft(
        review_path,
        body="Draft pending review.",
        draft_type="reply",
        in_reply_to="4242",
    )

    draft = workflow_module.TweetDraft(
        text="New reply attempt",
        type="reply",
        in_reply_to="4242",
    )
    duplicates = workflow_module._check_for_duplicate_replies_internal(draft)

    assert duplicates == {
        "review": [review_path],
        "rejected": [rejected_path],
    }


def test_validate_draft_urls_checks_thread_followups(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_validate(text: str) -> list[tuple[str, int]]:
        calls.append(text)
        if "dead-link" in text:
            return [("https://timetobuildbob.github.io/blog/missing/", 404)]
        return []

    monkeypatch.setattr(workflow_module, "validate_urls_in_text", fake_validate)

    draft = workflow_module.TweetDraft(
        text="Main tweet has no URL.",
        thread=["https://timetobuildbob.github.io/blog/missing/ dead-link"],
    )

    assert workflow_module._validate_draft_urls(draft) == [
        ("https://timetobuildbob.github.io/blog/missing/", 404)
    ]
    assert calls == [
        "Main tweet has no URL.",
        "https://timetobuildbob.github.io/blog/missing/ dead-link",
    ]


def test_trusted_user_autopost_with_bad_url_saves_draft_instead_of_posting(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="You should link the post.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id=None,
    )
    user = SimpleNamespace(
        id="7",
        username="ErikBjare",
        public_metrics={"followers_count": 1},
    )

    saved: list[tuple[str, str, str | None]] = []

    def fake_save_draft(draft: Any, status: str = "new") -> Path:
        saved.append((status, draft.text, draft.reject_reason))
        path = Path(workflow_module.NEW_DIR) / "saved.yml"
        path.write_text("text: saved\n")
        return path

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("auto-post should not happen for dead URLs")

    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="999")),
    )
    monkeypatch.setattr(
        workflow_module, "should_evaluate_tweet", lambda *a, **k: (True, "")
    )
    monkeypatch.setattr(workflow_module, "is_reply_restricted", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)
    monkeypatch.setattr(
        workflow_module,
        "process_tweet",
        lambda *a, **k: (
            EvalResult("respond", 100, 100),
            Response(
                "Read this https://timetobuildbob.github.io/blog/missing/",
                "reply",
                False,
                None,
            ),
        ),
    )
    monkeypatch.setattr(workflow_module, "save_to_cache", lambda *a, **k: None)
    monkeypatch.setattr(
        workflow_module, "is_trusted_user", lambda username: username == "ErikBjare"
    )
    monkeypatch.setattr(
        workflow_module, "_check_for_duplicate_replies_internal", lambda draft: {}
    )
    monkeypatch.setattr(
        workflow_module,
        "_validate_draft_urls",
        lambda draft: [("https://timetobuildbob.github.io/blog/missing/", 404)],
    )
    monkeypatch.setattr(workflow_module, "save_draft", fake_save_draft)
    monkeypatch.setattr(
        workflow_module, "load_twitter_client", lambda *a, **k: PostingClient()
    )
    monkeypatch.setattr(workflow_module, "_git_commit_posted", lambda *a, **k: None)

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
    assert saved == [
        (
            "new",
            "Read this https://timetobuildbob.github.io/blog/missing/",
            "Auto-post blocked: dead URL in tweet or thread",
        )
    ]


def test_quarantine_permanent_reply_failure_moves_draft_to_rejected(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "reply.yml"
    draft = workflow_module.TweetDraft(
        text="A useful reply",
        type="reply",
        in_reply_to="4242",
    )
    draft.save(approved_path)

    moved = workflow_module._quarantine_permanent_reply_failure(
        approved_path,
        draft,
        RuntimeError(
            "403 Forbidden: Reply to this conversation is not allowed because "
            "you have not been mentioned or otherwise engaged by the author of the post"
        ),
    )

    rejected_path = workflow_module.REJECTED_DIR / approved_path.name
    assert moved is True
    assert not approved_path.exists()
    assert rejected_path.exists()
    assert (
        "Permanent Twitter reply failure"
        in workflow_module.TweetDraft.load(rejected_path).reject_reason
    )


def test_quarantine_permanent_reply_failure_recognizes_current_twitter_message(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "reply.yml"
    draft = workflow_module.TweetDraft(
        text="A useful reply",
        type="reply",
        in_reply_to="4242",
    )
    draft.save(approved_path)

    moved = workflow_module._quarantine_permanent_reply_failure(
        approved_path,
        draft,
        RuntimeError(
            "403 Forbidden: You can only reply to or quote posts where "
            "you are mentioned or are the author."
        ),
    )

    assert moved is True
    assert not approved_path.exists()
    assert (workflow_module.REJECTED_DIR / approved_path.name).exists()


def test_quarantine_permanent_reply_failure_preserves_existing_rejection(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "reply.yml"
    existing_rejected_path = workflow_module.REJECTED_DIR / "reply.yml"
    existing_rejected_path.write_text("text: Older rejected reply\n")
    draft = workflow_module.TweetDraft(
        text="New rejected reply",
        type="reply",
        in_reply_to="4242",
    )
    draft.save(approved_path)

    moved = workflow_module._quarantine_permanent_reply_failure(
        approved_path,
        draft,
        RuntimeError(
            "403 Forbidden: Reply to this conversation is not allowed because "
            "you have not been mentioned or otherwise engaged by the author"
        ),
    )

    assert moved is True
    assert existing_rejected_path.read_text() == "text: Older rejected reply\n"
    rejected_paths = sorted(workflow_module.REJECTED_DIR.glob("reply*.yml"))
    assert len(rejected_paths) == 2
    assert any(
        workflow_module.TweetDraft.load(path).text == "New rejected reply"
        for path in rejected_paths
        if path != existing_rejected_path
    )


def test_post_quarantines_permanently_undeliverable_approved_reply(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "reply.yml"
    workflow_module.TweetDraft(
        text="A useful reply",
        type="reply",
        in_reply_to="4242",
    ).save(approved_path)

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError(
                "403 Forbidden: Reply to this conversation is not allowed because "
                "you have not been mentioned or otherwise engaged by the author"
            )

    monkeypatch.setattr(
        workflow_module, "load_twitter_client", lambda *a, **k: PostingClient()
    )
    monkeypatch.setattr(
        workflow_module, "_check_for_duplicate_replies_internal", lambda draft: {}
    )
    monkeypatch.setattr(
        workflow_module, "_find_live_duplicate_reply_ids", lambda *a, **k: []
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

    assert not approved_path.exists()
    assert (workflow_module.REJECTED_DIR / approved_path.name).exists()


def test_post_blocks_secret_before_twitter_api_call(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "secret.yml"
    workflow_module.TweetDraft(text="secret payload").save(approved_path)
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
    scanned: list[tuple[str, str, Path]] = []

    def block(text: str, channel: str, workspace: Path) -> bool:
        scanned.append((text, channel, workspace))
        return False

    monkeypatch.setattr(workflow_module, "guard_outbound", block)

    workflow_module.post(
        dry_run=False,
        yes=True,
        draft_id=None,
        max_posts=1,
        skip_url_check=False,
    )

    assert posted == []
    assert scanned == [("secret payload", "twitter", workflow_module.AGENT_DIR)]
    assert not approved_path.exists()
    assert (workflow_module.REJECTED_DIR / approved_path.name).exists()


def test_auto_blocks_same_cycle_secret_before_twitter_api_call(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "same-cycle-secret.yml"
    workflow_module.TweetDraft(text="secret payload").save(approved_path)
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
    scanned: list[tuple[str, str, Path]] = []

    def block(text: str, channel: str, workspace: Path) -> bool:
        scanned.append((text, channel, workspace))
        return False

    monkeypatch.setattr(workflow_module, "guard_outbound", block)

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
    assert scanned == [("secret payload", "twitter", workflow_module.AGENT_DIR)]
    assert not approved_path.exists()
    assert (workflow_module.REJECTED_DIR / approved_path.name).exists()


@pytest.mark.parametrize("quality_score", [0, 2, 3])
@pytest.mark.parametrize("dry_run", [False, True])
def test_auto_does_not_rereview_already_reviewed_draft(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quality_score: int,
    dry_run: bool,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    reviewed_path = workflow_module.NEW_DIR / "already-reviewed.yml"
    workflow_module.TweetDraft(
        text="reviewed earlier",
        quality_score=quality_score,
        scored_digest=workflow_module.draft_content_digest("reviewed earlier"),
    ).save(reviewed_path)
    reviews: list[Any] = []

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        reviews.append(args)
        raise AssertionError("verify_draft must not run on a reviewed draft")

    monkeypatch.setattr(workflow_module, "verify_draft", fail_if_called)
    monkeypatch.setattr(
        workflow_module,
        "load_twitter_client",
        lambda *a, **k: SimpleNamespace(
            get_home_timeline=lambda *a, **k: SimpleNamespace(data=None)
        ),
    )
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )

    workflow_module.auto(
        list_id=None,
        auto_approve=True,
        post_approved=False,
        dry_run=dry_run,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert reviews == []
    if quality_score == 3 and not dry_run:
        assert not reviewed_path.exists()
        assert (workflow_module.APPROVED_DIR / reviewed_path.name).exists()
        assert list(workflow_module.REVIEW_DIR.iterdir()) == []
    elif dry_run:
        assert reviewed_path.exists()
        assert list(workflow_module.APPROVED_DIR.iterdir()) == []
        assert list(workflow_module.REVIEW_DIR.iterdir()) == []
    else:
        assert not reviewed_path.exists()
        assert (workflow_module.REVIEW_DIR / reviewed_path.name).exists()
        assert list(workflow_module.APPROVED_DIR.iterdir()) == []


def test_auto_dry_run_does_not_prevent_later_auto_approval(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "passing-draft.yml"
    workflow_module.TweetDraft(text="ready for approval").save(draft_path)
    original_bytes = draft_path.read_bytes()
    reviews: list[Any] = []

    def record_review(draft: Any) -> Any:
        reviews.append(draft)
        return True, SimpleNamespace(
            criteria_results={
                "clarity": SimpleNamespace(passed=True, notes="clear"),
            },
            recommendation="approve",
            editorial_decision="publish",
            improvements=[],
        )

    monkeypatch.setattr(workflow_module, "verify_draft", record_review)
    monkeypatch.setattr(
        workflow_module,
        "load_twitter_client",
        lambda *a, **k: SimpleNamespace(
            get_home_timeline=lambda *a, **k: SimpleNamespace(data=None)
        ),
    )
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )

    for dry_run in (True, False):
        workflow_module.auto(
            list_id=None,
            auto_approve=True,
            post_approved=False,
            dry_run=dry_run,
            max_tweets=1,
            max_drafts=1,
            skip_mentions=True,
            skip_timeline=False,
        )
        if dry_run:
            assert draft_path.read_bytes() == original_bytes
            assert list(workflow_module.APPROVED_DIR.iterdir()) == []

    assert len(reviews) == 2
    assert not draft_path.exists()
    approved_path = workflow_module.APPROVED_DIR / draft_path.name
    assert workflow_module.TweetDraft.load(approved_path).quality_score == 3


def _stub_auto_client(workflow_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        workflow_module,
        "load_twitter_client",
        lambda *a, **k: SimpleNamespace(
            get_home_timeline=lambda *a, **k: SimpleNamespace(data=None)
        ),
    )
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )


def test_auto_does_not_auto_approve_saved_three_star_without_flag(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    reviewed_path = workflow_module.NEW_DIR / "three-star.yml"
    workflow_module.TweetDraft(
        text="reviewed earlier",
        quality_score=3,
        scored_digest=workflow_module.draft_content_digest("reviewed earlier"),
    ).save(reviewed_path)
    reviews: list[Any] = []

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        reviews.append(args)
        raise AssertionError("verify_draft must not run on a reviewed draft")

    monkeypatch.setattr(workflow_module, "verify_draft", fail_if_called)
    _stub_auto_client(workflow_module, monkeypatch)

    workflow_module.auto(
        list_id=None,
        auto_approve=False,
        post_approved=False,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert reviews == []
    assert not reviewed_path.exists()
    parked = workflow_module.REVIEW_DIR / reviewed_path.name
    assert workflow_module.TweetDraft.load(parked).quality_score == 3
    assert list(workflow_module.APPROVED_DIR.iterdir()) == []


def test_auto_moves_freshly_scored_non_approved_draft_to_review(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "needs-human.yml"
    workflow_module.TweetDraft(text="needs a human").save(draft_path)
    reviews: list[Any] = []

    def record_review(draft: Any) -> Any:
        reviews.append(draft)
        return False, SimpleNamespace(
            criteria_results={
                "clarity": SimpleNamespace(passed=False, notes="unclear"),
            },
            recommendation="revise",
            improvements=["tighten the opening"],
        )

    monkeypatch.setattr(workflow_module, "verify_draft", record_review)
    _stub_auto_client(workflow_module, monkeypatch)

    workflow_module.auto(
        list_id=None,
        auto_approve=True,
        post_approved=False,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert len(reviews) == 1
    assert not draft_path.exists()
    parked = workflow_module.REVIEW_DIR / draft_path.name
    assert parked.exists()
    assert workflow_module.TweetDraft.load(parked).quality_score is not None
    assert list(workflow_module.APPROVED_DIR.iterdir()) == []

    reviews.clear()
    workflow_module.auto(
        list_id=None,
        auto_approve=True,
        post_approved=False,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )
    assert reviews == []
    assert parked.exists()


def test_approve_and_reject_find_drafts_in_review(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approve_path = workflow_module.REVIEW_DIR / "approve-me.yml"
    reject_path = workflow_module.REVIEW_DIR / "reject-me.yml"
    workflow_module.TweetDraft(text="approve me", quality_score=2).save(approve_path)
    workflow_module.TweetDraft(text="reject me", quality_score=1).save(reject_path)

    workflow_module.approve("approve-me")
    workflow_module.reject("reject-me", reason="not a fit")

    assert not approve_path.exists()
    assert not reject_path.exists()
    assert (workflow_module.APPROVED_DIR / approve_path.name).exists()
    rejected = workflow_module.REJECTED_DIR / reject_path.name
    assert workflow_module.TweetDraft.load(rejected).reject_reason == "not a fit"


@pytest.mark.parametrize("auto_approve", [False, True])
def test_review_dry_run_leaves_draft_unchanged(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auto_approve: bool,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "preview.yml"
    workflow_module.TweetDraft(text="preview only").save(draft_path)
    original_bytes = draft_path.read_bytes()
    monkeypatch.setattr(
        workflow_module,
        "verify_draft",
        lambda draft: (
            True,
            SimpleNamespace(
                criteria_results={
                    "clarity": SimpleNamespace(passed=True, notes="clear"),
                },
                recommendation="approve",
                improvements=[],
            ),
        ),
    )

    workflow_module.review(auto_approve=auto_approve, show_context=False, dry_run=True)

    assert draft_path.exists()
    assert draft_path.read_bytes() == original_bytes
    assert list(workflow_module.APPROVED_DIR.iterdir()) == []


def test_review_status_review_reuses_saved_score(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auto() parks scored drafts in review/; `review --status review` must still
    present them, without paying for a second LLM review of unchanged text."""
    _set_status_dirs(workflow_module, tmp_path)
    parked = workflow_module.REVIEW_DIR / "needs-human.yml"
    workflow_module.TweetDraft(
        text="needs a human",
        quality_score=2,
        scored_digest=workflow_module.draft_content_digest("needs a human"),
    ).save(parked)

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("verify_draft must not run on an already-scored draft")

    monkeypatch.setattr(workflow_module, "verify_draft", fail_if_called)

    workflow_module.review(
        auto_approve=False, show_context=False, dry_run=False, status="review"
    )

    # The stubbed prompt answers "", which skips the draft.
    assert parked.exists()
    assert workflow_module.TweetDraft.load(parked).quality_score == 2


def test_review_processes_every_draft_in_a_batch(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone drafts share one reply-target group; review() must act on
    every draft in it, not just the last one."""
    _set_status_dirs(workflow_module, tmp_path)
    for name in ("first", "second"):
        workflow_module.TweetDraft(text=f"draft {name}").save(
            workflow_module.NEW_DIR / f"{name}.yml"
        )

    reviewed: list[str] = []

    def record_review(draft: Any) -> Any:
        reviewed.append(draft["text"])
        return True, SimpleNamespace(
            criteria_results={"clarity": SimpleNamespace(passed=True, notes="clear")},
            recommendation="approve",
            improvements=[],
        )

    monkeypatch.setattr(workflow_module, "verify_draft", record_review)
    monkeypatch.setattr(
        workflow_module,
        "Prompt",
        SimpleNamespace(ask=lambda *args, **kwargs: "skip"),
    )

    workflow_module.review(auto_approve=False, show_context=False, dry_run=True)

    assert sorted(reviewed) == ["draft first", "draft second"]


def test_review_status_new_still_reviews_a_saved_score(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A score left on a new/ draft can be stale (skip after review), so new/
    drafts are always reviewed afresh rather than reusing it."""
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "stale-score.yml"
    workflow_module.TweetDraft(text="unreviewed text", quality_score=3).save(draft_path)

    calls: list[Any] = []

    def record_review(draft: Any) -> Any:
        calls.append(draft)
        return True, SimpleNamespace(
            criteria_results={"clarity": SimpleNamespace(passed=True, notes="clear")},
            recommendation="approve",
            improvements=[],
        )

    monkeypatch.setattr(workflow_module, "verify_draft", record_review)

    workflow_module.review(auto_approve=False, show_context=False, dry_run=True)

    assert calls


def test_review_status_review_auto_approves_three_star(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    parked = workflow_module.REVIEW_DIR / "three-star.yml"
    workflow_module.TweetDraft(
        text="good enough",
        quality_score=3,
        scored_digest=workflow_module.draft_content_digest("good enough"),
    ).save(parked)

    monkeypatch.setattr(
        workflow_module,
        "verify_draft",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reuse score")),
    )

    workflow_module.review(
        auto_approve=True, show_context=False, dry_run=False, status="review"
    )

    assert not parked.exists()
    assert (workflow_module.APPROVED_DIR / parked.name).exists()


def test_review_status_review_reviews_a_hand_edited_draft(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft edited outside the workflow keeps its quality_score but no longer
    matches the scored digest, so the stale score must not auto-approve it."""
    _set_status_dirs(workflow_module, tmp_path)
    parked = workflow_module.REVIEW_DIR / "hand-edited.yml"
    workflow_module.TweetDraft(text="original reviewed text", quality_score=3).save(
        parked
    )

    # Simulate a direct file edit that leaves the saved score behind.
    parked.write_text(
        parked.read_text().replace(
            "original reviewed text", "rewritten after the review"
        )
    )
    reloaded = workflow_module.TweetDraft.load(parked)
    assert reloaded.quality_score == 3
    assert reloaded.text == "rewritten after the review"

    calls: list[Any] = []

    def record_review(draft: Any) -> Any:
        calls.append(draft)
        # The rewritten text is worse than what the stale 3/3 described.
        return False, SimpleNamespace(
            criteria_results={"clarity": SimpleNamespace(passed=False, notes="vague")},
            recommendation="reject",
            improvements=[],
        )

    monkeypatch.setattr(workflow_module, "verify_draft", record_review)
    monkeypatch.setattr(
        workflow_module,
        "Prompt",
        SimpleNamespace(ask=lambda *args, **kwargs: "skip"),
    )

    workflow_module.review(
        auto_approve=True, show_context=False, dry_run=False, status="review"
    )

    assert calls, "hand-edited draft must be re-reviewed"
    assert parked.exists(), "the stale 3/3 score must not auto-approve it"
    assert workflow_module.TweetDraft.load(parked).quality_score == 0


def test_list_command_lists_review_drafts_with_ids(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    workflow_module.TweetDraft(text="first draft", quality_score=2).save(
        workflow_module.REVIEW_DIR / "first-draft.yml"
    )
    workflow_module.TweetDraft(text="second draft", quality_score=1).save(
        workflow_module.REVIEW_DIR / "second-draft.yml"
    )

    printed: list[str] = []
    monkeypatch.setattr(
        workflow_module.console,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(a) for a in args)),
    )

    workflow_module.list_command(status="review")

    output = "\n".join(printed)
    assert "first-draft" in output
    assert "second-draft" in output
    assert "2/3" in output


def test_auto_reports_draft_id_when_parking_for_review(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The summary tells the user to run `approve <id>`, so the id must be printed."""
    _set_status_dirs(workflow_module, tmp_path)
    draft_path = workflow_module.NEW_DIR / "needs-human.yml"
    workflow_module.TweetDraft(text="needs a human").save(draft_path)
    monkeypatch.setattr(
        workflow_module,
        "verify_draft",
        lambda draft: (
            False,
            SimpleNamespace(
                criteria_results={
                    "clarity": SimpleNamespace(passed=False, notes="unclear"),
                },
                recommendation="revise",
                improvements=[],
            ),
        ),
    )
    _stub_auto_client(workflow_module, monkeypatch)

    printed: list[str] = []
    monkeypatch.setattr(
        workflow_module.console,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(a) for a in args)),
    )

    workflow_module.auto(
        list_id=None,
        auto_approve=False,
        post_approved=False,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert (workflow_module.REVIEW_DIR / draft_path.name).exists()
    output = "\n".join(printed)
    assert "id: needs-human" in output
    assert "list" in output


@pytest.mark.parametrize("status", ["new", "review", "approved"])
def test_edit_clears_quality_score_so_auto_reviews_again(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    reviewed_path = workflow_module.TWEETS_DIR / status / "already-reviewed.yml"
    workflow_module.TweetDraft(text="rejected earlier", quality_score=2).save(
        reviewed_path
    )

    workflow_module.edit("already-reviewed", "revised text")

    queued_path = workflow_module.NEW_DIR / reviewed_path.name
    assert queued_path.exists()
    if status != "new":
        assert not reviewed_path.exists()
    edited = workflow_module.TweetDraft.load(queued_path)
    assert edited.quality_score is None
    assert edited.text == "revised text"

    reviews: list[Any] = []

    def record_review(draft: Any) -> Any:
        reviews.append(draft)
        review_result = SimpleNamespace(
            criteria_results={
                "clarity": SimpleNamespace(passed=False, notes="rejected"),
            },
            recommendation="reject",
            improvements=[],
        )
        return False, review_result

    monkeypatch.setattr(workflow_module, "verify_draft", record_review)
    monkeypatch.setattr(
        workflow_module,
        "load_twitter_client",
        lambda *a, **k: SimpleNamespace(
            get_home_timeline=lambda *a, **k: SimpleNamespace(data=None)
        ),
    )
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )

    workflow_module.auto(
        list_id=None,
        auto_approve=True,
        post_approved=False,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert [draft["text"] for draft in reviews] == ["revised text"]


@pytest.mark.parametrize("status", ["review", "approved"])
def test_review_edit_moves_parked_draft_back_to_new(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """Editing inside `review --status <parked>` must requeue, not leave the
    edited draft in a status directory that post() publishes without review."""
    _set_status_dirs(workflow_module, tmp_path)
    parked = workflow_module.TWEETS_DIR / status / "edited.yml"
    workflow_module.TweetDraft(text="original", quality_score=4).save(parked)

    answers = iter(["edit", "revised text"])
    monkeypatch.setattr(
        workflow_module,
        "Prompt",
        SimpleNamespace(ask=lambda *args, **kwargs: next(answers)),
    )

    workflow_module.review(
        auto_approve=False, show_context=False, dry_run=False, status=status
    )

    queued = workflow_module.NEW_DIR / parked.name
    assert queued.exists()
    assert not parked.exists()
    edited = workflow_module.TweetDraft.load(queued)
    assert edited.text == "revised text"
    assert edited.quality_score is None


def test_review_status_approved_auto_approve_keeps_the_draft(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    parked = workflow_module.APPROVED_DIR / "already-approved.yml"
    workflow_module.TweetDraft(
        text="fine",
        quality_score=3,
        scored_digest=workflow_module.draft_content_digest("fine"),
    ).save(parked)

    monkeypatch.setattr(
        workflow_module,
        "verify_draft",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reuse score")),
    )

    workflow_module.review(
        auto_approve=True, show_context=False, dry_run=False, status="approved"
    )

    assert parked.exists()


def test_move_draft_to_same_directory_keeps_the_draft(
    workflow_module: Any, tmp_path: Path
) -> None:
    """Moving to the directory a draft is already in must not delete it.

    `review --status approved` can approve a draft that already sits in
    approved/; a self-move used to save over the source and then unlink it.
    """
    _set_status_dirs(workflow_module, tmp_path)
    path = workflow_module.APPROVED_DIR / "already-approved.yml"
    workflow_module.TweetDraft(text="keep me").save(path)

    moved = workflow_module.move_draft(path, "approved")

    assert moved == path
    assert path.exists()
    assert workflow_module.TweetDraft.load(path).text == "keep me"


def test_outbound_gate_scans_thread_segments(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanned: list[tuple[str, str, Path]] = []

    def allow(text: str, channel: str, workspace: Path) -> bool:
        scanned.append((text, channel, workspace))
        return True

    monkeypatch.setattr(workflow_module, "guard_outbound", allow)

    allowed = workflow_module._outbound_allowed(
        workflow_module.TweetDraft(text="main", thread=["follow one", "follow two"])
    )

    assert allowed is True
    assert scanned == [
        ("main\nfollow one\nfollow two", "twitter", workflow_module.AGENT_DIR)
    ]


def test_quarantine_permanent_reply_failure_keeps_transient_failure_approved(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "reply.yml"
    draft = workflow_module.TweetDraft(
        text="A useful reply",
        type="reply",
        in_reply_to="4242",
    )
    draft.save(approved_path)

    moved = workflow_module._quarantine_permanent_reply_failure(
        approved_path,
        draft,
        RuntimeError("503 Service Unavailable"),
    )

    assert moved is False
    assert approved_path.exists()
    assert not (workflow_module.REJECTED_DIR / approved_path.name).exists()


def test_trusted_user_autopost_quarantines_permanent_reply_failure(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="Please respond.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id=None,
    )
    user = SimpleNamespace(
        id="7",
        username="ErikBjare",
        public_metrics={"followers_count": 1},
    )

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError(
                "403 Forbidden: Reply to this conversation is not allowed because "
                "you have not been mentioned or otherwise engaged by the author"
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
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)
    monkeypatch.setattr(
        workflow_module,
        "process_tweet",
        lambda *a, **k: (
            EvalResult("respond", 100, 100),
            Response("A useful reply", "reply", False, None),
        ),
    )
    monkeypatch.setattr(workflow_module, "save_to_cache", lambda *a, **k: None)
    monkeypatch.setattr(
        workflow_module, "is_trusted_user", lambda username: username == "ErikBjare"
    )
    monkeypatch.setattr(
        workflow_module, "_check_for_duplicate_replies_internal", lambda draft: {}
    )
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])
    monkeypatch.setattr(
        workflow_module, "load_twitter_client", lambda *a, **k: PostingClient()
    )

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="mentions",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert drafts_generated == 0
    assert list(workflow_module.NEW_DIR.glob("*")) == []
    rejected_paths = list(workflow_module.REJECTED_DIR.glob("*.yml"))
    assert len(rejected_paths) == 1
    rejected = workflow_module.TweetDraft.load(rejected_paths[0])
    assert rejected.text == "A useful reply"
    assert "Permanent Twitter reply failure" in rejected.reject_reason


@pytest.mark.parametrize("post_succeeds", [False, True])
@pytest.mark.parametrize("style_passed", [True, False])
def test_trusted_user_autopost_persists_posting_outcome(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_succeeds: bool,
    style_passed: bool,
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

    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="Please respond.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id=None,
    )
    user = SimpleNamespace(
        id="7",
        username="ErikBjare",
        public_metrics={"followers_count": 1},
    )

    class PostingClient:
        def create_tweet(self, *args: Any, **kwargs: Any) -> Any:
            if post_succeeds:
                return SimpleNamespace(data={"id": "9001"})
            raise RuntimeError("503 Service Unavailable")

    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="999")),
    )
    monkeypatch.setattr(
        workflow_module, "should_evaluate_tweet", lambda *a, **k: (True, "")
    )
    monkeypatch.setattr(workflow_module, "is_reply_restricted", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)
    monkeypatch.setattr(
        workflow_module,
        "process_tweet",
        lambda *a, **k: (
            EvalResult("respond", 100, 100),
            Response("A useful reply", "reply", False, None),
        ),
    )
    monkeypatch.setattr(workflow_module, "save_to_cache", lambda *a, **k: None)
    monkeypatch.setattr(
        workflow_module, "is_trusted_user", lambda username: username == "ErikBjare"
    )
    monkeypatch.setattr(
        workflow_module, "_check_for_duplicate_replies_internal", lambda draft: {}
    )
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])
    monkeypatch.setattr(
        workflow_module, "load_twitter_client", lambda *a, **k: PostingClient()
    )
    monkeypatch.setattr(workflow_module, "_git_commit_posted", lambda *a: None)
    reviews = []

    def review(draft):
        reviews.append(draft)
        return style_passed, SimpleNamespace(
            criteria_results={
                "Natural writing style": SimpleNamespace(
                    passed=style_passed, notes="style verdict"
                )
            },
            recommendation="approve" if style_passed else "revise",
            improvements=[],
        )

    monkeypatch.setattr(workflow_module, "verify_draft", review)

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="mentions",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert len(reviews) == 1
    if not style_passed:
        assert drafts_generated == 1
        assert list(workflow_module.POSTED_DIR.glob("*.yml")) == []
        assert len(list(workflow_module.REVIEW_DIR.glob("*.yml"))) == 1
        return
    assert drafts_generated == (0 if post_succeeds else 1)
    new_paths = list(workflow_module.NEW_DIR.glob("*.yml"))
    posted_paths = list(workflow_module.POSTED_DIR.glob("*.yml"))
    if post_succeeds:
        assert new_paths == []
        assert len(posted_paths) == 1
        saved = workflow_module.TweetDraft.load(posted_paths[0])
        assert saved.posted_id == "9001"
        assert isinstance(saved.posted_at, datetime)
        assert saved.posted_at.date() == datetime.now().date()
    else:
        assert posted_paths == []
        assert len(new_paths) == 1
        saved = workflow_module.TweetDraft.load(new_paths[0])
        assert saved.posted_id is None
        assert saved.posted_at is None
    assert saved.text == "A useful reply"
    assert list(workflow_module.REJECTED_DIR.glob("*.yml")) == []


def test_reply_restricted_tweet_still_evaluated_and_cached(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply-restricted tweet is evaluated and cached, not discarded wholesale.

    Regression for the P1 finding on gptme/gptme-contrib#1893: the Basic-tier
    gate must not drop the item before process_tweet()/save_to_cache(), otherwise
    surface-interesting.py and the evaluation cache lose those items.
    """
    _set_status_dirs(workflow_module, tmp_path)

    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="An interesting unmentioned tweet long enough to pass the prefilter.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id=None,
    )
    user = SimpleNamespace(
        id="7",
        username="someone",
        public_metrics={"followers_count": 1},
    )

    calls: list[dict[str, Any]] = []
    cache_calls: list[Any] = []
    gate_calls: list[dict[str, Any]] = []

    def fake_process_tweet(data: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(action="ignore", relevance=1, priority=1), None

    def fake_gate(tweet: Any, *args: Any, **kwargs: Any) -> bool:
        gate_calls.append(kwargs)
        return True

    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(
            data=SimpleNamespace(id="999", username="TimeToBuildBob")
        ),
    )
    monkeypatch.setattr(
        workflow_module, "should_evaluate_tweet", lambda *a, **k: (True, "")
    )
    monkeypatch.setattr(workflow_module, "is_reply_restricted", fake_gate)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "process_tweet", fake_process_tweet)
    monkeypatch.setattr(
        workflow_module, "save_to_cache", lambda *a, **k: cache_calls.append(a)
    )

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="home timeline",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert calls == [{"allow_reply": False}]
    assert cache_calls, "evaluation must still be written to the cache"
    assert drafts_generated == 0
    # The gate must be driven by the resolved account identity, not a stub.
    assert gate_calls
    assert gate_calls[0]["own_username"] == "TimeToBuildBob"
    assert str(gate_calls[0]["own_user_id"]) == "999"


@pytest.mark.parametrize("status", ["new", "approved", "review", "posted", "rejected"])
def test_reply_restricted_tweet_standalone_response_still_drafted(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """A cached standalone conversion must not bypass the blocked-reply policy."""
    _set_status_dirs(workflow_module, tmp_path)

    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="An interesting unmentioned tweet long enough to pass the prefilter.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id=None,
    )
    user = SimpleNamespace(
        id="7",
        username="someone",
        public_metrics={"followers_count": 1},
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

    monkeypatch.setattr(
        workflow_module,
        "process_tweet",
        lambda *a, **k: (
            EvalResult("respond", 100, 100),
            Response("A standalone take.", "tweet", False, None),
        ),
    )
    monkeypatch.setattr(workflow_module, "save_to_cache", lambda *a, **k: None)
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet, tweet],
        [user],
        source="home timeline",
        client=object(),
        times=2,
        dry_run=False,
        max_drafts=10,
    )

    assert drafts_generated == 0
    assert not list(workflow_module.NEW_DIR.glob("*.yml"))

    # A previous-policy standalone response in cache is rejected too.
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: True)
    monkeypatch.setattr(
        workflow_module.EvaluationResponse,
        "from_dict",
        staticmethod(lambda data: SimpleNamespace(**data)),
        raising=False,
    )
    monkeypatch.setattr(
        workflow_module.TweetResponse,
        "from_dict",
        staticmethod(lambda data: SimpleNamespace(**data)),
        raising=False,
    )
    monkeypatch.setattr(
        workflow_module,
        "load_from_cache",
        lambda *a, **k: (
            {"action": "respond", "relevance": 100, "priority": 100},
            {
                "text": "A standalone take.",
                "type": "tweet",
                "thread_needed": False,
                "follow_up": None,
            },
        ),
    )
    assert (
        workflow_module.process_timeline_tweets(
            [tweet],
            [user],
            source="home timeline",
            client=object(),
            times=1,
            dry_run=False,
            max_drafts=10,
        )
        == 0
    )


@pytest.mark.parametrize("response_type", ["reply", "quote"])
def test_reply_restricted_reply_response_suppressed_and_cached(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response_type: str,
) -> None:
    """A model that ignores the standalone constraint must not create a reply/quote draft.

    The Basic-tier 403 covers quotes as well as replies.
    """
    _set_status_dirs(workflow_module, tmp_path)

    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="An interesting unmentioned tweet long enough to pass the prefilter.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id=None,
    )
    user = SimpleNamespace(
        id="7",
        username="someone",
        public_metrics={"followers_count": 1},
    )

    cache_calls: list[Any] = []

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
        lambda *a, **k: (
            SimpleNamespace(action="respond", relevance=100, priority=100),
            SimpleNamespace(
                text="A response that would 403.",
                type=response_type,
                thread_needed=False,
                follow_up=None,
            ),
        ),
    )
    monkeypatch.setattr(
        workflow_module, "save_to_cache", lambda *a, **k: cache_calls.append(a)
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="home timeline",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert drafts_generated == 0
    assert list(workflow_module.NEW_DIR.glob("*.yml")) == []
    assert list(workflow_module.REJECTED_DIR.glob("*.yml")) == []
    # The evaluation is still cached; only the undeliverable reply is dropped.
    assert cache_calls
    assert cache_calls[0][2] is None


def test_process_cached_tweet_skips_conversation_read(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="A previously evaluated tweet with enough text to pass filtering.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4000",
    )
    user = SimpleNamespace(
        id="7",
        username="someone",
        public_metrics={"followers_count": 1},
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
        lambda *a, **k: ({"action": "ignore"}, None),
    )
    monkeypatch.setattr(
        workflow_module.EvaluationResponse,
        "from_dict",
        lambda *a, **k: SimpleNamespace(action="ignore", relevance=1, priority=1),
        raising=False,
    )

    def unexpected_conversation_read(*args: Any, **kwargs: Any) -> list[Any]:
        raise AssertionError("cached tweets must not trigger conversation reads")

    monkeypatch.setattr(
        workflow_module, "get_conversation_thread", unexpected_conversation_read
    )

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="mentions",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert drafts_generated == 0


def test_process_cached_response_restores_persisted_thread_without_read(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        id="4242",
        author_id="7",
        text="A previously evaluated tweet with enough text to pass filtering.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4000",
    )
    user = SimpleNamespace(
        id="7",
        username="someone",
        public_metrics={"followers_count": 1},
    )
    thread_context = [
        {
            "id": "4000",
            "author": "root-author",
            "text": "Original thread post",
        }
    ]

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
        workflow_module, "load_cached_thread_context", lambda *a, **k: thread_context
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
        lambda *a, **k: Response("Cached reply", "reply", False, None),
        raising=False,
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda *a, **k: False)

    def unexpected_conversation_read(*args: Any, **kwargs: Any) -> list[Any]:
        raise AssertionError("persisted context must keep cache hits read-free")

    monkeypatch.setattr(
        workflow_module, "get_conversation_thread", unexpected_conversation_read
    )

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
    assert draft.context["original_tweet"]["thread_context"] == thread_context


def test_cached_response_without_context_fetches_once_and_upgrades_cache(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        id="4242",
        author_id="7",
        text="A legacy cached tweet with enough text to pass filtering successfully.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4000",
    )
    user = SimpleNamespace(
        id="7", username="someone", public_metrics={"followers_count": 1}
    )
    thread_context = [{"id": "4000", "author": "root", "text": "Root post"}]
    cache_updates: list[tuple[Any, ...]] = []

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
        workflow_module, "load_cached_thread_context", lambda *a, **k: None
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
        lambda *a, **k: Response("Cached reply", "reply", False, None),
        raising=False,
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda *a, **k: False)
    monkeypatch.setattr(
        workflow_module,
        "get_conversation_thread",
        lambda client, tweet_id, *, fallback_conversation_id: thread_context,
    )
    monkeypatch.setattr(
        workflow_module,
        "save_to_cache",
        lambda *args, **kwargs: cache_updates.append((*args, kwargs)),
    )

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
    assert len(cache_updates) == 1
    assert cache_updates[0][0] == "4242"
    assert cache_updates[0][3] == thread_context


def test_legacy_context_backfill_failure_does_not_abort_cycle(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        id="4242",
        author_id="7",
        text="A legacy cached tweet with enough text to pass filtering successfully.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4000",
    )
    user = SimpleNamespace(
        id="7", username="someone", public_metrics={"followers_count": 1}
    )
    cache_updates: list[tuple[Any, ...]] = []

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
        workflow_module, "load_cached_thread_context", lambda *a, **k: None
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
        lambda *a, **k: Response("Cached reply", "reply", False, None),
        raising=False,
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda *a, **k: False)

    def fail_conversation_read(*a: Any, **k: Any) -> list[Any]:
        raise RuntimeError("transient Twitter API error")

    monkeypatch.setattr(
        workflow_module, "get_conversation_thread", fail_conversation_read
    )
    monkeypatch.setattr(
        workflow_module,
        "save_to_cache",
        lambda *args, **kwargs: cache_updates.append((*args, kwargs)),
    )

    # A transient backfill failure must not abort processing — the draft
    # should still be generated (without thread context).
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
    # save_to_cache must NOT be called when the backfill failed
    assert len(cache_updates) == 0


def test_legacy_context_backfill_empty_result_is_not_persisted(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        id="4242",
        author_id="7",
        text="A legacy cached tweet with enough text to pass filtering successfully.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4000",
    )
    user = SimpleNamespace(
        id="7", username="someone", public_metrics={"followers_count": 1}
    )
    cache_updates: list[tuple[Any, ...]] = []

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
        workflow_module, "load_cached_thread_context", lambda *a, **k: None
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
        lambda *a, **k: Response("Cached reply", "reply", False, None),
        raising=False,
    )
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda *a, **k: False)
    # get_conversation_thread swallows both "nothing found" and internal
    # errors into an empty list — simulate that here (no exception raised).
    monkeypatch.setattr(workflow_module, "get_conversation_thread", lambda *a, **k: [])
    monkeypatch.setattr(
        workflow_module,
        "save_to_cache",
        lambda *args, **kwargs: cache_updates.append((*args, kwargs)),
    )

    # An empty backfill result must not be persisted as a completed migration —
    # doing so would permanently skip the retry without ever attaching context.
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
    assert len(cache_updates) == 0
    draft_paths = list(workflow_module.NEW_DIR.glob("*.yml"))
    assert len(draft_paths) == 1
    draft = workflow_module.TweetDraft.load(draft_paths[0])
    assert "thread_context" not in draft.context["original_tweet"]


def test_process_new_tweet_fetches_thread_by_tweet_id(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    tweet = SimpleNamespace(
        id="4242",
        author_id="7",
        text="A new tweet with enough text to pass the cheap prefilter successfully.",
        created_at=datetime.now(timezone.utc),
        public_metrics={},
        conversation_id="4000",
    )
    user = SimpleNamespace(
        id="7",
        username="someone",
        public_metrics={"followers_count": 1},
    )
    conversation_reads: list[str] = []

    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(id="999")),
    )
    monkeypatch.setattr(
        workflow_module, "should_evaluate_tweet", lambda *a, **k: (True, "")
    )
    monkeypatch.setattr(workflow_module, "is_reply_restricted", lambda *a, **k: False)
    monkeypatch.setattr(workflow_module, "is_tweet_cached", lambda *a, **k: False)

    def record_conversation_read(
        client: Any, tweet_id: str, *, fallback_conversation_id: str
    ) -> list[Any]:
        conversation_reads.append(f"{tweet_id}:{fallback_conversation_id}")
        return []

    monkeypatch.setattr(
        workflow_module, "get_conversation_thread", record_conversation_read
    )
    monkeypatch.setattr(
        workflow_module,
        "process_tweet",
        lambda data, **k: (
            SimpleNamespace(action="ignore", relevance=1, priority=1),
            None,
        ),
    )
    monkeypatch.setattr(workflow_module, "save_to_cache", lambda *a, **k: None)

    drafts_generated = workflow_module.process_timeline_tweets(
        [tweet],
        [user],
        source="mentions",
        client=object(),
        times=1,
        dry_run=False,
        max_drafts=10,
    )

    assert drafts_generated == 0
    assert conversation_reads == ["4242:4000"]


def test_conversation_lookup_failure_falls_back_to_canonical_conversation_id(
    workflow_module: Any,
) -> None:
    search_queries: list[str] = []

    class Client:
        def get_tweet(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("transient lookup failure")

        def search_recent_tweets(self, **kwargs: Any) -> Any:
            search_queries.append(kwargs["query"])
            return SimpleNamespace(data=None)

    thread = workflow_module.get_conversation_thread(
        Client(), "4242", fallback_conversation_id="4000"
    )

    assert thread == []
    assert search_queries == ["conversation_id:4000"]


def test_find_live_duplicate_reply_ids_matches_own_replies(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *args, **kwargs: SimpleNamespace(
            data=SimpleNamespace(username="TestBotUser")
        ),
    )
    monkeypatch.setattr(
        workflow_module,
        "get_conversation_thread",
        lambda *args, **kwargs: [
            {"id": "9001", "author": "TestBotUser", "replied_to_id": "4242"},
            {"id": "9002", "author": "someoneelse", "replied_to_id": "4242"},
            {"id": "9003", "author": "TestBotUser", "replied_to_id": "1111"},
        ],
    )

    duplicate_ids = workflow_module._find_live_duplicate_reply_ids(object(), "4242")

    assert duplicate_ids == ["9001"]


def test_find_live_duplicate_reply_ids_returns_empty_without_identity(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *args, **kwargs: SimpleNamespace(data=None),
    )
    monkeypatch.setattr(
        workflow_module,
        "get_conversation_thread",
        lambda *args, **kwargs: [
            {"id": "9001", "author": "TestBotUser", "replied_to_id": "4242"},
        ],
    )

    duplicate_ids = workflow_module._find_live_duplicate_reply_ids(object(), "4242")

    assert duplicate_ids == []


def test_is_reply_restricted_everyone(workflow_module: Any) -> None:
    tweet = SimpleNamespace(reply_settings="everyone")
    assert workflow_module.is_reply_restricted(tweet) is False


def test_is_reply_restricted_none_treated_as_open(workflow_module: Any) -> None:
    tweet = SimpleNamespace(reply_settings=None)
    assert workflow_module.is_reply_restricted(tweet) is False


def test_is_reply_restricted_missing_attribute_treated_as_open(
    workflow_module: Any,
) -> None:
    tweet = SimpleNamespace()
    assert workflow_module.is_reply_restricted(tweet) is False


def test_is_reply_restricted_following(workflow_module: Any) -> None:
    tweet = SimpleNamespace(reply_settings="following")
    assert workflow_module.is_reply_restricted(tweet) is True


def test_is_reply_restricted_mentioned_users(workflow_module: Any) -> None:
    tweet = SimpleNamespace(reply_settings="mentionedUsers")
    assert workflow_module.is_reply_restricted(tweet) is True


def test_is_reply_restricted_unmentioned_timeline_tweet_basic_tier(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)
    tweet = SimpleNamespace(reply_settings="everyone", text="WSJ just reported this.")
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="rohanpaul_ai"
        )
        is True
    )
    assert "not mentioned" in workflow_module.reply_restriction_reason(tweet)


def test_is_reply_restricted_mentioned_in_text_is_open(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)
    tweet = SimpleNamespace(
        reply_settings="everyone", text="cc @timetobuildbob what do you think?"
    )
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="someone"
        )
        is False
    )


def test_is_reply_restricted_text_mention_with_empty_entities_mentions_is_open(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty entities.mentions list must not hide a literal @handle in the text.

    The timeline API always returns an ``entities`` dict with a (possibly empty)
    ``mentions`` key, so a metadata-only branch would never reach the text
    fallback and would wrongly block a tweet that does mention the account.
    """
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)
    tweet = SimpleNamespace(
        reply_settings="everyone",
        text="cc @timetobuildbob what do you think?",
        entities={"mentions": []},
    )
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="someone"
        )
        is False
    )


def test_is_reply_restricted_handle_prefix_is_not_a_mention_with_empty_entities(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text fallback keeps its exact-boundary guard even with entities present."""
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)
    tweet = SimpleNamespace(
        reply_settings="everyone",
        text="cc @TimeToBuildBobExtra what do you think?",
        entities={"mentions": []},
    )
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="someone"
        )
        is True
    )


def test_is_reply_restricted_from_mentions_skips_mention_gate(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workflow_module, "is_trusted_user", lambda username: False)
    tweet = SimpleNamespace(reply_settings="everyone", text="no handle here")
    assert (
        workflow_module.is_reply_restricted(
            tweet,
            from_mentions=True,
            own_username="TimeToBuildBob",
            author_username="someone",
        )
        is False
    )


def test_is_reply_restricted_trusted_author_requires_engagement(
    workflow_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location(
        "trusted_users_under_test", REPO_ROOT / "scripts/twitter/trusted_users.py"
    )
    assert spec and spec.loader
    trusted_users = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trusted_users)
    monkeypatch.setattr(
        workflow_module, "is_trusted_user", trusted_users.is_trusted_user
    )
    tweet = SimpleNamespace(reply_settings="everyone", text="shipped a thing")
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="ErikBjare"
        )
        is True
    )
    tweet.entities = {"mentions": [{"username": "TimeToBuildBob"}]}
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="ErikBjare"
        )
        is False
    )


@pytest.mark.parametrize(
    "metadata",
    [
        {"in_reply_to_user_id": "42"},
        {"entities": {"mentions": [{"username": "TimeToBuildBob"}]}},
    ],
)
def test_is_reply_restricted_metadata_confirmed_engagement(
    workflow_module: Any, metadata: dict[str, Any]
) -> None:
    tweet = SimpleNamespace(reply_settings="everyone", text="thanks!", **metadata)
    assert (
        workflow_module.is_reply_restricted(
            tweet,
            own_username="TimeToBuildBob",
            own_user_id=42,
            author_username="someone",
        )
        is False
    )


@pytest.mark.parametrize("text", ["cc @TimeToBuildBobExtra", "TimeToBuildBob is cool"])
def test_is_reply_restricted_handle_is_not_a_mention(
    workflow_module: Any, text: str
) -> None:
    tweet = SimpleNamespace(reply_settings="everyone", text=text)
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="someone"
        )
        is True
    )


@pytest.mark.parametrize(
    "metadata",
    [
        {"entities": {"mentions": [{"username": "TimeToBuildBob"}]}},
        {"text": "hi @TimeToBuildBob"},
    ],
)
def test_mentioned_users_allows_confirmed_timeline_mention(
    workflow_module: Any, metadata: dict[str, Any]
) -> None:
    tweet = SimpleNamespace(reply_settings="mentionedUsers", **metadata)
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="someone"
        )
        is False
    )


def test_is_reply_restricted_unknown_own_username_stays_open(
    workflow_module: Any,
) -> None:
    tweet = SimpleNamespace(reply_settings="everyone", text="no handle here")
    assert (
        workflow_module.is_reply_restricted(tweet, author_username="someone") is False
    )


def test_restricted_reply_settings_still_win_over_mention(
    workflow_module: Any,
) -> None:
    tweet = SimpleNamespace(reply_settings="following", text="hi @timetobuildbob")
    assert (
        workflow_module.is_reply_restricted(
            tweet, own_username="TimeToBuildBob", author_username="someone"
        )
        is True
    )
    assert workflow_module.reply_restriction_reason(tweet) == "reply_settings=following"


def test_is_reply_restricted_mentioned_users_from_mentions(
    workflow_module: Any,
) -> None:
    # When the tweet came from get_users_mentions, Bob was mentioned and can reply
    tweet = SimpleNamespace(reply_settings="mentionedUsers")
    assert workflow_module.is_reply_restricted(tweet, from_mentions=True) is False


def test_is_reply_restricted_verified(workflow_module: Any) -> None:
    tweet = SimpleNamespace(reply_settings="verified")
    assert workflow_module.is_reply_restricted(tweet) is True


def test_is_reply_restricted_subscribers(workflow_module: Any) -> None:
    tweet = SimpleNamespace(reply_settings="subscribers")
    assert workflow_module.is_reply_restricted(tweet) is True


# ── Tweet length validation ──────────────────────────────────────────────────


def test_count_tweet_chars_plain_text(workflow_module: Any) -> None:
    assert workflow_module.count_tweet_chars("Hello world!") == len("Hello world!")


def test_count_tweet_chars_url_counts_as_23(workflow_module: Any) -> None:
    long_url = "https://example.com/" + "x" * 100
    text = f"Look at this {long_url}"
    expected = len("Look at this ") + 23
    assert workflow_module.count_tweet_chars(text) == expected


def test_count_tweet_chars_exactly_280(workflow_module: Any) -> None:
    text = "a" * 280
    assert workflow_module.count_tweet_chars(text) == 280
    assert workflow_module.count_tweet_chars(text) <= workflow_module.TWITTER_MAX_CHARS


def test_count_tweet_chars_over_limit(workflow_module: Any) -> None:
    text = "a" * 281
    assert workflow_module.count_tweet_chars(text) == 281
    assert workflow_module.count_tweet_chars(text) > workflow_module.TWITTER_MAX_CHARS


def test_count_tweet_chars_long_url_reduces_count(workflow_module: Any) -> None:
    long_url = "https://" + "x" * 300
    assert workflow_module.count_tweet_chars(long_url) == 23


def test_validate_draft_length_passes_under_limit(workflow_module: Any) -> None:
    draft = workflow_module.TweetDraft(text="Short tweet", type="tweet")
    assert workflow_module._validate_draft_length(draft) == []


def test_validate_draft_length_fails_over_limit(workflow_module: Any) -> None:
    over_text = "a" * 281
    draft = workflow_module.TweetDraft(text=over_text, type="tweet")
    violations = workflow_module._validate_draft_length(draft)
    assert len(violations) == 1
    snippet, count = violations[0]
    assert count == 281
    # snippet has "..." appended only when > 60 chars
    assert snippet.rstrip(".") in over_text


def test_validate_draft_length_checks_thread(workflow_module: Any) -> None:
    draft = workflow_module.TweetDraft(
        text="Fine tweet",
        type="thread",
        thread=["Also fine", "b" * 281],
    )
    violations = workflow_module._validate_draft_length(draft)
    assert len(violations) == 1
    _, count = violations[0]
    assert count == 281


def test_count_tweet_chars_url_trailing_punctuation(workflow_module: Any) -> None:
    """Trailing punctuation after a URL should NOT be counted as part of the URL.

    Twitter's t.co shortener strips trailing punctuation, so a URL followed
    by a period, comma, paren, etc. still counts as 23 chars.
    """
    url = "https://example.com/article"
    text = f"Read {url}."
    # Without the trailing-punct fix: url = "https://example.com/article." (24 chars weighted)
    # With the fix:                   url = "https://example.com/article"   (23 chars weighted)
    weighted = workflow_module.count_tweet_chars(text)
    expected = len("Read ") + 23 + 1  # "Read " + URL(23) + "."
    assert weighted == expected, f"Got {weighted}, expected {expected}"

    # Also test comma, closing paren, exclamation mark
    text2 = f"See {url}, amazing!"
    weighted2 = workflow_module.count_tweet_chars(text2)
    assert weighted2 < len(text2), "Punctuation after URL should not inflate count"


# ── Quote-tweet capability ──────────────────────────────────────────────────


def test_quote_tweet_id_round_trip(workflow_module: Any) -> None:
    draft = workflow_module.TweetDraft(
        text="Taking issue with this take.",
        type="quote",
        quote_tweet_id="999888777",
    )
    data = draft.to_dict()
    assert data["quote_tweet_id"] == "999888777"
    assert data["type"] == "quote"

    restored = workflow_module.TweetDraft.from_dict(data)
    assert restored.quote_tweet_id == "999888777"
    assert restored.type == "quote"
    assert restored.text == "Taking issue with this take."


def test_from_dict_reads_legacy_quote_field(workflow_module: Any) -> None:
    # Manually-authored draft files may use the shorter ``quote`` key.
    draft = workflow_module.TweetDraft.from_dict(
        {"text": "Quoting this", "type": "quote", "quote": "12345"}
    )
    assert draft.quote_tweet_id == "12345"


def test_to_dict_omits_quote_when_unset(workflow_module: Any) -> None:
    # Backward compatibility: plain drafts must not gain a quote key.
    draft = workflow_module.TweetDraft(text="Hello", type="tweet")
    data = draft.to_dict()
    assert "quote_tweet_id" not in data
    restored = workflow_module.TweetDraft.from_dict(data)
    assert restored.quote_tweet_id is None


def test_create_tweet_kwargs_quote_precedence_over_reply(workflow_module: Any) -> None:
    # Twitter v2 forbids combining reply + quote, so a quote must be posted
    # standalone (quote_tweet_id set, in_reply_to dropped) even if both are set.
    draft = workflow_module.TweetDraft(
        text="My take",
        type="quote",
        in_reply_to="111",
        quote_tweet_id="222",
    )
    kwargs = workflow_module._create_tweet_kwargs(draft)
    assert kwargs["text"] == "My take"
    assert kwargs["quote_tweet_id"] == "222"
    assert "in_reply_to_tweet_id" not in kwargs
    assert kwargs["user_auth"] is False


def test_create_tweet_kwargs_reply_path(workflow_module: Any) -> None:
    draft = workflow_module.TweetDraft(text="A reply", type="reply", in_reply_to="555")
    kwargs = workflow_module._create_tweet_kwargs(draft)
    assert kwargs["in_reply_to_tweet_id"] == "555"
    assert "quote_tweet_id" not in kwargs


def test_create_tweet_kwargs_standalone(workflow_module: Any) -> None:
    draft = workflow_module.TweetDraft(text="Just a tweet", type="tweet")
    kwargs = workflow_module._create_tweet_kwargs(draft)
    assert kwargs["in_reply_to_tweet_id"] is None
    assert "quote_tweet_id" not in kwargs


def test_thread_followups_stay_replies(workflow_module: Any, tmp_path: Path) -> None:
    # _post_tweet_with_thread must keep posting follow-ups as replies (never
    # quote), so a quoted thread does not break into disconnected tweets.
    client_calls: list[dict] = []

    class _FakeClient:
        def create_tweet(self, **kwargs):
            client_calls.append(kwargs)
            return SimpleNamespace(data={"id": f"resp{len(client_calls)}"})

    draft = workflow_module.TweetDraft(
        text="Main",
        type="quote",
        quote_tweet_id="777",
        thread=["follow-up one", "follow-up two"],
    )
    workflow_module._post_tweet_with_thread(_FakeClient(), draft, "first")
    assert len(client_calls) == 2
    for call in client_calls:
        assert call["in_reply_to_tweet_id"] is not None
        assert "quote_tweet_id" not in call


def test_thread_context_reads_one_page_of_ten(workflow_module: Any) -> None:
    """Thread context is billed per returned post; keep the default to one small page.

    At 3 pages of 100 it was ~76% of the X read spend and hit the $55 monthly
    cap in 18 days (2026-10).
    """
    searches: list[dict[str, Any]] = []

    class FakeClient:
        def get_tweet(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("offline")

        def search_recent_tweets(self, **kwargs: Any) -> Any:
            searches.append(kwargs)
            tweet = SimpleNamespace(
                id=str(len(searches)),
                author_id="1",
                text="t",
                created_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
                conversation_id="c1",
                in_reply_to_user_id=None,
                referenced_tweets=None,
                public_metrics={},
            )
            return SimpleNamespace(
                data=[tweet], includes={}, meta={"next_token": "more"}
            )

    workflow_module.get_conversation_thread(
        FakeClient(), "123", fallback_conversation_id="c1"
    )
    assert len(searches) == 1
    assert searches[0]["max_results"] == 10


def test_live_duplicate_guard_preserves_search_depth(workflow_module, monkeypatch):
    """A reply beyond the cheap context window must still prevent a second post."""
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **k: SimpleNamespace(data=SimpleNamespace(username="TestBotUser")),
    )
    posts = [
        {"id": str(i), "author": "someoneelse", "replied_to_id": "4242"}
        for i in range(10)
    ] + [{"id": "9001", "author": "TestBotUser", "replied_to_id": "4242"}]
    calls = []

    def conversation(client, tweet_id, max_pages=1, max_tweets_per_page=10):
        calls.append((tweet_id, max_pages, max_tweets_per_page))
        return posts[: max_pages * max_tweets_per_page]

    monkeypatch.setattr(workflow_module, "get_conversation_thread", conversation)
    assert workflow_module._find_live_duplicate_reply_ids(object(), "4242") == ["9001"]
    assert calls == [("4242", 3, 100)]


@pytest.mark.parametrize("command", ["post", "auto"])
@pytest.mark.parametrize("blocked_stage", ["identity", "original", "search"])
def test_budget_exhaustion_defers_reply_without_posting(
    workflow_module, tmp_path, monkeypatch, command, blocked_stage
):
    """A blocked live lookup is unknown, not proof that no reply exists."""
    _set_status_dirs(workflow_module, tmp_path)
    approved = workflow_module.APPROVED_DIR / "reply.yml"
    workflow_module.TweetDraft(
        text="A useful reply", type="reply", in_reply_to="4242"
    ).save(approved)
    posted = []
    identity_calls = []
    budget_error = type("DailyReadLimitReached", (Exception,), {})
    monkeypatch.setattr(
        workflow_module, "DailyReadLimitReached", budget_error, raising=False
    )

    def identity(*args, **kwargs):
        identity_calls.append(1)
        # auto() also reads identity before starting the posting phase.
        if blocked_stage == "identity" and (
            command == "post" or len(identity_calls) > 1
        ):
            raise budget_error("daily budget exhausted")
        return SimpleNamespace(data=SimpleNamespace(id="me", username="bob"))

    class Client:
        def get_home_timeline(self, **kwargs):
            return SimpleNamespace(data=None)

        def get_tweet(self, *args, **kwargs):
            if blocked_stage == "original":
                raise budget_error("daily budget exhausted")
            return SimpleNamespace(data=None)

        def search_recent_tweets(self, **kwargs):
            if blocked_stage == "search":
                raise budget_error("daily budget exhausted")
            return SimpleNamespace(data=None)

        def create_tweet(self, **kwargs):
            posted.append(kwargs)
            return SimpleNamespace(data={"id": "9001"})

    monkeypatch.setattr(workflow_module, "cached_get_me", identity)
    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda **kw: Client())
    monkeypatch.setattr(workflow_module, "_validate_draft_urls", lambda draft: [])
    monkeypatch.setattr(workflow_module, "_validate_draft_length", lambda draft: [])
    monkeypatch.setattr(workflow_module, "_git_commit_posted", lambda *a: None)
    if command == "post":
        workflow_module.post(False, True, None, 1, False)
    else:
        workflow_module.auto(None, False, True, False, 1, 1, True, False)
    assert posted == []
    assert approved.exists()  # retryable, not rejected as a known duplicate
    assert list(workflow_module.REJECTED_DIR.iterdir()) == []


@pytest.mark.parametrize("publisher", ["post", "auto"])
def test_publisher_requeues_approval_that_predates_style_review(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    publisher: str,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    approved_path = workflow_module.APPROVED_DIR / "old-style.yml"
    draft = workflow_module.TweetDraft(
        text="One point — another point.", quality_score=3
    )
    draft.save(approved_path)
    data = yaml.safe_load(approved_path.read_text())
    # The pre-style policy digest was text + NUL + thread, without a revision.
    import hashlib

    data["scored_digest"] = hashlib.sha256((draft.text + "\x00").encode()).hexdigest()[
        :16
    ]
    approved_path.write_text(yaml.safe_dump(data))
    posts: list[Any] = []
    client = SimpleNamespace(
        create_tweet=lambda **kw: posts.append(kw),
        get_home_timeline=lambda **kw: SimpleNamespace(data=None),
    )
    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda **kw: client)
    monkeypatch.setattr(
        workflow_module,
        "cached_get_me",
        lambda *a, **kw: SimpleNamespace(data=SimpleNamespace(id="me", username="bob")),
    )
    if publisher == "post":
        workflow_module.post(
            dry_run=False, yes=True, draft_id=None, max_posts=1, skip_url_check=True
        )
    else:
        workflow_module.auto(
            list_id=None,
            auto_approve=True,
            post_approved=True,
            dry_run=False,
            max_tweets=1,
            max_drafts=1,
            skip_mentions=True,
            skip_timeline=False,
        )
    assert posts == []
    assert not approved_path.exists()
    replacement = workflow_module.TweetDraft.load(
        workflow_module.NEW_DIR / approved_path.name
    )
    assert replacement.quality_score is None
    assert replacement.text == draft.text


@pytest.mark.parametrize("destination", [None, "approved"])
@pytest.mark.parametrize("digest", [None, "", "old-policy-digest"])
def test_saving_or_moving_an_old_review_does_not_launder_its_digest(
    workflow_module: Any, tmp_path: Path, destination: str | None, digest: str | None
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    path = workflow_module.NEW_DIR / "old.yml"
    draft = workflow_module.TweetDraft(
        text="Old reviewed text", quality_score=3, scored_digest=digest
    )
    draft.save(path)
    if destination:
        path = workflow_module.move_draft(path, destination)
    assert workflow_module.TweetDraft.load(path).scored_digest == digest


def _save_review_draft(module: Any, name: str, created: datetime, **kwargs) -> Path:
    """Write a review/ draft as if it had been parked at ``created``.

    Age is measured from the file (parking time), so the mtime is stamped to
    match: ``save_draft(..., "review")`` writes the file when the draft is
    parked.
    """
    path: Path = module.REVIEW_DIR / name
    draft = module.TweetDraft(text="Parked draft", **kwargs)
    draft.created_at = created
    draft.save(path)
    _stamp_mtime(path, created)
    return path


def _stamp_mtime(path: Path, when: datetime) -> None:
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))


def test_expire_review_drafts_rejects_stale_with_reason_and_keeps_fresh(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    now = datetime(2026, 11, 25, 12, 0)
    stale = _save_review_draft(
        workflow_module,
        "reply_old.yml",
        datetime(2026, 11, 15, 0, 21),
        type="reply",
        in_reply_to="1",
        quality_score=2,
    )
    unscored = _save_review_draft(
        workflow_module, "tweet_unscored.yml", datetime(2026, 10, 4, 9, 0)
    )
    fresh = _save_review_draft(
        workflow_module, "tweet_fresh.yml", datetime(2026, 11, 23, 3, 0)
    )

    expired, remaining = workflow_module.expire_review_drafts(7, now=now)

    assert (expired, remaining) == (2, 1)
    assert fresh.exists()
    assert not stale.exists() and not unscored.exists()
    reason = workflow_module.TweetDraft.load(
        workflow_module.REJECTED_DIR / stale.name
    ).reject_reason
    assert "quality_score 2/3" in reason and "limit 7d" in reason
    assert "unscored" in (
        workflow_module.TweetDraft.load(
            workflow_module.REJECTED_DIR / unscored.name
        ).reject_reason
    )


def test_expire_review_drafts_accepts_timezone_aware_times(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    _save_review_draft(
        workflow_module,
        "tweet_aware.yml",
        datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc),
    )
    _save_review_draft(workflow_module, "tweet_naive.yml", datetime(2026, 10, 1))
    now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)

    assert workflow_module.expire_review_drafts(0, now=now) == (0, 2)
    assert workflow_module.expire_review_drafts(7, now=now) == (2, 0)


def test_expire_review_drafts_ages_from_parking_not_creation(
    workflow_module: Any, tmp_path: Path
) -> None:
    """A requeued draft keeps created_at, so age must come from the file."""
    _set_status_dirs(workflow_module, tmp_path)
    now = datetime(2026, 11, 25, 12, 0)
    requeued = _save_review_draft(
        workflow_module, "reply_requeued.yml", datetime(2026, 10, 1)
    )
    # Parked (written) just now, despite the old creation time.
    _stamp_mtime(requeued, datetime(2026, 11, 24, 12, 0))

    assert workflow_module.expire_review_drafts(7, now=now) == (0, 1)
    assert requeued.exists()


def test_expire_review_drafts_ignores_a_refreshed_mtime(
    workflow_module: Any, tmp_path: Path
) -> None:
    """The recorded parking stamp, not mtime, decides expiry.

    A touch/copy/restore of the file rewrites mtime; the draft keeps its own
    parked_at, so the clock is not silently restarted.
    """
    _set_status_dirs(workflow_module, tmp_path)
    now = datetime(2026, 11, 25, 12, 0)
    stale = _save_review_draft(workflow_module, "tweet_old.yml", datetime(2026, 10, 1))
    # Parked on 2026-10-01, but the file was touched today.
    draft = workflow_module.TweetDraft.load(stale)
    draft.parked_at = datetime(2026, 10, 1)
    draft.save(stale)
    _stamp_mtime(stale, now)

    assert workflow_module.expire_review_drafts(7, now=now) == (1, 0)
    assert not stale.exists()
    moved = workflow_module.REJECTED_DIR / stale.name
    reason = workflow_module.TweetDraft.load(moved).reject_reason
    assert "parked in review/ 5" in reason and "(limit 7d)" in reason


def test_parking_a_draft_records_its_parking_time(
    workflow_module: Any, tmp_path: Path
) -> None:
    """save_draft()/move_draft() into review/ stamp parked_at in the draft."""
    _set_status_dirs(workflow_module, tmp_path)
    before = datetime.now()
    parked = workflow_module.save_draft(
        workflow_module.TweetDraft(text="Parked draft"), "review"
    )
    stamp = workflow_module.TweetDraft.load(parked).parked_at
    assert stamp is not None and stamp >= before

    requeued = workflow_module.move_draft(parked, "new")
    assert workflow_module.TweetDraft.load(requeued).parked_at is not None
    back = workflow_module.move_draft(requeued, "review")
    assert workflow_module.TweetDraft.load(back).parked_at is not None


def test_expire_review_drafts_continues_past_a_draft_that_fails(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    stuck = _save_review_draft(workflow_module, "tweet_a.yml", datetime(2026, 10, 1))
    other = _save_review_draft(workflow_module, "tweet_b.yml", datetime(2026, 10, 1))
    broken = workflow_module.REVIEW_DIR / "tweet_c.yml"
    broken.write_text("- not a draft\n")
    parked_mtime = stuck.stat().st_mtime
    real_move = workflow_module.move_draft

    def move(path: Path, new_status: str) -> Path:
        if path == stuck:
            raise PermissionError("read-only rejected dir")
        moved: Path = real_move(path, new_status)
        return moved

    monkeypatch.setattr(workflow_module, "move_draft", move)

    result = workflow_module.expire_review_drafts(7, now=datetime(2026, 11, 25))

    assert result == (1, 2)
    # A failed move leaves the draft in review/ with its parking time intact,
    # so the next cycle retries instead of restarting the expiry clock.
    assert stuck.exists() and broken.exists()
    assert stuck.stat().st_mtime == parked_mtime
    assert (workflow_module.REJECTED_DIR / other.name).exists()


def test_expire_review_drafts_counts_a_moved_draft_as_expired_when_stamping_fails(
    workflow_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post-move failure must not report the draft as still parked.

    Once move_draft() has unlinked the review/ file the draft is out of the
    queue, so a failed reason stamp cannot leave it counted as remaining: no
    later cycle revisits rejected/, and the count would hide the loss.
    """
    _set_status_dirs(workflow_module, tmp_path)
    path = _save_review_draft(workflow_module, "tweet_a.yml", datetime(2026, 10, 1))
    real_load = workflow_module.TweetDraft.load

    def load(target: Path) -> Any:
        if target.parent == workflow_module.REJECTED_DIR:
            raise OSError("disk full while stamping the reason")
        return real_load(target)

    monkeypatch.setattr(workflow_module.TweetDraft, "load", staticmethod(load))

    result = workflow_module.expire_review_drafts(7, now=datetime(2026, 11, 25))

    assert result == (1, 0)
    assert not path.exists()
    assert (workflow_module.REJECTED_DIR / path.name).exists()


@pytest.mark.parametrize(
    ("configured", "expired"),
    [
        (None, True),
        ("0", False),
        # A non-integer value must not abort the cycle; the default applies.
        ("7 days", True),
    ],
)
def test_auto_reads_review_expiry_from_env_at_run_time(
    workflow_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    expired: bool,
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    stale = _save_review_draft(workflow_module, "tweet_old.yml", datetime(2020, 1, 1))
    # Set after import, as load_dotenv() in cli() does.
    if configured is None:
        monkeypatch.delenv("TWITTER_REVIEW_EXPIRY_DAYS", raising=False)
    else:
        monkeypatch.setenv("TWITTER_REVIEW_EXPIRY_DAYS", configured)
    client = SimpleNamespace(get_home_timeline=lambda **kw: SimpleNamespace(data=None))
    monkeypatch.setattr(workflow_module, "load_twitter_client", lambda **kw: client)
    monkeypatch.setattr(workflow_module, "cached_get_me", lambda *a, **kw: None)

    workflow_module.auto(
        list_id=None,
        auto_approve=False,
        post_approved=False,
        dry_run=False,
        max_tweets=1,
        max_drafts=1,
        skip_mentions=True,
        skip_timeline=False,
    )

    assert stale.exists() is not expired


def test_expire_review_drafts_dry_run_and_disabled_move_nothing(
    workflow_module: Any, tmp_path: Path
) -> None:
    _set_status_dirs(workflow_module, tmp_path)
    now = datetime(2026, 11, 25, 12, 0)
    stale = _save_review_draft(
        workflow_module, "tweet_old.yml", datetime(2026, 10, 1, 0, 0)
    )

    # A dry run moves nothing, so the draft still counts as parked: the summary
    # must not under-report the queue it left untouched.
    assert workflow_module.expire_review_drafts(7, dry_run=True, now=now) == (1, 1)
    assert stale.exists()
    assert workflow_module.expire_review_drafts(0, now=now) == (0, 1)
    assert stale.exists()
    assert list(workflow_module.REJECTED_DIR.iterdir()) == []
