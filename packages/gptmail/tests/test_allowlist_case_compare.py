"""Allowlist address comparison folds ASCII case only."""

from pathlib import Path

import pytest

from gptmail.lib import AgentEmail

KELVIN = "eriK@example.com"  # U+212A lowercases to ASCII "k"


@pytest.fixture
def agent(tmp_path: Path) -> AgentEmail:
    email_dir = tmp_path / "email"
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (email_dir / subdir).mkdir(parents=True, exist_ok=True)
    return AgentEmail(str(tmp_path), "bob@gptme.org")


@pytest.fixture(autouse=True)
def _allowlists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMAIL_ALLOWLIST", "erik@example.com")
    monkeypatch.setenv("EMAIL_SEND_ALLOWLIST", "erik@example.com")


def test_sender_with_non_ascii_casefold_twin_is_not_allowlisted(agent: AgentEmail) -> None:
    assert not agent._is_allowlisted_sender(KELVIN)


def test_recipient_with_non_ascii_casefold_twin_is_not_allowlisted(agent: AgentEmail) -> None:
    assert not agent._is_allowlisted_recipient(KELVIN)


def test_ascii_case_still_folds(agent: AgentEmail) -> None:
    assert agent._is_allowlisted_sender("ERIK@Example.COM")
    assert agent._is_allowlisted_recipient("Erik+tag@EXAMPLE.com")


def test_non_ascii_allowlist_entry_matches_itself_only(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EMAIL_ALLOWLIST", "jörg@example.com")
    monkeypatch.setenv("EMAIL_SEND_ALLOWLIST", "jörg@example.com")
    assert agent._is_allowlisted_sender("Jörg@example.com")
    assert agent._is_allowlisted_recipient("jörg@example.com")
    assert not agent._is_allowlisted_sender("JÖrg@example.com")
