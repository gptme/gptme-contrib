"""Match a reviewer login across GitHub's two App spellings (ErikBjare/bob#1663).

A GitHub App posts as ``slug[bot]`` over REST (``user.login``) and as ``slug``
over GraphQL (``author.login``). A host that configures an App reviewer as
``slug[bot]`` must recognise its own markers and finding roots from both APIs.

The bare ``slug`` is also a name a human ``User`` could hold, so it only matches
an App login when the API says the author is a bot: REST ``user.type`` or
GraphQL ``author.__typename`` equal to ``"Bot"``. Without that type the bare
spelling is refused, so a same-named user cannot pass as the reviewer.
"""

from __future__ import annotations

from collections.abc import Mapping

BOT_SUFFIX = "[bot]"


def bare_login(login: str) -> str:
    """The GraphQL spelling, which is also the name people ``@``-mention."""
    return login.removesuffix(BOT_SUFFIX)


def login_matches(
    actual: object, expected: str | None, *, author_type: object = None
) -> bool:
    """Whether *actual* is *expected*, case-insensitively, in either App spelling."""
    if not isinstance(actual, str) or not actual or not expected:
        return False
    got, want = actual.casefold(), expected.casefold()
    if got == want:
        return True
    return (
        want.endswith(BOT_SUFFIX) and author_type == "Bot" and got == bare_login(want)
    )


def author_matches(author: object, expected: str | None) -> bool:
    """Match a REST ``user`` (``login``/``type``) or GraphQL ``author`` node."""
    if not isinstance(author, Mapping):
        return False
    return login_matches(
        author.get("login"),
        expected,
        author_type=author.get("__typename") or author.get("type"),
    )
