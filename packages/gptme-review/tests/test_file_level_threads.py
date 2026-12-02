"""Same-head dedupe of file-level finding threads (gptme/gptme-contrib#2698)."""

from __future__ import annotations

import json
import subprocess

import pytest
from gptme_review.file_level_threads import post_file_level_comments

HEAD = "a" * 40


class _Error(Exception):
    pass


def _entry(body):
    try:
        return json.loads(body)
    except ValueError:
        return None


def _finding(fp="abc123"):
    return {"path": "x.py", "body": json.dumps({"fp": fp})}


def _existing(id, *, head=HEAD, fp="abc123", **extra):
    body = _finding(fp)["body"]
    return {"id": id, "body": body, "original_commit_id": head, **extra}


def _thread(root, *, resolved):
    return {"id": f"PRRT_{root}", "root_comment_id": root, "isResolved": resolved}


def _publish(findings, existing, fetch_threads):
    """Run the publisher; return its result and the bodies it posted."""
    posted: list[str] = []

    def run(cmd, **kw):
        if "--paginate" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([existing]), "")
        posted.append(json.loads(kw["input"])["body"])
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 22}), "")

    result = post_file_level_comments(
        run, "o/r", 7, HEAD, findings, _entry, _Error, fetch_threads
    )
    return result, posted


@pytest.mark.parametrize(
    ("roots", "threads", "reposts"),
    [
        pytest.param([11], [_thread(11, resolved=True)], True, id="resolved"),
        pytest.param([11], [_thread(11, resolved=False)], False, id="live"),
        pytest.param(
            [11, 12],
            [_thread(11, resolved=True), _thread(12, resolved=False)],
            False,
            id="resolved-and-live",
        ),
        pytest.param(
            [11, 12],
            [_thread(11, resolved=True), _thread(12, resolved=True)],
            True,
            id="all-resolved",
        ),
        pytest.param(
            [11, 12], [_thread(11, resolved=True)], False, id="one-state-unknown"
        ),
        pytest.param([11], [], False, id="unreadable"),
        pytest.param([11], [_thread(99, resolved=True)], False, id="other-thread"),
        pytest.param([None], [_thread(None, resolved=True)], False, id="no-ids"),
    ],
)
def test_same_head_finding_is_reposted_only_when_every_thread_is_resolved(
    roots, threads, reposts
):
    existing = [_existing(root) for root in roots]
    result, posted = _publish([_finding()], existing, lambda: threads)
    assert bool(posted) is reposts
    assert result == ((1, 0, {"abc123": 22}) if reposts else (0, 0, {}))


def test_only_the_resolved_finding_is_reposted():
    existing = [_existing(11, fp="resolved"), _existing(12, fp="live")]
    threads = [_thread(11, resolved=True), _thread(12, resolved=False)]
    findings = [_finding("resolved"), _finding("live")]
    _, posted = _publish(findings, existing, lambda: threads)
    assert posted == [_finding("resolved")["body"]]


def test_a_reposted_finding_still_dedupes_within_one_publication():
    threads = [_thread(11, resolved=True)]
    _, posted = _publish([_finding(), _finding()], [_existing(11)], lambda: threads)
    assert len(posted) == 1


def test_a_reply_quoting_the_finding_follows_its_root():
    existing = [_existing(11), _existing(12, in_reply_to_id=11)]
    threads = [_thread(11, resolved=True)]
    _, posted = _publish([_finding()], existing, lambda: threads)
    assert len(posted) == 1


def test_a_nested_reply_quoting_the_finding_follows_the_true_root():
    # A reply to a reply carries the intermediate comment's id in
    # ``in_reply_to_id``, not the thread root's. GraphQL reports the root, so
    # the collected id must walk the chain or the resolved state is never found.
    existing = [
        _existing(11),
        _existing(12, in_reply_to_id=11),
        _existing(13, in_reply_to_id=12),
    ]
    threads = [_thread(11, resolved=True)]
    _, posted = _publish([_finding()], existing, lambda: threads)
    assert len(posted) == 1


def test_a_reply_at_this_head_to_an_older_root_does_not_suppress_a_repost():
    # GitHub stamps a reply with the head current when it was written, so a
    # reply quoting the finding on an old thread looks like a same-head thread
    # unless provenance is taken from the thread root.
    existing = [
        _existing(11, head="b" * 40),
        {
            "id": 12,
            "body": _finding()["body"],
            "original_commit_id": None,
            "commit_id": HEAD,
            "in_reply_to_id": 11,
        },
    ]
    _, posted = _publish([_finding()], existing, lambda: [_thread(11, resolved=False)])
    assert posted == [_finding()["body"]]


def test_a_quote_reply_on_an_unrelated_thread_does_not_claim_the_finding():
    # A reply that merely quotes our marker on a thread about something else is
    # not evidence of a same-head thread for this finding.
    other_root = _existing(11, fp="other")
    reply = {
        "id": 12,
        "body": _finding()["body"],
        "original_commit_id": None,
        "commit_id": HEAD,
        "in_reply_to_id": 11,
    }
    _, posted = _publish(
        [_finding()], [other_root, reply], lambda: [_thread(11, resolved=False)]
    )
    assert posted == [_finding()["body"]]


def test_omitting_the_thread_fetch_keeps_the_dedupe():
    """A host on the older signature still dedupes instead of re-posting."""
    posted: list[str] = []

    def run(cmd, **kw):
        if "--paginate" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps([[_existing(11)]]), ""
            )
        posted.append(json.loads(kw["input"])["body"])
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 22}), "")

    result = post_file_level_comments(run, "o/r", 7, HEAD, [_finding()], _entry, _Error)
    assert posted == []
    assert result == (0, 0, {})


def test_a_raising_thread_read_keeps_the_dedupe(capsys):
    def boom():
        raise RuntimeError("graphql down")

    result, posted = _publish([_finding(), _finding("new")], [_existing(11)], boom)
    assert posted == [_finding("new")["body"]]
    assert result == (1, 0, {"new": 22})
    assert "cannot read thread state for 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("existing", "reads"),
    [
        pytest.param([], 0, id="none-posted"),
        pytest.param([_existing(11, fp="other")], 0, id="other-finding"),
        pytest.param([_existing(11, head="b" * 40)], 0, id="older-head"),
        pytest.param([_existing(11)], 1, id="collision"),
    ],
)
def test_threads_are_read_only_on_a_collision(existing, reads):
    """An ordinary publication must not pay for a GraphQL thread read."""
    calls: list[None] = []

    def fetch():
        calls.append(None)
        return []

    _publish([_finding()], existing, fetch)
    assert len(calls) == reads


def _reply(id, parent, body, login):
    return {
        "id": id,
        "in_reply_to_id": parent,
        "body": body,
        "user": {"login": login},
        "original_commit_id": HEAD,
    }


@pytest.mark.parametrize(
    ("login", "body", "reposts"),
    [
        pytest.param(
            "ErikBjare", "erbot review: Follow-up, not blocking.", False, id="trusted"
        ),
        pytest.param(
            "ErikBjare", "Accepted as follow-up.", False, id="trusted-follow-up"
        ),
        pytest.param(
            "TimeToBuildBob", "erbot review: not blocking.", True, id="pr-author"
        ),
        pytest.param("ErikBjare", "Good catch, fixing.", True, id="trusted-no-accept"),
    ],
)
def test_only_a_trusted_disposition_suppresses_a_resolved_repost(login, body, reposts):
    """A resolved finding stays down only when a trusted reviewer accepted it."""
    _, posted = _publish(
        [_finding()],
        [_existing(11), _reply(12, 11, body, login)],
        lambda: [_thread(11, resolved=True)],
    )
    assert bool(posted) is reposts


def test_a_trusted_disposition_on_a_nested_reply_counts():
    existing = [
        _existing(11),
        _reply(12, 11, "why?", "TimeToBuildBob"),
        _reply(13, 12, "not blocking", "ErikBjare"),
    ]
    _, posted = _publish([_finding()], existing, lambda: [_thread(11, resolved=True)])
    assert posted == []


def test_a_disposition_on_another_finding_does_not_suppress():
    existing = [
        _existing(11),
        _existing(20, fp="other"),
        _reply(21, 20, "not blocking", "ErikBjare"),
    ]
    _, posted = _publish([_finding()], existing, lambda: [_thread(11, resolved=True)])
    assert posted == [_finding()["body"]]
