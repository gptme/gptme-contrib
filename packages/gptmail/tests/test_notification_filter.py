"""Tests for the notification email filter in gptmail."""

from pathlib import Path

import pytest

from gptmail.lib import AgentEmail


@pytest.fixture
def agent(tmp_path: Path) -> AgentEmail:
    """Create a minimal AgentEmail with required directory structure."""
    email_dir = tmp_path / "email"
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (email_dir / subdir).mkdir(parents=True, exist_ok=True)
    return AgentEmail(str(tmp_path), "test@example.com")


def test_subject_match(agent: AgentEmail):
    """Notification patterns in subject are detected."""
    assert agent._is_notification_email("Security Alert for your account", "")
    assert agent._is_notification_email("Your verification code is 123456", "")
    assert agent._is_notification_email("New login to your account", "")
    assert agent._is_notification_email("Password Reset requested", "")


def test_content_match(agent: AgentEmail):
    """Notification patterns in body are detected."""
    assert agent._is_notification_email(
        "Hello",
        "This is an automated message from the system.",
    )


def test_normal_email_not_filtered(agent: AgentEmail):
    """Regular emails are not flagged as notifications."""
    assert not agent._is_notification_email(
        "Re: Project update",
        "Hey, just wanted to follow up on the project.",
    )


def test_quoted_content_stripped(agent: AgentEmail):
    """Notification patterns in quoted lines (>) are ignored."""
    content = (
        "Thanks for the update!\n"
        "\n"
        "> Original message from github.com/notifications:\n"
        "> You are receiving this because you were mentioned."
    )
    assert not agent._is_notification_email("Re: Your PR", content)


def test_quoted_content_with_leading_whitespace(agent: AgentEmail):
    """Quoted lines with leading whitespace before > are also stripped."""
    content = (
        "Looks good to me.\n"
        "\n"
        " > This is an automated message from github.com/notifications\n"
        "  >> Nested quote with notification pattern"
    )
    assert not agent._is_notification_email("Re: Review", content)


def test_noreply_in_content(agent: AgentEmail):
    """no-reply pattern in unquoted content is detected."""
    assert agent._is_notification_email(
        "Info",
        "This email was sent from a no-reply address.",
    )


def test_noreply_in_quoted_content_ignored(agent: AgentEmail):
    """no-reply pattern in quoted content is ignored."""
    content = "Thanks!\n\n> Sent from no-reply@example.com"
    assert not agent._is_notification_email("Re: Hello", content)


@pytest.mark.parametrize(
    "body",
    [
        "The password reset page on our site returns a 500. Can you look at it?",
        "Can you add a verification code step to the login?",
        "Did the security alert from yesterday turn out to be real?",
        "Why do we send from a no-reply address?",
        "Can you take this?\n\nOn Tue, Dec 29, 2026 at 9:14 AM bot <noreply@github.com> wrote:\n\n"
        "This is an automated message",
        "Can you take this?\n\nOn Tue, Dec 29, 2026 at 9:14 AM bot\n<noreply@github.com> wrote:\n\n"
        "This is an automated message",
        "Can you handle this?\n\n________________\nFrom: Jira <no-reply@atlassian.net>\n"
        "Sent: Tuesday\nSubject: Task\n\nDo not reply to this email.",
        "FYI\n\n---------- Forwarded message ---------\nFrom: X <no-reply@x.com>\n\n"
        "This is an automated message",
        '<div>Can you take this?</div><div class="gmail_quote"><div class="gmail_attr">'
        "On Tue bot wrote:<br></div>Do not reply to this email.</div>",
        "<p>Can you take this?</p><blockquote type=cite>Do not reply to this email.</blockquote>",
        '<p>FYI</p><div id="divRplyFwdMsg">From: Jira</div>Do not reply to this email.',
    ],
)
def test_person_writing_about_notifications_is_not_one(agent: AgentEmail, body: str):
    assert not agent._is_notification_email("Question", body, "erik@example.com")


@pytest.mark.parametrize(
    "sender",
    [
        "no-reply@accounts.google.com",
        "noreply@github.com",
        "notifications@github.com",
        "jira-noreply@example.com",
        "do-not-reply@example.com",
        "no_reply@email.example.com",
        "do_not_reply@example.com",
        "noreply+abc@example.com",
        "mail@noreply.example.com",
        "updates@eu.no-reply.example.com",
    ],
)
def test_notification_sender_is_detected(agent: AgentEmail, sender: str):
    assert agent._is_notification_email("Hello", "Something happened.", sender)


@pytest.mark.parametrize(
    "sender", ["erik@noreply-tools.com", "norepley@example.com", "anna@noreplysoft.com"]
)
def test_similar_sender_is_not_a_notification(agent: AgentEmail, sender: str):
    assert not agent._is_notification_email("Hello", "Something happened.", sender)


def test_verification_code_mail_is_detected(agent: AgentEmail):
    assert agent._is_notification_email("Hello", "Your Example verification code is 123456.")


def test_mail_about_a_password_reset_is_listed_as_unreplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: AgentEmail
):
    """The whole path: headers that mention no-reply do not hide the mail either."""
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.org")
    (tmp_path / "email" / "inbox" / "a.md").write_text(
        "From: Friend <friend@example.org>\nTo: test@example.com\nSubject: Login\n"
        "Date: Wed, 30 Dec 2026 10:00:00 +0000\nMessage-ID: <a@example.org>\n"
        "References: <x@noreply.github.com>\n\nThe password reset page is broken.\n"
    )
    assert [mail[0] for mail in agent.get_unreplied_emails()] == ["<a@example.org>"]


@pytest.mark.parametrize("subject", ["Re: Password reset page", "Fwd: Security alert"])
def test_reply_or_forward_about_a_notification_is_a_persons(agent: AgentEmail, subject: str):
    assert not agent._is_notification_email(subject, "What do you think?", "erik@example.com")


@pytest.mark.parametrize(
    "subject",
    [
        "Question about our no-reply address",
        "Can we stop the automated status message?",
        "Password reset flow is broken",
        "Verification code never arrives",
        "Question about the security alert on our repo",
        "GitHub sends me every notification twice",
        "Anyone else see a new login to the server?",
        "New login to the VPN is ready",
        "Has Bob accepted your invite yet?",
        "Automatic email backups failed",
        "Password reset 失败",
        "Security alert: ändrad?",
    ],
)
def test_subject_about_automated_mail_is_a_persons(agent: AgentEmail, subject: str):
    assert not agent._is_notification_email(subject, "What do you think?", "erik@example.com")


@pytest.mark.parametrize(
    "subject",
    [
        "New login to X from FirefoxDesktop on Mac",
        "Security alert",
        "Your Example verification code is 123456",
        "Password reset request",
        "New login to your Example account",
        "Alice accepted your invite",
        "Automated message: disk full",
    ],
)
def test_subject_a_machine_writes_is_detected(agent: AgentEmail, subject: str):
    assert agent._is_notification_email(subject, "See above.", "verify@example.com")


def test_automated_message_subject_is_detected(agent: AgentEmail):
    assert agent._is_notification_email("[Automated message] Disk full", "See above.")


@pytest.mark.parametrize(
    "body",
    [
        "<p>Do not reply to this email.</p>",
        "Please do not reply to this\nemail.",
        "This is an\u00a0automated  message",
        "<p>Please <b>do not reply</b> to this email.</p>",
        "<p>This is an <i>automated</i>&nbsp;message.</p>",
    ],
)
def test_phrase_is_found_in_html_and_across_lines(agent: AgentEmail, body: str):
    assert agent._is_notification_email("Hello", body)
