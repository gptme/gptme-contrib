"""A disposition stamp settles a finding only when a trusted author wrote it.

Same rule as a rejecting reply (`trusted_reply_bodies`): the reviewer login or a
trusted ``author_association``, drawn from the host's set.
"""

from __future__ import annotations

import pytest
from gptme_review import writer
from gptme_review.sweep import TRUSTED_ASSOCIATIONS, sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def _stamp(ns: str, fp: str) -> str:
    return f'Settled.\n\n<!-- {ns}-disposition {{"fp": "{fp}"}} -->'


def _reply(cid: int, root: int, ns: str, fp: str, **extra: object) -> dict:
    return {
        "id": cid,
        "in_reply_to_id": root,
        "user": {"login": "someone-else"},
        "body": _stamp(ns, fp),
        **extra,
    }


def test_dispositions_read_only_the_bound_namespace(alice_io):
    w = writer.bind_io(alice_io)
    comments = [
        _reply(1, 10, "alice-ai-review", "a1", author_association="OWNER"),
        _reply(2, 11, "bob-ai-review", "b1", author_association="OWNER"),
        # a finding root is never its own disposition
        {"id": 3, "body": _stamp("alice-ai-review", "root")},
    ]
    assert w.disposed_fingerprints(comments) == {"a1"}


@pytest.mark.parametrize(
    "association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"]
)
def test_stamp_from_an_untrusted_author_settles_nothing(alice_io, association):
    w = writer.bind_io(alice_io)
    comments = [_reply(1, 10, "alice-ai-review", "a1", author_association=association)]
    assert w.disposed_fingerprints(comments) == set()
    assert w.all_dispositions(comments) == {}


def test_stamp_from_the_reviewer_login_counts_without_an_association(alice_io):
    w = writer.bind_io(alice_io)
    reply = _reply(1, 10, "alice-ai-review", "a1", author_association="NONE")
    reply["user"] = {"login": alice_io.REVIEWER_IDENTITY.login}
    assert w.disposed_fingerprints([reply]) == {"a1"}


def test_hosts_narrowed_trusted_set_governs_stamps_and_dismissals(alice_io):
    """COLLABORATOR is in the default set; a host that drops it loses both."""
    stamp = _reply(1, 10, "alice-ai-review", "a1", author_association="COLLABORATOR")
    assert writer.bind_io(alice_io).disposed_fingerprints([stamp]) == {"a1"}
    alice_io.TRUSTED_ASSOCIATIONS = frozenset({"OWNER"})
    w = writer.bind_io(alice_io)
    assert w.disposed_fingerprints([stamp]) == set()
    finding = {
        "id": 10,
        "user": {"login": alice_io.REVIEWER_IDENTITY.login},
        "path": "a.py",
        "line": 1,
        "body": '**P2** x\n<!-- alice-ai-review-fp {"fp": "a1", "file": "a.py", "line": 1} -->',
    }
    reply = {
        "id": 11,
        "in_reply_to_id": 10,
        "author_association": "COLLABORATOR",
        "user": {"login": "someone-else"},
        "body": "not a bug, false positive",
    }
    assert w.rejected_findings([finding, reply]) == []
    alice_io.TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "COLLABORATOR"})
    assert [
        e["fp"] for e in writer.bind_io(alice_io).rejected_findings([finding, reply])
    ] == ["a1"]


@pytest.mark.parametrize("prior_decision", [False, True])
def test_other_reply_does_not_count_as_a_disposition(alice_io, prior_decision):
    w = writer.bind_io(alice_io)
    other = _reply(2, 10, "alice-ai-review", "a1", author_association="OWNER")
    other["body"] = '<!-- alice-ai-review-disposition {"fp":"a1","reason":"other"} -->'
    comments = []
    if prior_decision:
        prior = _reply(1, 10, "alice-ai-review", "a1", author_association="OWNER")
        prior["body"] = (
            '<!-- alice-ai-review-disposition {"fp":"a1","reason":"accepted-tradeoff"} -->'
        )
        comments.append(prior)
    comments.append(other)
    assert w.disposed_fingerprints(comments) == ({"a1"} if prior_decision else set())
    assert set(w.all_dispositions(comments)) == w.disposed_fingerprints(comments)


def test_default_io_takes_the_hosts_trusted_set():
    """A peer that narrows SweepConfig.trusted_associations passes it to default_io."""
    identity = sweep_identity("alice-agent", "alice-ai-review")
    io = writer.default_io(identity, trusted_associations=frozenset({"OWNER"}))
    assert io.TRUSTED_ASSOCIATIONS == frozenset({"OWNER"})
    stamp = _reply(1, 10, "alice-ai-review", "a1", author_association="COLLABORATOR")
    assert writer.bind_io(io).disposed_fingerprints([stamp]) == set()
    assert writer.default_io(identity).TRUSTED_ASSOCIATIONS == TRUSTED_ASSOCIATIONS
