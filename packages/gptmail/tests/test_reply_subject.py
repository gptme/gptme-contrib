"""A reply must not stack Re: prefixes (#3095)."""

import pytest

from gptmail.cli import reply_subject


@pytest.mark.parametrize(
    "subject",
    ["RE: Budget", "re: Budget", "Re:Budget", "re:budget", "Re: ", "  Re: Budget  "],
)
def test_an_existing_reply_prefix_is_kept_not_stacked(subject: str) -> None:
    # The issue's repro: 'RE: Budget' became 'Re: RE: Budget'.
    assert reply_subject(subject) == subject.strip()


@pytest.mark.parametrize(
    ("subject", "expected"),
    [("Budget", "Re: Budget"), ("", "Re:"), ("Re:Budget next", "Re:Budget next")],
)
def test_a_subject_without_one_gets_exactly_one(subject: str, expected: str) -> None:
    assert reply_subject(subject) == expected
