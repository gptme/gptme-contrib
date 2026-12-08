"""Summary demotions keep the identities of reworded, retired inline findings."""

import json
import sys
from pathlib import Path

import pytest
from gptme_review import core, writer
from gptme_review.demotions import demoted_thread_identities
from gptme_review.sweep import sweep_identity

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_writer import _publish_io, _publish_kwargs, _scripted_run  # noqa: E402


@pytest.mark.parametrize("severity", ["P2", "P1", None])
@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("author", ["alice-agent", "contributor", ""])
def test_publish_demotion_retains_reworded_thread_identity(severity, resolved, author):
    original = {
        "file": "tests/test_main.py",
        "line": 12,
        "severity": "P2",
        "body": "the retry loop never closes the response handle so sockets leak",
    }
    fresh = {
        **original,
        "body": "the retry loop never closes the response handle so sockets leak forever",
        "non_blocking": True,
    }
    entry = core.suppression_entry(original)
    assert core.suppression_entry(fresh)["fp"] != entry["fp"]
    assert core.matches_entry(fresh, entry)
    fake_run, calls = _scripted_run(
        {
            ("gh", "api", "repos/o/r/issues/7/comments"): (0, "123\n"),
            ("gh", "api", "repos/o/r/pulls/7/reviews"): (0, ""),
            ("gh", "api", "--method", "PATCH"): (0, "https://x/1\n"),
        }
    )
    threads = [
        {
            "id": "old-thread",
            "isResolved": resolved,
            "author": author,
            "body": (
                f"<!-- alice-ai-review-finding -->\n<!-- alice-ai-review-fp {json.dumps(entry)} -->\n"
                f"**{severity}** — response leak"
            ),
        }
    ]
    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))
    w, _ = _publish_io(io, fake_run, fetch_review_threads=lambda repo, number: threads)
    final = w.build_marker_state(
        head_sha="a" * 12, score=5, engine="test", findings=[], advisories=[fresh]
    )
    assert w.publish_review(**_publish_kwargs(final_state=final))
    published = w.marker_state(calls[-1][6])
    assert (
        entry["fp"]
        in {item["fp"] for item in published.get("non_blocking_findings", [])}
    ) is (severity == "P2" and author == "alice-agent")


def test_demotion_alias_requires_matching_claim():
    marker = {
        "advisories": [
            {
                "fp": "new",
                "file": "test.py",
                "line": 1,
                "tokens": ["response", "leaks"],
                "severity": "P2",
                "non_blocking": True,
            }
        ]
    }
    unrelated = core.suppression_entry(
        {
            "file": "other.py",
            "line": 99,
            "body": "integer overflow discards checksum",
        }
    )
    assert (
        demoted_thread_identities(
            marker,
            [
                {
                    "author": "alice-agent",
                    "body": f"<!-- alice-ai-review-finding -->\n<!-- alice-ai-review-fp {json.dumps(unrelated)} -->\n**P2**",
                }
            ],
            reviewer_login="alice-agent",
            marker_namespace="alice-ai-review",
        )
        == []
    )


def test_fresh_blocker_removes_demotion_alias_from_published_marker():
    """An emptied demotion list must replace the aliases, not leave them behind."""
    finding = {
        "file": "tests/test_main.py",
        "line": 12,
        "severity": "P2",
        "body": "the retry loop never closes the response handle so sockets leak",
    }
    entry = core.suppression_entry(finding)
    fake_run, calls = _scripted_run(
        {
            ("gh", "api", "repos/o/r/issues/7/comments"): (0, "123\n"),
            ("gh", "api", "repos/o/r/pulls/7/reviews"): (0, ""),
            ("gh", "api", "--method", "PATCH"): (0, "https://x/1\n"),
        }
    )
    thread = {
        "id": "old-thread",
        "isResolved": False,
        "author": "alice-agent",
        "body": (
            f"<!-- alice-ai-review-finding -->\n<!-- alice-ai-review-fp {json.dumps(entry)} -->\n"
            "**P2** — response leak"
        ),
    }
    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))
    w, _ = _publish_io(io, fake_run, fetch_review_threads=lambda repo, number: [thread])
    final = w.build_marker_state(
        head_sha="a" * 12,
        score=4,
        engine="test",
        findings=[finding],
        advisories=[{**finding, "non_blocking": True}],
    )
    assert w.publish_review(**_publish_kwargs(final_state=final))
    published = w.marker_state(calls[-1][6])
    assert published.get("non_blocking_findings", []) == []
