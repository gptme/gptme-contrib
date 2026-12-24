"""Upload one picture, with its description, for a post on X.

Tweepy uploads only with OAuth 1.0a keys. This calls the v2 endpoints directly, which
take the OAuth 2.0 login as well, if it was made with the scope ``media``. A login keeps
the scopes it was made with: one from before needs ``twitter.py login`` once.

https://docs.x.com/x-api/media/upload-media
https://docs.x.com/x-api/media/create-media-metadata
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import requests
import tweepy

API = "https://api.x.com/2/media"
SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
MAX_BYTES = 5 * 1024 * 1024
MAX_ALT = 1000
_TIMEOUT = (10, 60)  # connect, read


class PictureError(Exception):
    """The picture can't be used. Nothing was posted because of this call."""


def one_line(error: object) -> str:
    return " ".join(str(error).split())[:300]


def _call(client, endpoint: str, body: dict) -> str:
    """POST to a media endpoint; returns the media id in the answer."""
    # Not client.request(): it has no timeout and sleeps through a rate limit, and a
    # post must not wait for its picture.
    if getattr(client, "_use_user_auth", False):
        handler = tweepy.OAuth1UserHandler(
            client.consumer_key,
            client.consumer_secret,
            client.access_token,
            client.access_token_secret,
        )
    else:
        handler = tweepy.OAuth2BearerHandler(client.bearer_token)
    try:
        response = requests.post(
            f"{API}/{endpoint}", json=body, auth=handler.apply_auth(), timeout=_TIMEOUT
        )
    except requests.RequestException as exc:
        raise PictureError(f"media/{endpoint}: {one_line(exc)}") from exc
    if not response.ok:
        hint = ""
        if response.status_code in (401, 403):
            hint = " (a login without the scope 'media'? See: twitter.py login)"
        raise PictureError(
            f"media/{endpoint}: X answered {response.status_code}{hint}: "
            f"{one_line(response.text)}"
        )
    try:
        return str(response.json()["data"]["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise PictureError(f"media/{endpoint}: X's answer has no media id") from exc


def upload_picture(client, path: Path, alt: str) -> str:
    """Upload the picture and its description; returns the media id for the post.

    Raises PictureError if either fails: no picture goes out without a description.
    """
    if path.suffix.lower() not in SUFFIXES:
        raise PictureError(f"{path.name}: only {', '.join(sorted(SUFFIXES))}")
    if not alt.strip() or len(alt) > MAX_ALT:
        raise PictureError(f"the description needs 1 to {MAX_ALT} characters")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise PictureError(one_line(exc)) from exc
    if not 0 < len(content) <= MAX_BYTES:
        raise PictureError(f"{path.name}: {len(content)} bytes, X takes up to 5 MB")
    media = base64.b64encode(content).decode()
    media_id = _call(
        client, "upload", {"media": media, "media_category": "tweet_image"}
    )
    _call(
        client,
        "metadata",
        {"id": media_id, "metadata": {"alt_text": {"text": alt}}},
    )
    return media_id


def create_with_picture(
    client, tweet: dict, picture: tuple[Path, str] | None, optional: bool
):
    """Create the tweet with its picture, if it has one; if ``optional``, else without.

    The second attempt only follows a refusal (400 or 403), which means that no tweet
    exists. Anything unclear, such as a timeout, is raised: it may have been posted.
    """
    if picture is None:
        return client.create_tweet(**tweet)
    try:
        media_id = upload_picture(client, *picture)
    except PictureError as exc:
        if not optional:
            raise
        reason = str(exc)
    else:
        try:
            return client.create_tweet(**tweet, media_ids=[media_id])
        except (tweepy.BadRequest, tweepy.Forbidden) as exc:
            if not optional:
                raise
            reason = f"X refused the post with it: {one_line(exc)}"
    # Outside the ``except`` on purpose. An error from the second attempt would print
    # the first one along with it, and release_announce.py reads a refusal in the
    # output as "no tweet exists, try again".
    print(f"Left out the picture: {reason}", file=sys.stderr)
    return client.create_tweet(**tweet)
