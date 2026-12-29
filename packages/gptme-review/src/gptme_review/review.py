"""Peer entry point for one PR review: ``python -m gptme_review.review OWNER/REPO N``.

Writer-port slice 3c. The reviewer identity comes from
``AI_REVIEW_REVIEWER_LOGIN`` and ``AI_REVIEW_MARKER_NAMESPACE``; both are
required, because there is no package-default identity to post under.
Routing is OpenRouter-only with the package REVIEW key, unless
``AI_REVIEW_CLAUDE_MODEL`` moves it to the host's own Claude Code login
(:mod:`gptme_review.claude_host`). The advertised maintainer commands are
review-only (:func:`gptme_review.writer.default_io`).
Hosts with a subscription panel, agent engine, verifier or ledgers keep their
own entry point and bind :mod:`gptme_review.writer` with their own namespace.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

from gptme_review import claude_host, lifecycle, writer
from gptme_review.core import ReviewError
from gptme_review.shard import EXIT_DEFERRED
from gptme_review.sweep import sweep_identity

LOGIN_ENV = "AI_REVIEW_REVIEWER_LOGIN"
NAMESPACE_ENV = "AI_REVIEW_MARKER_NAMESPACE"


def main(argv: Sequence[str] | None = None) -> int:
    login = os.environ.get(LOGIN_ENV, "").strip()
    namespace = os.environ.get(NAMESPACE_ENV, "").strip()
    if not login or not namespace:
        print(
            f"error: set {LOGIN_ENV} and {NAMESPACE_ENV}; "
            "there is no default reviewer identity",
            file=sys.stderr,
        )
        return 2
    try:
        identity = sweep_identity(login, namespace)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    io = writer.default_io(identity)
    if claude_model := os.environ.get(claude_host.MODEL_ENV, "").strip():
        io = claude_host.use_claude(io, claude_model)
    bound = writer.bind_io(io)
    with lifecycle.lifecycle_context() as run:
        try:
            result: int = bound.review_main(argv, description=__doc__)
        except SystemExit as exc:
            # argparse validation raises SystemExit before any return path, so
            # without this the ledger would miss those runs entirely.
            code = exc.code if isinstance(exc.code, int) else 1
            run.finish("completed" if code == 0 else "failed", exit_code=code)
            raise
        except ReviewError as exc:
            # review_main raises ReviewError for ordinary GitHub-API faults
            # (unreadable comment list, unverifiable CI checks). Without this
            # handler the process dies with a traceback and exit 1, skipping
            # run.finish() and the documented exit 2 "cannot read" refusal.
            print(f"error: {exc}", file=sys.stderr)
            run.finish("failed", exit_code=2)
            return 2
        # A planned deferral (shard-wave or REVIEW-key budget) spends nothing and
        # is not a failure; recording it as "failed" would skew the lifecycle
        # failure-rate accounting. Exit 1 paths already set their own outcome
        # (``set_outcome("timed_out"/"failed")``), which ``finish`` preserves.
        deferred = result == EXIT_DEFERRED
        run.finish(
            "completed" if result == 0 or deferred else "failed", exit_code=result
        )
        return result


if __name__ == "__main__":
    sys.exit(main())
