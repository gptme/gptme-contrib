"""Tests that Bluesky CLI commands do not parse user/post text or errors as Rich markup."""

from __future__ import annotations

import importlib.util
import sys
import types
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from rich.console import Console


def _load_bluesky_module():
    if "atproto" not in sys.modules:
        atproto_stub = types.ModuleType("atproto")
        atproto_stub.Client = MagicMock  # type: ignore[attr-defined]
        atproto_stub.client_utils = types.SimpleNamespace(TextBuilder=MagicMock)  # type: ignore[attr-defined]
        atproto_stub.models = types.SimpleNamespace(  # type: ignore[attr-defined]
            AppBskyFeedDefs=types.SimpleNamespace(PostView=object),
            AppBskyFeedGetAuthorFeed=types.SimpleNamespace(Response=object),
        )
        sys.modules["atproto"] = atproto_stub

    script_path = Path(__file__).parent.parent / "scripts" / "bluesky" / "bluesky.py"
    spec = importlib.util.spec_from_file_location("bluesky_cli", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bluesky = _load_bluesky_module()


def _make_post(
    text: str, display_name: str = "Alice", handle: str = "alice.bsky.social"
):
    return SimpleNamespace(
        uri="at://did:plc:abc/app.bsky.feed.post/123",
        author=SimpleNamespace(display_name=display_name, handle=handle),
        record=SimpleNamespace(text=text, created_at="2026-12-27T12:00:00Z"),
        like_count=0,
        reply_count=0,
        repost_count=0,
    )


@pytest.mark.parametrize(
    "payload",
    [
        "closing [/usr] tag",
        "[bold]literal brackets[/bold]",
        "keep :fire: literal",
    ],
)
def test_display_post_preserves_text_and_author(payload: str, monkeypatch) -> None:
    out = StringIO()
    monkeypatch.setattr(bluesky, "console", Console(file=out, width=200))

    post = _make_post(text=payload, display_name=f"User {payload}")
    bluesky.display_post(post)

    rendered = out.getvalue()
    assert f"Post: {payload}" in rendered
    assert f"From: User {payload} (@alice.bsky.social)" in rendered


@pytest.mark.parametrize(
    "payload",
    [
        "closing [/usr] tag",
        "[red]literal[/red]",
        "keep :fire: literal",
    ],
)
def test_replies_preserves_text_and_author(payload: str, monkeypatch) -> None:
    out = StringIO()
    monkeypatch.setattr(bluesky, "console", Console(file=out, width=200))

    reply = SimpleNamespace(
        reason="reply",
        uri="at://did:plc:abc/app.bsky.feed.post/456",
        indexed_at="2026-12-27T12:00:00Z",
        author=SimpleNamespace(
            displayName=f"Author {payload}", handle="bob.bsky.social"
        ),
        record=SimpleNamespace(text=payload, replyCount=0),
    )
    client = MagicMock()
    client.app.bsky.notification.list_notifications.return_value = SimpleNamespace(
        notifications=[reply]
    )
    monkeypatch.setattr(bluesky, "load_bluesky_client", lambda: client)

    result = CliRunner().invoke(bluesky.cli, ["replies"])

    assert result.exit_code == 0, result.exception
    rendered = out.getvalue()
    assert payload in rendered
    assert f"Author {payload} (@bob.bsky.social)" in rendered


@pytest.mark.parametrize("thread_flag", [[], ["--thread"]])
def test_post_preserves_markup_and_emoji(thread_flag: list[str], monkeypatch) -> None:
    out = StringIO()
    monkeypatch.setattr(bluesky, "console", Console(file=out, width=200))

    payload = "check [/usr] and [bold]tags[/bold] :fire:"
    client = MagicMock()
    client.me = SimpleNamespace(did="did:plc:me", handle="me.bsky.social")
    client.com.atproto.repo.create_record.return_value = SimpleNamespace(
        uri="at://did:plc:me/app.bsky.feed.post/789", cid="bafy123"
    )
    monkeypatch.setattr(bluesky, "load_bluesky_client", lambda: client)

    result = CliRunner().invoke(bluesky.cli, ["post", *thread_flag, payload])

    assert result.exit_code == 0, result.exception
    assert payload in out.getvalue()


def test_feed_error_with_closing_tag_does_not_crash(monkeypatch) -> None:
    out = StringIO()
    monkeypatch.setattr(bluesky, "console", Console(file=out, width=200))

    error_msg = "upstream returned bad [/tag] payload :fire:"
    client = MagicMock()
    client.app.bsky.feed.get_timeline.side_effect = RuntimeError(error_msg)
    monkeypatch.setattr(bluesky, "load_bluesky_client", lambda: client)

    result = CliRunner().invoke(bluesky.cli, ["feed"])

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert error_msg in out.getvalue()


def test_user_not_found_with_brackets(monkeypatch) -> None:
    out = StringIO()
    monkeypatch.setattr(bluesky, "console", Console(file=out, width=200))

    client = MagicMock()
    client.resolve_handle.side_effect = RuntimeError("not found")
    monkeypatch.setattr(bluesky, "load_bluesky_client", lambda: client)

    bad_handle = "bad[/handle]"
    result = CliRunner().invoke(bluesky.cli, ["user", bad_handle])

    assert result.exit_code == 1, result.exception
    assert bad_handle in out.getvalue()


def test_replies_with_a_bad_time_exits_with_1(monkeypatch) -> None:
    out = StringIO()
    monkeypatch.setattr(bluesky, "console", Console(file=out, width=200))
    monkeypatch.setattr(bluesky, "load_bluesky_client", MagicMock)

    result = CliRunner().invoke(bluesky.cli, ["replies", "--since", "soon"])

    assert result.exit_code == 1
    assert "Invalid time format" in out.getvalue()
