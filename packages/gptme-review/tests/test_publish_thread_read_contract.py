"""publish_review keeps its bool contract when demotion aliases cannot be read."""

import sys
from pathlib import Path

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_writer import (  # noqa: E402
    _AdvisoryHost,
    _Lock,
    _publish_kwargs,
)


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def test_unreadable_thread_list_for_demotions_refuses_instead_of_raising(
    alice_io, capsys
):
    """A non_blocking advisory reads demotion aliases; unreadable must return False.

    The demotion-alias read can raise now that an unreadable thread list is
    fail-closed. ``publish_review`` documents a bool return and its direct host
    (ai-review-publish-local) only checks that bool, so a raise would crash it
    instead of skipping the run.
    """

    def _raise(repo, number):
        raise writer.ReviewError(f"cannot read review threads for {repo}#{number}")

    alice_io.fetch_review_threads = _raise
    alice_io._publication_lock = lambda repo, number: _Lock()
    w = writer.bind_io(alice_io)
    assert (
        w.publish_review(
            **_publish_kwargs(
                final_state={
                    "sha": "a" * 12,
                    "advisories": [{"title": "adv", "non_blocking": True}],
                }
            ),
            host=_AdvisoryHost(),
        )
        is False
    )
    err = capsys.readouterr().err
    assert "not publishing this run" in err
