"""A finished verdict survives a refused read between analysis and publication."""

import sys
from pathlib import Path

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_writer import (  # noqa: E402
    _AdvisoryHost,
    _bound_with,
    _Lock,
    _publish_kwargs,
    _scripted_run,
)


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


@pytest.fixture
def waits(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(writer.time, "sleep", slept.append)
    return slept


def _publisher(alice_io, refusals: int):
    """A writer whose marker read is refused *refusals* times, then answers."""
    fake_run, calls = _scripted_run(
        {
            ("gh", "api", "repos/o/r/issues/7/comments"): (0, "123\n"),
            ("gh", "api", "repos/o/r/pulls/7/reviews"): (0, ""),
            ("gh", "api", "--method", "PATCH"): (0, "https://x/1\n"),
        }
    )
    left = [refusals]

    def _find(repo, number):
        if left[0]:
            left[0] -= 1
            raise writer.ReviewError(f"cannot read {repo}#{number} comments")
        return None

    lock = _Lock()
    w = _bound_with(
        alice_io,
        run=fake_run,
        find_marker_comment=_find,
        _publication_lock=lambda repo, number: lock,
    )
    return w, calls, lock


def test_refused_reads_are_waited_out_and_the_verdict_is_published(alice_io, waits):
    w, calls, lock = _publisher(alice_io, refusals=2)

    assert w.publish_review(**_publish_kwargs(), host=_AdvisoryHost(), retry_reads=True)
    assert waits == [30.0, 60.0]
    assert len(calls) == 3
    assert lock.closed


def test_a_read_that_stays_refused_publishes_nothing(alice_io, waits, capsys):
    w, calls, lock = _publisher(alice_io, refusals=99)

    assert not w.publish_review(
        **_publish_kwargs(), host=_AdvisoryHost(), retry_reads=True
    )
    assert waits == [30.0, 60.0, 120.0, 240.0]
    assert calls == []
    assert lock.closed
    assert "not publishing this run" in capsys.readouterr().err


def test_without_retry_reads_the_first_refusal_is_final(alice_io, waits):
    w, calls, _ = _publisher(alice_io, refusals=1)

    assert not w.publish_review(**_publish_kwargs(), host=_AdvisoryHost())
    assert waits == []
    assert calls == []
