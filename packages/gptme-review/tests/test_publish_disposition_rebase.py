"""A publish rebases onto a disposition re-render that landed mid-review."""

import json
import sys
from pathlib import Path

import pytest
from gptme_review import writer
from gptme_review.disposition_race import dispositions_only_change
from gptme_review.sweep import sweep_identity

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_writer import (  # noqa: E402
    _AdvisoryHost,
    _publish_io,
    _publish_kwargs,
    _scripted_run,
)


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def test_predicate_needs_parsed_states_on_both_sides():
    assert not dispositions_only_change({}, {"dispositions": {"a": {}}})
    assert not dispositions_only_change({"sha": "x"}, {"sha": "x"})
    assert dispositions_only_change({"sha": "x"}, {"sha": "x", "dispositions": {}})


_PRIOR_STATE = {"sha": "b" * 12, "history": [], "dispositions": {"fp1": {"r": "old"}}}


def _marker(state, note=""):
    return f"## old review{note}\n\n<!-- alice-ai-review {json.dumps(state)} -->"


def _run_publish_against(alice_io, current_state, *, current_id=123, note=""):
    fake_run, calls = _scripted_run(
        {
            ("gh", "api", "repos/o/r/pulls/7/reviews"): (0, ""),
            ("gh", "api", "--method", "PATCH"): (0, "https://x/1\n"),
        }
    )
    existing = {"id": 123, "body": _marker(_PRIOR_STATE)}
    current = {"id": current_id, "body": _marker(current_state, note)}
    w, _ = _publish_io(alice_io, fake_run, current=current)
    ok = w.publish_review(
        **_publish_kwargs(
            existing=existing,
            previous_state=_PRIOR_STATE,
            final_state={"sha": "a" * 12, "dispositions": _PRIOR_STATE["dispositions"]},
        ),
        host=_AdvisoryHost(),
    )
    return ok, calls, w


def test_publish_rebases_onto_a_mid_review_disposition_rerender(alice_io, capsys):
    """A dispose during inference must not discard the finished review.

    Four PM sessions in 15h (gptme/gptme#6118, #6130, #6144, #6205) lost a
    current-head review to "review marker changed" after disposing an old
    finding while it ran. The publish must also keep the newer map, or it
    erases the disposition it raced with.
    """
    newer = {"fp1": {"r": "old"}, "fp2": {"r": "fixed"}}
    ok, calls, w = _run_publish_against(
        alice_io, {**_PRIOR_STATE, "dispositions": newer}, note="\n\nDisposed."
    )
    assert ok is True
    assert "rebased onto a disposition re-render" in capsys.readouterr().out
    final = calls[-1][6]
    assert final.startswith("body=")
    state = w.marker_state(final[len("body=") :])
    assert state["sha"] == "a" * 12
    assert state["dispositions"] == newer


@pytest.mark.parametrize(
    ("current_state", "current_id"),
    [
        # Another publisher completed a different head.
        ({**_PRIOR_STATE, "sha": "c" * 12, "dispositions": {}}, 123),
        # Same state, but the marker comment was replaced.
        ({**_PRIOR_STATE, "dispositions": {"fp2": {"r": "x"}}}, 456),
        # Only the visible body changed: not a re-render we can identify.
        (_PRIOR_STATE, 123),
    ],
)
def test_publish_still_aborts_on_non_disposition_marker_changes(
    alice_io, capsys, current_state, current_id
):
    note = "\n\nedited" if current_state is _PRIOR_STATE else ""
    ok, calls, _ = _run_publish_against(
        alice_io, current_state, current_id=current_id, note=note
    )
    assert ok is False
    assert "review marker changed without completing" in capsys.readouterr().err
    assert calls == []
