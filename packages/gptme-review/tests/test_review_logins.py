"""A GitHub App reviewer is ``slug[bot]`` over REST and ``slug`` over GraphQL.

ErikBjare/bob#1663: the completed marker moves to a separate App identity. The
reviewer must still recognise its own markers and finding roots from both APIs,
and a human ``User`` holding the bare slug must never pass as the App. Shapes
below are the ones each API returns.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from gptme_review import core, finding_anchors, writer
from gptme_review.demotions import demoted_thread_identities
from gptme_review.logins import author_matches, login_matches
from gptme_review.sweep import _is_reviewer_comment, sweep_identity

sys.path.insert(0, str(Path(__file__).resolve().parent))

APP = "acme-reviewer[bot]"
NS = "acme-ai-review"


@pytest.mark.parametrize(
    ("actual", "expected", "author_type", "ok"),
    [
        ("acme-reviewer[bot]", APP, "Bot", True),  # REST App
        ("acme-reviewer[bot]", APP, None, True),  # only an App can carry [bot]
        ("acme-reviewer", APP, "Bot", True),  # GraphQL App
        ("acme-reviewer", APP, "User", False),  # same-named human
        ("acme-reviewer", APP, None, False),  # untyped bare slug
        ("ACME-Reviewer", APP, "Bot", True),  # logins are case-insensitive
        ("alice-agent", "alice-agent", None, True),  # plain user login unchanged
        ("Alice-Agent", "alice-agent", "User", True),
        ("alice-agent[bot]", "alice-agent", "Bot", False),  # no reverse widening
        ("", APP, "Bot", False),
        (None, APP, "Bot", False),
        ("acme-reviewer", None, "Bot", False),
    ],
)
def test_login_matches(actual, expected, author_type, ok):
    assert login_matches(actual, expected, author_type=author_type) is ok


def test_author_matches_reads_rest_type_and_graphql_typename():
    assert author_matches({"login": APP, "type": "Bot"}, APP)
    assert author_matches({"login": "acme-reviewer", "__typename": "Bot"}, APP)
    assert not author_matches({"login": "acme-reviewer", "__typename": "User"}, APP)
    assert not author_matches({"login": "acme-reviewer", "type": "User"}, APP)
    assert not author_matches(None, APP)


def test_sweep_identity_accepts_app_login_and_mentions_the_bare_slug():
    identity = sweep_identity(APP, NS)
    assert identity.login == APP
    assert identity.trigger_re().search("@acme-reviewer review")
    assert not identity.trigger_re().search("@acme-reviewer[bot] review")
    with pytest.raises(ValueError):
        sweep_identity("[bot]", NS)
    with pytest.raises(ValueError):
        sweep_identity("acme reviewer[bot]", NS)


def test_reviewer_comment_is_the_app_not_a_same_named_user():
    identity = sweep_identity(APP, NS)
    assert _is_reviewer_comment({"user": {"login": APP, "type": "Bot"}}, identity)
    assert not _is_reviewer_comment(
        {"user": {"login": "acme-reviewer", "type": "User"}}, identity
    )
    # The actor account posting a forged marker is not the reviewer.
    assert not _is_reviewer_comment(
        {"user": {"login": "TimeToBuildBob", "type": "User"}}, identity
    )


def _root(cid, fp, user):
    return {
        "id": cid,
        "in_reply_to_id": None,
        "user": user,
        "body": (f"<!-- {NS}-finding -->\n<!-- {NS}-fp {json.dumps({'fp': fp})} -->\n"),
    }


def test_finding_roots_keep_the_app_and_drop_a_same_named_user():
    identity = sweep_identity(APP, NS)
    io = writer.default_io(identity)
    comments = [
        _root(1, "a", {"login": APP, "type": "Bot"}),
        _root(2, "b", {"login": "acme-reviewer", "type": "User"}),
        _root(3, "c", {"login": "TimeToBuildBob", "type": "User"}),
    ]
    classify = writer.bind_io(io)._classify_review_comments
    ours = finding_anchors._reviewer_root_ids(comments, classify, APP)
    assert set(ours) == {1}


def _demotion_inputs():
    finding = {
        "file": "src/app.py",
        "line": 12,
        "severity": "P2",
        "body": "the retry loop never closes the response handle so sockets leak",
    }
    entry = core.suppression_entry(finding)
    marker = {"advisories": [{**entry, "severity": "P2", "non_blocking": True}]}
    body = f"<!-- {NS}-finding -->\n<!-- {NS}-fp {json.dumps(entry)} -->\n**P2** leak"
    return entry, marker, body


@pytest.mark.parametrize(
    ("author_type", "kept"), [("Bot", True), ("User", False), ("", False)]
)
def test_demotion_reads_graphql_bare_slug_only_for_a_bot(author_type, kept):
    entry, marker, body = _demotion_inputs()
    thread = {"author": "acme-reviewer", "author_type": author_type, "body": body}
    aliases = demoted_thread_identities(
        marker, [thread], reviewer_login=APP, marker_namespace=NS
    )
    assert (entry["fp"] in {a["fp"] for a in aliases}) is kept


def test_thread_node_carries_the_graphql_author_type():
    node = {
        "id": "T1",
        "isResolved": False,
        "isOutdated": False,
        "comments": {
            "totalCount": 1,
            "nodes": [
                {
                    "databaseId": 9,
                    "author": {"login": "acme-reviewer", "__typename": "Bot"},
                    "body": "x",
                }
            ],
        },
    }
    thread = writer._thread_node_to_dict(node)
    assert thread["author"] == "acme-reviewer"
    assert thread["author_type"] == "Bot"
    assert "__typename" in writer._REVIEW_THREADS_QUERY
    assert "__typename" in writer._REVIEW_THREADS_TAIL_QUERY


def test_footer_advertises_the_mentionable_slug():
    from test_review_writer import _render

    w = writer.bind_io(writer.default_io(sweep_identity(APP, NS)))
    body = _render(w)
    assert "`@acme-reviewer review`" in body
    assert "[bot] review" not in body


@pytest.mark.parametrize(
    ("author", "author_type", "kept"),
    [
        ("acme-reviewer", "Bot", True),  # GraphQL App root
        ("acme-reviewer", "User", False),  # same-named human
        ("TimeToBuildBob", "User", False),  # forged actor root
    ],
)
def test_disposition_rows_read_graphql_app_roots(author, author_type, kept):
    entry, _, body = _demotion_inputs()
    w = writer.bind_io(writer.default_io(sweep_identity(APP, NS)))
    thread = {
        "id": "T1",
        "isResolved": False,
        "isOutdated": False,
        "author": author,
        "author_type": author_type,
        "body": body,
    }
    rows = w.build_disposition_rows([thread], {}, expected_author=APP)
    assert bool(rows) is kept
