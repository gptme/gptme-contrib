"""Validation for ``gptodo watch --interval`` (#3087)."""

from __future__ import annotations

import click


def ensure_positive_interval(interval: int) -> None:
    """Refuse a non-positive watch interval.

    A non-positive interval makes the sleep loop in ``watch``
    (``for _ in range(interval)``) return at once, so the daemon fires a check per
    iteration instead of one per interval. ``gptodo gate watch`` already refuses
    the same value; this does it for the plain command too.
    """
    if interval < 1:
        raise click.BadParameter(
            f"interval must be a positive number of seconds, got {interval}"
        )
