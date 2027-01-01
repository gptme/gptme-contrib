"""A person trusted by account counts like a trusted association.

In a repo under a personal account GitHub has no read or triage role, so the
operator's comments carry ``author_association`` ``NONE``. A host names them by
login and numeric id instead; nothing is trusted that way by default.
"""

from __future__ import annotations

import pytest
from gptme_review import writer
from gptme_review.suppressions import is_trusted_replier, trusted_reply_bodies
from gptme_review.sweep import (
    SweepConfig,
    TrustedAccount,
    is_trusted_author,
    pending_review_request,
    sweep_identity,
)

OPERATOR = TrustedAccount("ErikBjare", 1405370)
IDENTITY = sweep_identity("alice-agent", "alice-ai-review")
URL = "https://github.com/TimeToBuildBob/aw-import-manictime/pull/1#issuecomment-5"


def _comment(
    login: str = "ErikBjare",
    user_id: object = 1405370,
    user_type: str = "User",
    association: str = "NONE",
    **extra: object,
) -> dict:
    return {
        "id": 7,
        "author_association": association,
        "user": {"login": login, "id": user_id, "type": user_type},
        "html_url": URL,
        "body": "@alice-agent review",
        "created_at": "2027-01-01T11:00:00Z",
        **extra,
    }


def test_a_matching_login_and_id_counts():
    assert is_trusted_author(_comment(), trusted_accounts=[OPERATOR])


def test_login_case_does_not_matter():
    assert is_trusted_author(_comment(login="erikbjare"), trusted_accounts=[OPERATOR])


@pytest.mark.parametrize(
    "comment",
    [
        pytest.param(_comment(user_id=42), id="right login, other id"),
        pytest.param(_comment(login="someone-else"), id="right id, other login"),
        pytest.param(_comment(user_type="Bot"), id="a bot"),
        pytest.param(_comment(user_id="1405370"), id="id as a string"),
        pytest.param(_comment(user_id=True), id="id as a bool"),
        pytest.param(
            {**_comment(), "user": {"login": "ErikBjare", "type": "User"}},
            id="no id",
        ),
        pytest.param({**_comment(), "user": None}, id="no user"),
    ],
)
def test_anything_short_of_a_full_match_does_not_count(comment):
    assert not is_trusted_author(comment, trusted_accounts=[OPERATOR])


def test_an_empty_setting_trusts_nobody_extra():
    assert not is_trusted_author(_comment())
    assert not is_trusted_author(_comment(), trusted_accounts=())


def test_a_trusted_association_still_counts_without_an_account():
    assert is_trusted_author(_comment(login="other", user_id=1, association="OWNER"))


def test_repo_owner_limits_the_entry():
    own = TrustedAccount("ErikBjare", 1405370, repo_owner="TimeToBuildBob")
    assert is_trusted_author(_comment(), trusted_accounts=[own])
    other = _comment(html_url="https://github.com/gptme/gptme/pull/1#issuecomment-5")
    assert not is_trusted_author(other, trusted_accounts=[own])
    assert not is_trusted_author(_comment(html_url=None), trusted_accounts=[own])


def test_a_review_request_from_a_trusted_account_is_pending():
    comments = [_comment()]
    assert pending_review_request(comments, None, IDENTITY) is None
    found = pending_review_request(
        comments, None, IDENTITY, trusted_accounts=[OPERATOR]
    )
    assert found is not None and found["id"] == 7
    bot = [_comment(user_type="Bot")]
    assert (
        pending_review_request(bot, None, IDENTITY, trusted_accounts=[OPERATOR]) is None
    )


def test_sweep_config_has_no_trusted_accounts_by_default():
    config = SweepConfig(IDENTITY, None, frozenset())
    assert config.trusted_accounts == frozenset()


def _no(body: str) -> bool:
    return False


def test_a_reply_from_a_trusted_account_settles_a_finding():
    reviewer = lambda c: False  # noqa: E731
    assert not is_trusted_replier(_comment(), is_reviewer=reviewer)
    assert is_trusted_replier(
        _comment(), is_reviewer=reviewer, trusted_accounts=[OPERATOR]
    )
    reply = _comment(in_reply_to_id=3, body="not a bug")
    assert trusted_reply_bodies([reply], is_reviewer=reviewer, is_machine=_no) == {}
    assert trusted_reply_bodies(
        [reply], is_reviewer=reviewer, is_machine=_no, trusted_accounts=[OPERATOR]
    ) == {3: ["not a bug"]}


def test_the_writer_reads_the_hosts_accounts_for_stamps_and_dismissals():
    """The same comments as a host without accounts, a different verdict."""
    stamp = _comment(
        in_reply_to_id=10,
        body='Settled.\n\n<!-- alice-ai-review-disposition {"fp": "a1"} -->',
    )
    plain = writer.bind_io(writer.default_io(IDENTITY))
    assert plain.disposed_fingerprints([stamp]) == set()
    trusting = writer.bind_io(writer.default_io(IDENTITY, trusted_accounts=[OPERATOR]))
    assert trusting.disposed_fingerprints([stamp]) == {"a1"}
    finding = {
        "id": 10,
        "user": {"login": IDENTITY.login},
        "path": "a.py",
        "line": 1,
        "body": 'x\n<!-- alice-ai-review-fp {"fp": "a1", "file": "a.py", "line": 1} -->',
    }
    reply = _comment(id=11, in_reply_to_id=10, body="not a bug, false positive")
    assert plain.rejected_findings([finding, reply]) == []
    assert [e["fp"] for e in trusting.rejected_findings([finding, reply])] == ["a1"]


def test_sweep_config_keeps_its_positional_order():
    # draft_authors was the last positional field before trusted_accounts existed.
    config = SweepConfig(
        IDENTITY, None, frozenset(), 180, False, 3, 3, frozenset(), frozenset({"a"})
    )
    assert config.draft_authors == frozenset({"a"})
    assert not config.trusted_accounts
