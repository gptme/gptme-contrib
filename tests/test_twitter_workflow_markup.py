"""Regression tests for Rich markup escaping in scripts/twitter/workflow.py."""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import sys
import types
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / "scripts" / "twitter" / "workflow.py"
_MISSING = object()


def _make_pkg(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__path__ = []
    return mod


def _load_workflow_with_real_rich() -> tuple[Any, dict[str, Any]]:
    class _Operation:
        def complete(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _MetricsCollector:
        def start_operation(self, *args: Any, **kwargs: Any) -> _Operation:
            return _Operation()

    monitoring_stub: Any = types.ModuleType("gptmail.communication_utils.monitoring")
    monitoring_stub.MetricsCollector = _MetricsCollector
    monitoring_stub.get_logger = lambda *args, **kwargs: logging.getLogger(
        "twitter-markup-test"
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

    def _passthrough_decorator(*args: Any, **kwargs: Any) -> Any:
        def _decorator(func: Any) -> Any:
            return func

        return _decorator

    def _group_decorator(*args: Any, **kwargs: Any) -> Any:
        def _decorator(func: Any) -> Any:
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
                "style": SimpleNamespace(
                    passed=True, notes="ok [/bold] [dim]note[/dim]"
                )
            },
            recommendation="approve",
            improvements=["keep [/yellow] [bold]brackets[/bold]"],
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

    spec = importlib.util.spec_from_file_location(
        "twitter_workflow_markup_under_test", WORKFLOW_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, original_modules


@pytest.fixture
def workflow_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Any, Console, dict[str, Path]], None, None]:
    module, original_modules = _load_workflow_with_real_rich()
    console = Console(record=True, width=200)
    monkeypatch.setattr(module, "console", console)

    dirs: dict[str, Path] = {}
    for attr, name in [
        ("NEW_DIR", "new"),
        ("REVIEW_DIR", "review"),
        ("APPROVED_DIR", "approved"),
        ("REJECTED_DIR", "rejected"),
        ("POSTED_DIR", "posted"),
    ]:
        d = tmp_path / name
        d.mkdir()
        monkeypatch.setattr(module, attr, d)
        dirs[name] = d

    try:
        yield module, console, dirs
    finally:
        for name, orig in original_modules.items():
            if orig is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = orig


def test_list_command_preserves_brackets_and_type(workflow_env: Any) -> None:
    wf, console, dirs = workflow_env
    draft = wf.TweetDraft(
        text="Check [bold]feature[/bold] and [/cyan] closing tag",
        type="tweet",
    )
    draft.save(dirs["new"] / "draft_1.yml")

    wf.list_command(status="new")
    output = console.export_text()
    assert "[tweet]" in output
    assert "[bold]feature[/bold]" in output
    assert "[/cyan]" in output


def test_reject_escapes_reason_markup(workflow_env: Any) -> None:
    wf, console, dirs = workflow_env
    draft = wf.TweetDraft(text="hello", type="tweet")
    draft.save(dirs["new"] / "draft_rej.yml")

    wf.reject(draft_id="draft_rej", reason="bad [/yellow] [bold]reason[/bold]")
    output = console.export_text()
    assert "bad [/yellow] [bold]reason[/bold]" in output


def test_edit_escapes_original_and_new_text(workflow_env: Any) -> None:
    wf, console, dirs = workflow_env
    draft = wf.TweetDraft(text="old [/cyan] [red]text[/red]", type="tweet")
    draft.save(dirs["new"] / "draft_edit.yml")

    wf.edit(draft_id="draft_edit", new_text="new [/cyan] [green]text[/green]")
    output = console.export_text()
    assert "old [/cyan] [red]text[/red]" in output
    assert "new [/cyan] [green]text[/green]" in output


def test_review_escapes_draft_context_duplicates_and_notes(
    workflow_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf, console, dirs = workflow_env
    posted_dup_path = dirs["posted"] / "dup_posted.yml"
    posted_dup = wf.TweetDraft(
        text="posted dup [/red] [bold]x[/bold]",
        type="reply",
        in_reply_to="12345",
    )
    posted_dup.save(posted_dup_path)

    approved_dup_path = dirs["approved"] / "dup_approved.yml"
    approved_dup = wf.TweetDraft(
        text="approved dup [/yellow] [bold]y[/bold]",
        type="reply",
        in_reply_to="12345",
    )
    approved_dup.save(approved_dup_path)

    monkeypatch.setattr(
        wf,
        "_check_for_duplicate_replies_internal",
        lambda _draft: {
            "posted": [posted_dup_path],
            "approved": [approved_dup_path],
        },
    )

    draft = wf.TweetDraft(
        text="draft [/white] [bold]body[/bold]",
        type="reply",
        in_reply_to="12345",
        context={
            "original_tweet": {
                "author": "alice",
                "text": "orig [/white] [red]tweet[/red]",
            },
            "evaluation": {
                "relevance": 90,
                "priority": 80,
                "reasoning": "because [/blue] [italic]good[/italic]",
            },
        },
    )
    draft.save(dirs["new"] / "draft_rev.yml")

    wf.review(
        status="new",
        auto_approve=False,
        show_context=True,
        dry_run=True,
    )
    output = console.export_text()
    assert "posted dup [/red] [bold]x[/bold]" in output
    assert "approved dup [/yellow] [bold]y[/bold]" in output
    assert "draft [/white] [bold]body[/bold]" in output
    assert "orig [/white] [red]tweet[/red]" in output
    assert "because [/blue] [italic]good[/italic]" in output
    assert "ok [/bold] [dim]note[/dim]" in output
    assert "keep [/yellow] [bold]brackets[/bold]" in output


def test_post_dry_run_escapes_draft_text(workflow_env: Any) -> None:
    wf, console, dirs = workflow_env
    draft = wf.TweetDraft(
        text="posting [/white] [bold]now[/bold]",
        type="tweet",
    )
    draft.save(dirs["approved"] / "draft_post.yml")

    wf.post(dry_run=True, yes=False)
    output = console.export_text()
    assert "posting [/white] [bold]now[/bold]" in output


def test_process_timeline_tweets_dry_run_escapes_tweet_and_draft_text(
    workflow_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @dataclass
    class _Eval:
        action: str = "respond"
        relevance: int = 90
        priority: int = 80

    @dataclass
    class _Resp:
        text: str = "reply [/white] [bold]draft[/bold]"
        type: str = "reply"
        thread_needed: bool = False
        follow_up: str | None = None

    wf, console, _dirs = workflow_env
    monkeypatch.setattr(wf, "TWEETS_DIR", tmp_path)
    monkeypatch.setattr(wf, "should_evaluate_tweet", lambda _text: (True, ""))
    monkeypatch.setattr(wf, "is_reply_restricted", lambda *a, **kw: False)
    monkeypatch.setattr(wf, "_pm_defers", lambda *a, **kw: False)
    monkeypatch.setattr(wf, "is_tweet_cached", lambda _tid: False)
    monkeypatch.setattr(wf, "save_to_cache", lambda *a, **kw: None)
    monkeypatch.setattr(wf, "process_tweet", lambda *a, **kw: (_Eval(), _Resp()))

    tweet = SimpleNamespace(
        id=999,
        author_id=42,
        text="incoming [/white] [red]tweet[/red]",
        created_at=datetime(2026, 12, 27, tzinfo=timezone.utc),
        public_metrics={},
    )
    user = SimpleNamespace(
        id=42,
        username="alice",
        public_metrics={"followers_count": 100},
    )

    wf.process_timeline_tweets(
        tweets=[tweet],
        users=[user],
        source="timeline",
        client=None,
        dry_run=True,
    )
    output = console.export_text()
    assert "incoming [/white] [red]tweet[/red]" in output
    assert "reply [/white] [bold]draft[/bold]" in output
