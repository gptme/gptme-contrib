"""A post on X with a picture: ``twitter.py post --media`` and ``twitter.py login``.

The rule behind most of these: a post must never fail or go out twice because of its
picture.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

# Reuse the stubbed-module loader + fixture from the URL-guard tests (tests/ is
# not a package, so load it by path).
_spec = importlib.util.spec_from_file_location(
    "test_twitter_post_url_guard",
    Path(__file__).resolve().parent / "test_twitter_post_url_guard.py",
)
assert _spec and _spec.loader
_guard = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("test_twitter_post_url_guard", _guard)
_spec.loader.exec_module(_guard)
twitter_module = _guard.twitter_module  # fixture


class Refused(Exception):
    """Stands in for tweepy.BadRequest and tweepy.Forbidden."""


@pytest.fixture
def x(twitter_module: Any, monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
    """A fake X. ``refuse``: errors for the next calls to create_tweet, in order."""
    fake = SimpleNamespace(tweets=[], uploads=[], printed=[], refuse=[], scanned=[])
    fake.png = tmp_path / "a.png"
    fake.png.write_bytes(b"\x89PNG")

    def create_tweet(**kwargs):
        fake.tweets.append(kwargs)
        if fake.refuse and (error := fake.refuse.pop(0)):
            raise error
        return SimpleNamespace(data={"id": "42"})

    def upload(client, path, alt):
        fake.uploads.append((path, alt))
        return "777"

    t = twitter_module
    errors = SimpleNamespace(BadRequest=Refused, Forbidden=Refused)
    monkeypatch.setattr(sys.modules["x_media"], "tweepy", errors)
    monkeypatch.setattr(t, "POST_DEDUP_DIR", tmp_path / "dedup")
    monkeypatch.setattr(t, "validate_urls_in_text", lambda text: [])
    monkeypatch.setattr(t, "_require_safe_outbound", fake.scanned.append)
    monkeypatch.setattr(sys.modules["x_media"], "upload_picture", upload)
    monkeypatch.setattr(
        t,
        "load_twitter_client",
        lambda **kw: SimpleNamespace(create_tweet=create_tweet),
    )
    monkeypatch.setattr(
        t, "console", SimpleNamespace(print=lambda s, **kw: fake.printed.append(s))
    )
    monkeypatch.delenv("TWITTER_ACCOUNT", raising=False)

    def post(text="hello", **kw):
        t.post(text, None, False, media=str(fake.png), alt="A chart", **kw)

    fake.post = post
    return fake


def _media(fake) -> list:
    return [tweet.get("media_ids") for tweet in fake.tweets]


def test_picture_goes_out_with_the_post(x) -> None:
    x.post()
    assert _media(x) == [["777"]]
    assert x.uploads == [(x.png, "A chart")]
    assert all("A chart" in text for text in x.scanned)  # the description is public too


def _failing_upload(twitter_module, monkeypatch) -> None:
    def fail(*args):
        raise twitter_module.PictureError("X answered 403")

    monkeypatch.setattr(sys.modules["x_media"], "upload_picture", fail)


def test_failed_upload_posts_nothing_unless_optional(
    twitter_module, x, monkeypatch, capsys
) -> None:
    _failing_upload(twitter_module, monkeypatch)
    with pytest.raises(SystemExit):
        x.post()
    assert x.tweets == []
    x.post(media_optional=True)  # and the failed try was not recorded as a post
    assert _media(x) == [None]
    assert capsys.readouterr().err == "Left out the picture: X answered 403\n"


def test_refused_with_the_picture_goes_out_without_it(x, capsys) -> None:
    x.refuse = [Refused("400 Bad Request\nYour media IDs are invalid.")]
    x.post(media_optional=True)
    assert _media(x) == [["777"], None]
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("Left out the picture: ") and "IDs are invalid" in line


def test_refused_with_the_picture_is_an_error_unless_optional(x) -> None:
    x.refuse = [Refused("400")]
    with pytest.raises(Refused):
        x.post()
    assert len(x.tweets) == 1


def test_unclear_failure_is_never_tried_again(x) -> None:
    """After a timeout the post may exist."""
    x.refuse = [TimeoutError("read timed out")]
    with pytest.raises(TimeoutError):
        x.post(media_optional=True)
    assert len(x.tweets) == 1


def test_error_of_the_second_try_does_not_carry_the_first(x) -> None:
    """The announcer takes a refusal in the output for "no tweet exists, try again"."""
    x.refuse = [Refused("400"), TimeoutError("read timed out")]
    with pytest.raises(TimeoutError) as exc:
        x.post(media_optional=True)
    assert exc.value.__context__ is None and exc.value.__cause__ is None


def test_duplicate_is_refused_before_anything_is_uploaded(twitter_module, x) -> None:
    x.post()
    with pytest.raises(SystemExit) as exc:
        x.post()
    assert exc.value.code == twitter_module.POST_DUPLICATE_EXIT_CODE
    assert len(x.uploads) == 1


@pytest.mark.parametrize(
    "options",
    [{"media": "a.png"}, {"alt": "A chart"}, {"media": "a.png", "alt": ""}],
)
def test_picture_and_description_need_each_other(twitter_module, x, options) -> None:
    with pytest.raises(SystemExit):
        twitter_module.post("hello", None, False, **options)
    assert x.tweets == [] and x.uploads == []


# --- the upload itself -----------------------------------------------------


@pytest.fixture
def api(twitter_module: Any, monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
    """x_media with recorded requests; ``answers`` maps an endpoint to (status, body)."""
    module = sys.modules["x_media"]
    fake = SimpleNamespace(module=module, sent=[], answers={}, png=tmp_path / "a.png")
    fake.png.write_bytes(b"\x89PNG")
    fake.client = SimpleNamespace(bearer_token="token", _use_user_auth=False)
    monkeypatch.setattr(
        module,
        "tweepy",
        SimpleNamespace(
            OAuth2BearerHandler=lambda token: SimpleNamespace(
                apply_auth=lambda: f"bearer {token}"
            )
        ),
    )

    def post(url, json, auth, timeout):
        fake.sent.append((url, json, auth))
        answer = fake.answers.get(url.rsplit("/", 1)[1], (200, '{"data":{"id":"9"}}'))
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, response._content = answer[0], answer[1].encode()
        return response

    monkeypatch.setattr(module.requests, "post", post)
    fake.upload = lambda alt="A chart": module.upload_picture(
        fake.client, fake.png, alt
    )
    return fake


def test_upload_sends_the_picture_then_its_description(api) -> None:
    assert api.upload() == "9"
    (url1, upload, auth), (url2, metadata, _) = api.sent
    assert url1 == "https://api.x.com/2/media/upload" and auth == "bearer token"
    assert base64.b64decode(upload["media"]) == b"\x89PNG"
    assert upload["media_category"] == "tweet_image"
    assert url2 == "https://api.x.com/2/media/metadata"
    assert metadata == {"id": "9", "metadata": {"alt_text": {"text": "A chart"}}}


@pytest.mark.parametrize("endpoint", ["upload", "metadata"])
@pytest.mark.parametrize(
    "answer",
    [
        (403, json.dumps({"title": "Forbidden", "missing_scopes": ["media"]})),
        (429, "Too Many Requests"),
        (200, "<html>"),
        (200, '{"errors": []}'),
        requests.ConnectTimeout("timed out"),
    ],
)
def test_every_failure_is_a_picture_error(api, endpoint, answer) -> None:
    api.answers[endpoint] = answer
    with pytest.raises(api.module.PictureError) as exc:
        api.upload()
    # Not to be mistaken for a refused post by release_announce.py.
    assert "tweepy" not in str(exc.value) and "\n" not in str(exc.value)


def test_old_login_is_told_what_to_do(api) -> None:
    api.answers["upload"] = (403, "{}")
    with pytest.raises(api.module.PictureError, match="twitter.py login"):
        api.upload()


def test_unusable_picture_is_not_sent(api) -> None:
    with pytest.raises(api.module.PictureError, match="characters"):
        api.upload("x" * 1001)
    api.png.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
    with pytest.raises(api.module.PictureError, match="up to 5 MB"):
        api.upload()
    api.png = api.png.with_suffix(".svg")
    with pytest.raises(api.module.PictureError, match="only"):
        api.upload()
    assert api.sent == []


# --- a new login -----------------------------------------------------------


@pytest.mark.parametrize(
    ("account", "saved"), [("gptmeorg", True), ("ErikBjare", False)]
)
def test_login_replaces_the_saved_one_only_for_the_right_account(
    twitter_module: Any, monkeypatch: pytest.MonkeyPatch, tmp_path, account, saved
) -> None:
    t = twitter_module
    asked: list[dict] = []
    stored: list[dict] = []

    class Handler:
        def __init__(self, **kw) -> None:
            asked.append(kw)

        def get_authorization_url(self) -> str:
            return "https://x.com/i/oauth2/authorize?state=s"

        def fetch_token(self, authorization_response) -> dict:
            return {"access_token": "new", "refresh_token": "r", "expires_in": 7200}

    class Client:
        def __init__(self, *args, **kw) -> None:
            pass

        def get_me(self, user_auth: bool):
            return SimpleNamespace(data=SimpleNamespace(username=account))

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("TWITTER_ACCOUNT", "gptmeorg")
    for name in ("BEARER_TOKEN", "CLIENT_ID", "CLIENT_SECRET"):
        monkeypatch.setenv(f"TWITTER_{name}", "x")
    monkeypatch.delenv("TWITTER_OAUTH_CALLBACK_FILE", raising=False)
    monkeypatch.setattr(t, "install_read_meter", lambda: None)

    def environment() -> None:  # a saved login that still works
        monkeypatch.setenv("TWITTER_EXPECTED_USERNAME", "gptmeorg")
        monkeypatch.setenv("TWITTER_OAUTH2_ACCESS_TOKEN", "old")
        monkeypatch.setenv("TWITTER_OAUTH2_REFRESH_TOKEN", "old")
        monkeypatch.setenv("TWITTER_OAUTH2_EXPIRES_AT", "2999-01-01T00:00:00+00:00")

    monkeypatch.setattr(t, "_load_environment", environment)
    monkeypatch.setattr(t.tweepy, "OAuth2UserHandler", Handler, raising=False)
    monkeypatch.setattr(t.tweepy, "Client", Client)
    monkeypatch.setattr(
        t,
        "run_oauth_callback",
        lambda **kw: ("c", "https://localhost:9876/callback?state=s&code=c"),
    )

    def save(tokens, **kw) -> bool:
        stored.append(tokens)
        return True

    monkeypatch.setattr(t, "save_tokens_to_env", save)

    if saved:
        t.login()
    else:
        with pytest.raises(SystemExit):
            t.login()
    assert "media" in asked[0]["scope"]
    assert [tokens["TWITTER_OAUTH2_ACCESS_TOKEN"] for tokens in stored] == (
        ["new"] if saved else []
    )


@pytest.mark.parametrize("expected", [None, ""])
def test_login_needs_to_know_which_account_is_the_right_one(
    twitter_module: Any, monkeypatch: pytest.MonkeyPatch, expected
) -> None:
    t = twitter_module
    printed: list[str] = []
    monkeypatch.delenv("TWITTER_ACCOUNT", raising=False)
    monkeypatch.delenv("TWITTER_EXPECTED_USERNAME", raising=False)
    if expected is not None:
        monkeypatch.setenv("TWITTER_EXPECTED_USERNAME", expected)
    for name in ("BEARER_TOKEN", "CLIENT_ID", "CLIENT_SECRET"):
        monkeypatch.setenv(f"TWITTER_{name}", "x")
    monkeypatch.setattr(t, "install_read_meter", lambda: None)
    monkeypatch.setattr(t, "_load_environment", lambda: None)
    monkeypatch.setattr(
        t, "console", SimpleNamespace(print=lambda s, **kw: printed.append(s))
    )

    def handler(**kw) -> None:
        raise AssertionError("asked X for a login")

    monkeypatch.setattr(t.tweepy, "OAuth2UserHandler", handler, raising=False)
    with pytest.raises(SystemExit):
        t.login()
    assert "TWITTER_EXPECTED_USERNAME" in printed[-1]
