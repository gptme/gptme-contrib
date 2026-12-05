"""Disposition rows: when a retired AI-review finding stops blocking (ErikBjare/bob#1810)."""

from __future__ import annotations

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def _disposition_thread(w, fp: str, *, outdated: bool | None) -> dict:
    """A resolved, unreplied P1 thread written by the bound reviewer."""
    marker = w.inline_finding_marker()
    prefix = marker.replace("-finding -->", "-fp ")
    body = (
        f"{marker}\n"
        f'{prefix}{{"fp": "{fp}", "file": "billing.py", "line": 42}} -->\n'
        "\U0001f6d1 **P1** — a cancel before the final usage chunk bills only visible output"
    )
    thread = {"id": f"PRRT_{fp}", "isResolved": True, "replyCount": 0, "body": body}
    if outdated is not None:
        thread["isOutdated"] = outdated
    return thread


@pytest.mark.parametrize(
    ("outdated", "superseded"), [(True, True), (False, False), (None, False)]
)
def test_retirement_supersedes_only_when_the_flagged_lines_changed(
    alice_io, outdated, superseded
):
    """ErikBjare/bob#1810 (gptme/gptme-cloud#1430): a later pass omitting a P1
    retires it into `auto_resolved`, but that alone is not a fix. Only an
    outdated thread (lines changed after posting) is superseded; otherwise the
    row blocks until a reply disposes it."""
    w = writer.bind_io(alice_io)
    fp = "cf0fa961d63c"
    rows = w.build_disposition_rows(
        [_disposition_thread(w, fp, outdated=outdated)], {}, [], auto_resolved={fp}
    )
    assert rows[0]["superseded"] is superseded
    assert rows[0]["blocking"] is (not superseded)
    if not superseded:
        assert "retired by the reviewer on unchanged lines" in rows[0]["shortfall"]
