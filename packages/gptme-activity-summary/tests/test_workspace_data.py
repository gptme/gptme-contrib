"""Tests for workspace_data module (tweets and emails)."""

from datetime import date, datetime
from pathlib import Path

from gptme_activity_summary.workspace_data import (
    PostedTweet,
    SentEmail,
    WorkspaceActivity,
    fetch_emails,
    fetch_tweets,
    fetch_workspace_activity,
    format_workspace_activity_for_prompt,
)


def test_fetch_tweets_nonexistent_dir(tmp_path: Path) -> None:
    """Returns empty list when tweets dir doesn't exist."""
    result = fetch_tweets(date(2025, 1, 1), date(2025, 1, 31), tmp_path)
    assert result == []


def test_fetch_tweets_with_data(tmp_path: Path) -> None:
    """Parses tweet YAML files correctly."""
    tweets_dir = tmp_path / "tweets" / "posted"
    tweets_dir.mkdir(parents=True)

    # Write a tweet file
    (tweets_dir / "tweet_20250115_test.yml").write_text(
        """created_at: '2025-01-15T10:30:00'
text: 'Hello world! Testing the tweet parser.'
type: tweet
in_reply_to: null
"""
    )

    # Write a reply file
    (tweets_dir / "reply_20250115_reply_123.yml").write_text(
        """created_at: '2025-01-15T11:00:00'
text: 'Great point!'
type: reply
in_reply_to: '123'
"""
    )

    # Write a tweet outside the date range
    (tweets_dir / "tweet_20250201_outside.yml").write_text(
        """created_at: '2025-02-01T10:00:00'
text: 'This should be excluded.'
type: tweet
in_reply_to: null
"""
    )

    result = fetch_tweets(date(2025, 1, 1), date(2025, 1, 31), tmp_path)
    assert len(result) == 2
    # reply_* sorts before tweet_* alphabetically
    assert result[0].text == "Great point!"
    assert result[0].tweet_type == "reply"
    assert result[1].text == "Hello world! Testing the tweet parser."
    assert result[1].tweet_type == "tweet"


def test_fetch_emails_nonexistent_dir(tmp_path: Path) -> None:
    """Returns empty list when email dir doesn't exist."""
    result = fetch_emails(date(2025, 1, 1), date(2025, 1, 31), tmp_path)
    assert result == []


def test_fetch_emails_with_data(tmp_path: Path) -> None:
    """Parses MIME-formatted email files correctly."""
    email_dir = tmp_path / "email" / "sent"
    email_dir.mkdir(parents=True)

    (email_dir / "test-email-1.md").write_text(
        """MIME-Version: 1.0
From: bob@example.com
To: Erik <erik@example.com>
Date: Wed, 15 Jan 2025 10:30:00 +0000
Subject: Test email
Message-ID: <test-1>

Hello Erik, this is a test email about the project status.
"""
    )

    # Email outside date range
    (email_dir / "test-email-2.md").write_text(
        """MIME-Version: 1.0
From: bob@example.com
To: Someone <someone@example.com>
Date: Mon, 03 Feb 2025 10:30:00 +0000
Subject: Outside range

This should not be included.
"""
    )

    result = fetch_emails(date(2025, 1, 1), date(2025, 1, 31), tmp_path)
    assert len(result) == 1
    assert result[0].subject == "Test email"
    assert result[0].to == "Erik <erik@example.com>"
    assert "test email" in result[0].body.lower()


def test_fetch_workspace_activity(tmp_path: Path) -> None:
    """fetch_workspace_activity combines tweets and emails."""
    # Create both dirs but leave them empty
    (tmp_path / "tweets" / "posted").mkdir(parents=True)
    (tmp_path / "email" / "sent").mkdir(parents=True)

    activity = fetch_workspace_activity(date(2025, 1, 1), date(2025, 1, 31), tmp_path)
    assert activity.tweets == []
    assert activity.emails == []


def test_format_workspace_activity_empty() -> None:
    """Empty activity returns empty string."""
    activity = WorkspaceActivity(
        start_date=date(2025, 1, 1),
        end_date=date(2025, 1, 31),
    )
    assert format_workspace_activity_for_prompt(activity) == ""


def test_format_workspace_activity_with_tweets() -> None:
    """Formats tweet activity as markdown."""
    activity = WorkspaceActivity(
        start_date=date(2025, 1, 1),
        end_date=date(2025, 1, 31),
        tweets=[
            PostedTweet(
                text="Hello world!",
                created_at=datetime(2025, 1, 15, 10, 0),
                tweet_type="tweet",
            ),
            PostedTweet(
                text="Nice work!",
                created_at=datetime(2025, 1, 15, 11, 0),
                tweet_type="reply",
                original_author="ErikBjare",
            ),
        ],
    )
    result = format_workspace_activity_for_prompt(activity)
    assert "Social Media Activity" in result
    assert "Tweets posted**: 1" in result
    assert "Replies**: 1" in result
    assert "Hello world!" in result
    assert "@ErikBjare" in result


def test_format_workspace_activity_with_emails() -> None:
    """Formats email activity as markdown."""
    activity = WorkspaceActivity(
        start_date=date(2025, 1, 1),
        end_date=date(2025, 1, 31),
        emails=[
            SentEmail(
                subject="Project update",
                to="Erik <erik@example.com>",
                date=datetime(2025, 1, 15, 10, 0),
                body="Status update on the project.",
                in_reply_to="<original-msg>",
            ),
        ],
    )
    result = format_workspace_activity_for_prompt(activity)
    assert "Email Activity" in result
    assert "Emails sent**: 1" in result
    assert "Re: Project update" in result
    assert "Erik" in result


def test_fetch_emails_non_utf8_file_does_not_abort(tmp_path: Path) -> None:
    """A Latin-1 byte in one sent email must not break the whole fetch."""
    email_dir = tmp_path / "email" / "sent"
    email_dir.mkdir(parents=True)
    (email_dir / "latin1.md").write_bytes(
        b"Subject: hi\nDate: Mon, 01 Jan 2024 10:00:00 +0000\n\ncaf\xe9\n"
    )

    # Out of range: the file is still read before the date check
    assert fetch_emails(date(2026, 3, 1), date(2026, 3, 1), tmp_path) == []

    emails = fetch_emails(date(2024, 1, 1), date(2024, 1, 1), tmp_path)
    assert [(e.subject, e.body) for e in emails] == [("hi", "caf\ufffd")]


def test_fetch_tweets_non_utf8_file_does_not_abort(tmp_path: Path) -> None:
    tweets_dir = tmp_path / "tweets" / "posted"
    tweets_dir.mkdir(parents=True)
    (tweets_dir / "tweet_20260301_latin1.yml").write_bytes(
        b"text: caf\xe9\ncreated_at: '2026-03-01T10:00:00'\n"
    )

    tweets = fetch_tweets(date(2026, 3, 1), date(2026, 3, 1), tmp_path)
    assert [t.text for t in tweets] == ["caf\ufffd"]


def test_fetch_tweets_impossible_yaml_timestamp_does_not_abort(tmp_path: Path) -> None:
    """An unquoted impossible YAML timestamp (e.g. Feb 30) must not crash fetch_tweets."""
    tweets_dir = tmp_path / "tweets" / "posted"
    tweets_dir.mkdir(parents=True)
    (tweets_dir / "tweet_20261220_bad.yml").write_text(
        "text: bad timestamp\ncreated_at: 2026-02-30T10:00:00\n"
    )
    (tweets_dir / "tweet_20261220_good.yml").write_text(
        "text: valid tweet\ncreated_at: '2026-12-20T10:00:00'\n"
    )

    tweets = fetch_tweets(date(2026, 12, 20), date(2026, 12, 20), tmp_path)
    assert [t.text for t in tweets] == ["valid tweet"]


def _post(workspace: Path, name: str, **fields: str) -> None:
    posted = workspace / "tweets" / "posted"
    posted.mkdir(parents=True, exist_ok=True)
    (posted / name).write_text("".join(f"{k}: '{v}'\n" for k, v in fields.items()))


def test_fetch_tweets_finds_a_post_whatever_its_file_is_called(tmp_path: Path) -> None:
    """Only tweet_DATE and reply_DATE files used to be read; the others were left out."""
    at = "2026-12-16T02:54:51+00:00"
    for name in ("blog_tweet_20261216_025451.yml", "blog-the-test-b902.yml", "2026-12-16-a.yml"):
        _post(tmp_path, name, created_at=at, text=name, type="tweet")
    _post(tmp_path, "blog-older.yml", created_at="2026-12-15T10:00:00", text="older")

    tweets = fetch_tweets(date(2026, 12, 16), date(2026, 12, 16), tmp_path)

    assert {t.text for t in tweets} == {
        "blog_tweet_20261216_025451.yml",
        "blog-the-test-b902.yml",
        "2026-12-16-a.yml",
    }


def test_fetch_tweets_counts_a_post_on_the_day_it_was_posted(tmp_path: Path) -> None:
    """A tweet written on one day and posted on the next belongs to the next."""
    _post(
        tmp_path,
        "tweet_20261215_late.yml",
        text="late",
        created_at="2026-12-15T23:50:00+00:00",
        posted_at="2026-12-16T08:00:00+00:00",
    )

    assert fetch_tweets(date(2026, 12, 15), date(2026, 12, 15), tmp_path) == []
    (tweet,) = fetch_tweets(date(2026, 12, 16), date(2026, 12, 16), tmp_path)
    assert tweet.created_at.day == 16


def test_format_shows_every_kind_of_post(tmp_path: Path) -> None:
    """Blog promotions, threads and quotes were fetched and then not shown or counted."""
    kinds = ("tweet", "blog_promotion", "original", "thread", "quote")
    for kind in kinds:
        _post(
            tmp_path,
            f"tweet_20261216_{kind}.yml",
            created_at="2026-12-16T10:00:00",
            text=f"a {kind}",
            type=kind,
        )
    day = date(2026, 12, 16)

    shown = format_workspace_activity_for_prompt(fetch_workspace_activity(day, day, tmp_path))

    assert "**Tweets posted**: 5, **Replies**: 0" in shown
    for kind in kinds:
        assert f"- **Tweet**: a {kind}" in shown
