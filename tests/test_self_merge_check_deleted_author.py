"""A PR from a deleted account has author: null in the GitHub response."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_self_merge_check import (  # type: ignore[import-not-found]  # noqa: E402
    _make_clean_pr_data,
    _stub_external_merge_checks,  # noqa: F401  (autouse fixture)
    self_merge_check,
)


def test_evaluate_pr_deleted_author_is_not_eligible() -> None:
    """A PR from a deleted account has author: null; block it instead of crashing."""
    with (
        patch.object(
            self_merge_check,
            "fetch_pr",
            return_value=_make_clean_pr_data(author=None),
        ),
        patch.object(self_merge_check, "get_gh_user", return_value="TimeToBuildBob"),
        patch.object(
            self_merge_check, "_fetch_greptile_review_data", return_value=([], [])
        ),
        patch.object(
            self_merge_check,
            "fetch_greptile_status",
            return_value={"has_review": True, "unresolved": 0, "total": 1},
        ),
        patch.object(self_merge_check, "greptile_summary_score", return_value=None),
        patch.object(
            self_merge_check,
            "fetch_unresolved_human_threads",
            return_value={"unresolved": 0, "total": 0, "authors": []},
        ),
        patch.object(
            self_merge_check,
            "fetch_ai_review_status",
            return_value={"accepted": True, "detail": "AI review accepted"},
        ),
    ):
        result = self_merge_check.evaluate_pr(
            "gptme/gptme-contrib",
            999,
            workspace_repos=["gptme/gptme-contrib"],
        )

    assert not result.eligible
    assert "PR author is , expected TimeToBuildBob" in result.reasons
