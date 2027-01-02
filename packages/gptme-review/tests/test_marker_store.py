"""The marker on an advisory private fork, where PR comments do not exist.

``_Fork`` answers like GitHub did for a real ``gptme/*-ghsa-*`` fork on
2026-12-22: every ``issues/*`` call is a 404, ``pulls/{n}/reviews`` works, a
submitted review can be edited with PUT and cannot be deleted.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from gptme_review import marker_store, writer
from gptme_review.core import ReviewError
from gptme_review.sweep import sweep_identity

REVIEWS = "repos/o/r/pulls/7/reviews"


class _Fork:
    def __init__(self, *, has_issues=False, comment_error="gh: Not Found (HTTP 404)"):
        self.has_issues = has_issues
        self.comment_error = comment_error
        self.reviews: list[dict] = []
        self.updated: dict[int, str] = {}
        self.clock = 0
        self.graphql_ok = True
        self.writes: list[tuple[str, str]] = []

    def _touch(self, review_id):
        self.clock += 1
        self.updated[review_id] = f"2026-02-01T00:00:{self.clock:02}Z"

    def add_review(self, body, login="alice-agent"):
        n = len(self.reviews) + 1
        self.reviews.append(
            {
                "id": n,
                "body": body,
                "state": "COMMENTED",
                "submitted_at": f"2026-01-0{n}T00:00:00Z",
                "user": {"login": login},
            }
        )
        self._touch(n)
        return n

    def gh_json(self, args, timeout=60):
        path = args[1]
        if path == "graphql":
            nodes = [{"databaseId": i, "updatedAt": t} for i, t in self.updated.items()]
            pr = {"reviews": {"nodes": nodes}}
            page = {"data": {"repository": {"pullRequest": pr}}}
            return [page] if self.graphql_ok else None
        if path == "repos/o/r":
            return {"has_issues": self.has_issues}
        if path == REVIEWS:
            return [self.reviews]
        assert path.startswith("repos/o/r/issues/"), path
        return None

    def run(self, cmd, **kw):
        method = cmd[3] if cmd[2] == "--method" else None
        path = cmd[4] if method else cmd[2]
        fields = dict(
            cmd[i + 1].split("=", 1) for i, arg in enumerate(cmd) if arg == "-f"
        )
        method = method or ("POST" if fields else "GET")
        if "/issues/" in path:
            return subprocess.CompletedProcess(cmd, 1, "", self.comment_error)
        self.writes.append((method, path))
        if (method, path) == ("POST", REVIEWS):
            assert fields["event"] == "COMMENT"
            return subprocess.CompletedProcess(
                cmd, 0, f"{self.add_review(fields['body'])}\n", ""
            )
        assert method == "PUT", (method, path)
        review = self.reviews[int(path.rsplit("/", 1)[1]) - 1]
        self._touch(review["id"])
        review["body"] = fields["body"]
        return subprocess.CompletedProcess(cmd, 0, "https://x/1\n", "")


def _writer(fork, tmp_path):
    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))
    io.gh_json = fork.gh_json
    io.run = fork.run
    io._publication_lock = lambda repo, number: (tmp_path / "lock").open("a+")
    return writer.bind_io(io)


def _publish(w, sha, existing=None):
    return w.publish_review(
        repo="o/r",
        number=7,
        full_sha=sha * 40,
        summary_body="## review",
        final_state={"sha": sha * 12},
        previous_state=w.marker_state(existing["body"]) if existing else {},
        inline=[],
        existing=existing,
    )


def test_marker_round_trips_through_a_review_body(tmp_path):
    fork = _Fork()
    w = _writer(fork, tmp_path)
    assert w.find_marker_comment("o/r", 7) is None

    assert _publish(w, "a") is True
    found = w.find_marker_comment("o/r", 7)
    assert w.marker_state(found["body"])["sha"] == "a" * 12

    # A re-review edits the same review instead of stacking a second one.
    assert _publish(w, "b", existing=found) is True
    assert len(fork.reviews) == 1
    assert w.marker_state(w.find_marker_comment("o/r", 7)["body"])["sha"] == "b" * 12
    assert fork.writes == [("POST", REVIEWS)] + [("PUT", f"{REVIEWS}/1")] * 3


def test_unreviewable_marker_is_created_and_updated_as_a_review(tmp_path):
    fork = _Fork()
    w = _writer(fork, tmp_path)
    assert w.record_unreviewable("o/r", 7, "a" * 40, None, {}, "too big") is True
    found = w.find_marker_comment("o/r", 7)
    assert w.marker_state(found["body"])["unreviewable"]["sha"] == "a" * 40
    assert w.record_unreviewable("o/r", 7, "b" * 40, found, {}, "too big") is True
    assert len(fork.reviews) == 1
    found = w.find_marker_comment("o/r", 7)
    assert w.marker_state(found["body"])["unreviewable"]["sha"] == "b" * 40


def test_duplicate_review_markers_are_retired_not_deleted(tmp_path):
    fork = _Fork()
    w = _writer(fork, tmp_path)
    marker = "<!-- alice-ai-review {} -->"
    fork.add_review(marker)
    fork.add_review(marker, login="mallory")  # a pasted copy carries no state
    fork.add_review("plain human-style review")
    fork.add_review(marker)

    assert w.find_marker_comment("o/r", 7, cleanup=False)["id"] == 4
    assert fork.writes == []
    assert w.find_marker_comment("o/r", 7)["id"] == 4
    assert fork.writes == [("PUT", f"{REVIEWS}/1")]
    assert fork.reviews[0]["body"] == marker_store.RETIRED_REVIEW_BODY
    assert [c["id"] for c in w._find_all_marker_comments("o/r", 7)] == [4]


def test_the_last_edited_duplicate_is_kept_not_the_last_created(tmp_path):
    """Two hosts race: the first one's finished verdict must survive cleanup."""
    fork = _Fork()
    w = _writer(fork, tmp_path)
    assert _publish(w, "a") is True
    first = w.find_marker_comment("o/r", 7)
    fork.add_review("<!-- alice-ai-review-publishing {} -->")
    marker_store.update_marker(fork.run, "o/r", 7, first, first["body"])

    kept = w.find_marker_comment("o/r", 7)
    assert kept["id"] == first["id"]
    assert w.marker_state(kept["body"])["sha"] == "a" * 12
    assert fork.reviews[1]["body"] == marker_store.RETIRED_REVIEW_BODY


def test_unreadable_edit_times_only_matter_among_duplicates(tmp_path):
    fork = _Fork()
    fork.add_review("<!-- alice-ai-review {} -->")
    fork.graphql_ok = False
    w = _writer(fork, tmp_path)
    assert w.find_marker_comment("o/r", 7)["id"] == 1  # one marker: no ordering
    fork.add_review("<!-- alice-ai-review {} -->")
    with pytest.raises(ReviewError, match="cannot read"):
        w.find_marker_comment("o/r", 7)
    assert fork.writes == []


def test_a_review_graphql_has_not_indexed_does_not_hide_the_marker(tmp_path):
    """A human's or a just-created review lagging in GraphQL is not a marker."""
    fork = _Fork()
    w = _writer(fork, tmp_path)
    assert _publish(w, "a") is True
    fork.add_review("plain review")
    del fork.updated[2]  # GraphQL has not caught up with the new review
    found = w.find_marker_comment("o/r", 7)
    assert w.marker_state(found["body"])["sha"] == "a" * 12


@pytest.mark.parametrize(
    "fork",
    [
        _Fork(comment_error="gh: API rate limit exceeded (HTTP 403)"),
        _Fork(has_issues=True),
    ],
    ids=["refused-not-missing", "issues-enabled"],
)
def test_other_comment_failures_never_reach_the_review_store(fork, tmp_path):
    """Reading reviews here would report "no marker" and stack a second one."""
    w = _writer(fork, tmp_path)
    with pytest.raises(ReviewError, match="cannot read"):
        w.find_marker_comment("o/r", 7)
    proc, marker = marker_store.create_marker(fork.gh_json, fork.run, "o/r", 7, "body")
    assert proc.returncode != 0 and marker == {}
    assert w.record_unreviewable("o/r", 7, "a" * 40, None, {}, "too big") is False
    assert fork.writes == []


def test_a_recovered_comment_read_is_an_error_not_an_empty_list():
    """The first read failed, the probe worked: transient, so no verdict."""
    fork = _Fork()

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, json.dumps([]), "")

    assert marker_store.read_candidates(fork.gh_json, run, "o/r", 7) is None


def test_a_hung_publisher_does_not_block_the_next_one(monkeypatch, capsys):
    monkeypatch.setattr(writer, "PUBLICATION_LOCK_WAIT_SEC", 0.5)
    marker = f"lock-test-{os.getpid()}"
    fork = _Fork()
    io = writer.default_io(sweep_identity("alice-agent", marker))
    io.gh_json, io.run = fork.gh_json, fork.run
    w = writer.bind_io(io)
    lock = Path(f"/tmp/{marker}-publish-o-r-7.lock")
    hold = (
        "import fcntl, sys, time; f = open(sys.argv[1], 'a+');"
        "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", hold, str(lock)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        assert _publish(w, "a") is False
        assert fork.writes == []
        assert "not publishing this run" in capsys.readouterr().err
        holder.kill()
        holder.wait()
        assert _publish(w, "a") is True
    finally:
        holder.kill()
        holder.wait()
        lock.unlink(missing_ok=True)
