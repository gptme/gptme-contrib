"""Recognise answers that are the endpoint's fault, not the pull request's.

Kept out of ``core`` so that file stays under the size ratchet.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable


def is_stray_json_object(text: str) -> bool:
    """True for a JSON object without ``findings``, such as ``{"2": "..."}``.

    The same provider fault as a bare ``{}``: json_object mode guarantees syntax
    only, and the endpoint satisfies it with a fragment of the prompt. In
    December 2026 it cost over 100 reviews, all from one endpoint. An object that
    has ``findings`` is an attempt at a review and stays a parse failure.
    """
    try:
        answer = json.loads(text or "")
    except ValueError:
        return False
    return isinstance(answer, dict) and "findings" not in answer


def dead_pin_hosts(
    error: str,
    allowed: Iterable[str],
    ignored: Iterable[str],
    fold: Callable[[str], str],
) -> list[str]:
    """The allowlist hosts to skip when a retry found nobody left to serve it.

    After one host is ignored, the other hosts of the allowlist may no longer
    offer the model. OpenRouter then answers ``404: All providers have been
    ignored``. Inceptron left the deepseek-v4-flash-0731 catalog this way, and
    all 36 retries that relied on it (2026-12-18..2027-01-01) ended in that 404
    while a dozen other hosts served the model. Empty when the error says
    something else, or when nothing was ignored: that 404 is about the account.
    """
    skipped = {fold(name) for name in ignored}
    if not skipped or "all providers have been ignored" not in error.lower():
        return []
    return [name for name in allowed if fold(name) not in skipped]
