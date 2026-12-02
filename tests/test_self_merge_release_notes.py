"""A release-notes page copied from its tag needs no human merge (gptme#5510).

The new-docs-page rule keeps holding any added page that is not byte-identical
to ``docs/releases/vX.Y.Z.md`` at tag ``vX.Y.Z``, bar one fixed front matter.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


smc = _load(
    "self_merge_check_release_notes", ROOT / "scripts/github/self-merge-check.py"
)

REPO = "gptme/gptme"
HEAD = "abc123"
PAGE = "docs/releases/v0.39.0.md"
NOTES = b"# v0.39.0\n\nThese are the release notes.\n"
FRONT_MATTER = b"---\naudience: user\n---\n\n"


def _blob_sha(data: bytes) -> str:
    return (
        subprocess.run(
            ["git", "hash-object", "--stdin"],
            input=data,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )


def _reasons(
    head_content: bytes,
    *,
    path: str = PAGE,
    status: str = "added",
    tag_content: bytes | None = NOTES,
    listing_fails: bool = False,
) -> list[str]:
    shapes = [{"path": path, "status": status, "patch": "@@ -0,0 +1 @@\n+x\n"}]

    def read_text(args: list[str]) -> str | None:
        assert args[1] == f"repos/{REPO}/contents/docs/releases?ref={HEAD}"
        return None if listing_fails else f"{_blob_sha(head_content)} {path}"

    def read_bytes(args: list[str]) -> bytes | None:
        assert args[1] == f"repos/{REPO}/contents/{path}?ref=refs/tags/v0.39.0"
        return tag_content

    verbatim = smc.verbatim_release_notes(
        REPO, HEAD, shapes, read_text=read_text, read_bytes=read_bytes
    )
    reasons: list[str] = smc.gptme_core_route_to_erik_reasons(
        "docs(changelog): add v0.39.0 release notes", "", shapes, verbatim
    )
    return reasons


@pytest.mark.parametrize("front_matter", [b"", FRONT_MATTER])
def test_exact_copy_of_tag_notes_is_not_held(front_matter: bytes) -> None:
    assert _reasons(front_matter + NOTES) == []


@pytest.mark.parametrize(
    "head_content",
    [
        FRONT_MATTER + NOTES + b"One more line.\n",
        FRONT_MATTER + NOTES.rstrip(b"\n"),
        FRONT_MATTER + NOTES.replace(b"\n", b"\r\n"),
        b"---\naudience: user\nextra: smuggled\n---\n\n" + NOTES,
    ],
)
def test_edited_copy_stays_held(head_content: bytes) -> None:
    assert any("New docs page" in r for r in _reasons(head_content))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tag_content": None},
        {"listing_fails": True},
        {"path": "docs/releases/v0.39.0.dev20261201.md"},
        {"path": "docs/v0.39.0.md"},
    ],
)
def test_unverifiable_page_stays_held(kwargs: dict[str, Any]) -> None:
    assert any("New docs page" in r for r in _reasons(NOTES, **kwargs))


def test_evaluate_pr_applies_the_exemption() -> None:
    """The follow-up PR shape of gptme#5510, through the whole gate."""
    files = [{"path": "docs/changelog.rst"}, {"path": PAGE}]
    shapes = [
        {
            "path": "docs/changelog.rst",
            "status": "modified",
            "patch": "@@ -10,0 +11 @@\n+   releases/v0.39.0.md\n",
            "additions": 1,
        },
        {
            "path": PAGE,
            "status": "added",
            "patch": "@@ -0,0 +1 @@\n+x\n",
            "additions": 1,
        },
    ]
    pr = {
        "title": "docs(changelog): add v0.39.0 release notes",
        "body": "",
        "files": files,
        "headRefOid": HEAD,
        "author": {"login": "TimeToBuildBob"},
        "url": "https://github.com/gptme/gptme/pull/999",
    }
    with (
        patch.object(smc, "fetch_pr", return_value=pr),
        patch.object(smc, "get_gh_user", return_value="TimeToBuildBob"),
        patch.object(smc, "merge_permission", return_value=True),
        patch.object(smc, "_fetch_greptile_review_data", return_value=([], [])),
        patch.object(
            smc,
            "fetch_greptile_status",
            return_value={"has_review": False, "unresolved": 0, "total": 0},
        ),
        patch.object(smc, "greptile_summary_score", return_value=None),
        patch.object(
            smc,
            "fetch_unresolved_human_threads",
            return_value={"unresolved": 0, "total": 0, "authors": []},
        ),
        patch.object(smc, "ai_review_abstained", return_value=False),
        patch.object(
            smc,
            "fetch_ai_review_status",
            return_value={"accepted": True, "detail": "clean"},
        ),
        patch.object(smc, "_fetch_pr_file_shapes", return_value=shapes),
        patch.object(
            smc,
            "_fetch_pr_file_totals",
            return_value={"changed_files": 2, "additions": 2},
        ),
        patch.object(smc, "run_gh_checked", return_value=f"{_blob_sha(NOTES)} {PAGE}"),
        patch.object(smc, "run_gh_bytes", return_value=NOTES),
    ):
        result = smc.evaluate_pr(REPO, 999, workspace_repos=[REPO])

    assert result.category == "gptme-core-diff-shape-eligible", result.reasons
    assert f"Release notes identical to tag: {PAGE}" in result.warnings
