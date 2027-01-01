"""Twitter commands that failed must exit with 1, and say what is missing."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def _load(name: str) -> Any:
    """Load a sibling test module by path (tests/ is not a package)."""
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parent / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


twitter_module = _load("test_twitter_post_url_guard").twitter_module  # fixture


def _tweet(tweet_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=tweet_id,
        text=f"tweet {tweet_id}",
        author_id=1,
        conversation_id=1,
        created_at=datetime(2027, 1, 1, 12, tweet_id, tzinfo=timezone.utc),
        public_metrics=dict.fromkeys(
            ("like_count", "retweet_count", "reply_count", "quote_count"), 0
        ),
        referenced_tweets=None,
    )


class FakeX:
    """Knows every user except ``nobody``. ``pages``: answers to successive searches."""

    def __init__(self) -> None:
        self.pages: list[Any] = []
        self.tweet: Any = _tweet(1)
        self.list_data: Any = {"id": "9", "name": "L"}

    def get_user(self, username: str) -> SimpleNamespace:
        return SimpleNamespace(
            data=None if username == "nobody" else SimpleNamespace(id=5)
        )

    def follow_user(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(data={"following": True})

    def create_list(self, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(data=self.list_data)

    def add_list_member(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(data={"is_member": True})

    def get_tweet(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        if isinstance(self.tweet, Exception):
            raise self.tweet
        return SimpleNamespace(data=self.tweet, includes=None)

    def search_recent_tweets(self, **kwargs: Any) -> Any:
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page


@pytest.fixture
def x(twitter_module: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    client = FakeX()
    printed: list[str] = []
    monkeypatch.setattr(twitter_module, "load_twitter_client", lambda **kw: client)
    monkeypatch.setattr(twitter_module, "_get_user_auth", lambda client: False)
    monkeypatch.setattr(
        twitter_module,
        "console",
        SimpleNamespace(print=lambda *a, **kw: printed.append(" ".join(map(str, a)))),
    )

    def run(command: str, *args: Any) -> tuple[int, str]:
        printed.clear()
        try:
            getattr(twitter_module, command)(*args)
        except SystemExit as e:
            return int(e.code or 0), "\n".join(printed)
        return 0, "\n".join(printed)

    return SimpleNamespace(client=client, run=run)


@pytest.mark.parametrize("dry_run", [False, True])
def test_follow(x: Any, dry_run: bool) -> None:
    assert x.run("follow", ("a", "nobody"), dry_run)[0] == 1
    assert x.run("follow", ("a", "b"), dry_run)[0] == 0


def test_list_add(x: Any) -> None:
    assert x.run("list_add", "9", ("a", "nobody"))[0] == 1
    assert x.run("list_add", "9", ("a",))[0] == 0


def test_create_list_names_the_members_it_could_not_add(x: Any) -> None:
    code, out = x.run("create_list", "L", None, None, ("a", "nobody"))
    assert code == 1
    assert "list-add 9 --user nobody" in out
    assert x.run("create_list", "L", None, None, ("a",))[0] == 0
    x.client.list_data = None
    assert x.run("create_list", "L", None, None, ())[0] == 1


@pytest.mark.parametrize("tweet", [None, RuntimeError("429")])
def test_thread_without_the_tweet(x: Any, tweet: Any) -> None:
    x.client.tweet = tweet
    assert x.run("thread", "1", 10, 1, False, False)[0] == 1


@pytest.mark.parametrize("structure", [False, True])
def test_thread_says_when_replies_are_missing(x: Any, structure: bool) -> None:
    def page(tweet_id: int, **meta: str) -> SimpleNamespace:
        return SimpleNamespace(data=[_tweet(tweet_id)], includes=None, meta=meta)

    # The second page fails: show the first, then say that it isn't everything.
    x.client.pages = [page(2, next_token="n"), RuntimeError("429")]
    code, out = x.run("thread", "1", 10, 5, False, structure)
    assert code == 1
    assert "tweet 2" in out
    assert "Incomplete" in out.splitlines()[-1]

    # The page limit was asked for, so it is a note and no failure.
    x.client.pages = [page(2, next_token="n")]
    code, out = x.run("thread", "1", 10, 1, False, structure)
    assert code == 0
    assert "--max-pages" in out

    x.client.pages = [page(2, next_token="n"), page(3)]
    code, out = x.run("thread", "1", 10, 5, False, structure)
    assert code == 0
    assert "tweet 3" in out
    assert "Incomplete" not in out
    assert "--max-pages" not in out
