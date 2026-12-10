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


# --- Release-docs follow-up: README News + version bump (gptme/gptme#5761) ---
#
# Erik approved (2026-12-07): the follow-up may self-merge when every file has
# the exact release-docs shape for the verified version. README.md otherwise
# trips the spec-like-doc stop, which held every such PR.

V = "0.39.0"
SPEC_REASON = "Touches spec-like documentation requiring human review"
LINK = f"https://github.com/gptme/gptme/releases/tag/v{V}"
README = (
    "@@ -101,6 +101,7 @@ development.\n \n ## 📢 News\n \n"
    f"+- **2026-12-02** - [v{V}]({LINK}): MCP tools and fixes\n"
    " - **2026-09** - [v0.34.0](https://github.com/gptme/gptme/releases/tag/"
    "v0.34.0): older\n"
)
PYPROJECT = (
    '@@ -1,6 +1,6 @@\n [project]\n name = "gptme"\n-version = "0.35.1"\n'
    f'+version = "{V}"\n description = "x"\n'
)
LOCK = (
    '@@ -2128,7 +2128,7 @@ wheels = [\n \n [[package]]\n name = "gptme"\n'
    f'-version = "0.35.1"\n+version = "{V}"\n source = {{ editable = "." }}\n'
)


def _followup_shapes(**overrides: str) -> list[dict[str, Any]]:
    patches = {
        "docs/changelog.rst": f"@@ -10,0 +11 @@\n+   releases/v{V}.md\n",
        "README.md": README,
        "pyproject.toml": PYPROJECT,
        "packages/gptme-acp/pyproject.toml": PYPROJECT.replace(
            '"gptme"', '"gptme-acp"'
        ),
        "uv.lock": LOCK,
        **overrides,
    }
    shapes: list[dict[str, Any]] = [
        {"path": PAGE, "status": "added", "patch": "@@ -0,0 +1 @@\n+x\n"}
    ]
    shapes += [
        {"path": path, "status": "modified", "patch": patch}
        for path, patch in patches.items()
    ]
    for shape in shapes:
        shape["additions"] = shape["patch"].count("\n+")
    return shapes


def _evaluate(
    shapes: list[dict[str, Any]],
    *,
    head_notes: bytes = NOTES,
    totals: dict[str, int] | None | bool = True,
) -> Any:
    files = [{"path": shape["path"]} for shape in shapes]
    pr = {
        "title": f"docs(changelog): add v{V} release notes",
        "body": "",
        "files": files,
        "headRefOid": HEAD,
        "author": {"login": "TimeToBuildBob"},
        "url": "https://github.com/gptme/gptme/pull/999",
    }
    if totals is True:
        totals = {
            "changed_files": len(shapes),
            "additions": sum(shape.get("additions") or 0 for shape in shapes),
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
        patch.object(smc, "_fetch_pr_file_shapes", return_value=shapes) as fetch,
        patch.object(smc, "_fetch_pr_file_totals", return_value=totals),
        patch.object(
            smc, "run_gh_checked", return_value=f"{_blob_sha(head_notes)} {PAGE}"
        ),
        patch.object(smc, "run_gh_bytes", return_value=NOTES),
    ):
        result = smc.evaluate_pr(REPO, 999, workspace_repos=[REPO])
    result.shapes_fetched = fetch.called
    return result


def test_release_docs_followup_is_eligible() -> None:
    result = _evaluate(_followup_shapes())
    assert result.category == "gptme-core-diff-shape-eligible", result.reasons
    assert SPEC_REASON not in result.reasons
    assert f"Release notes identical to tag: {PAGE}" in result.warnings
    assert any(
        w.startswith(f"Release-docs follow-up for v{V}:") for w in result.warnings
    )


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param(
            {"README.md": README + "-- **2026-08** - removed entry\n"},
            id="readme-removal",
        ),
        pytest.param(
            {"README.md": README.replace(" ## 📢 News\n", " ## Install\n")},
            id="readme-outside-news",
        ),
        pytest.param(
            {"pyproject.toml": PYPROJECT.replace(f'"{V}"', '"0.40.0"')},
            id="pyproject-wrong-version",
        ),
        pytest.param(
            {
                "pyproject.toml": PYPROJECT
                + '@@ -40,2 +40,3 @@\n     "click",\n+    "evil",\n     "rich",\n'
            },
            id="pyproject-dependency-added",
        ),
        pytest.param(
            {"uv.lock": LOCK.replace('name = "gptme"', 'name = "anthropic"')},
            id="lock-other-package",
        ),
    ],
)
def test_tampered_followup_stays_held(overrides: dict[str, str]) -> None:
    result = _evaluate(_followup_shapes(**overrides))
    assert result.category is None
    assert SPEC_REASON in result.reasons
    assert any(
        w.startswith("Release-docs follow-up not proven:") for w in result.warnings
    )


def test_followup_with_unverified_page_stays_held() -> None:
    result = _evaluate(_followup_shapes(), head_notes=NOTES + b"edited\n")
    assert result.category is None
    assert SPEC_REASON in result.reasons
    assert any("New docs page" in r for r in result.reasons)


@pytest.mark.parametrize("extra", ["docs/index.rst", "gptme/util.py", "AGENTS.md"])
def test_second_unrelated_file_is_held_without_reading_shapes(extra: str) -> None:
    shapes = _followup_shapes()
    shapes.append(
        {"path": extra, "status": "modified", "patch": "@@ -1 +1,2 @@\n x\n+y\n"}
    )
    shapes[-1]["additions"] = 1
    result = _evaluate(shapes)
    assert result.category is None
    assert SPEC_REASON in result.reasons
    assert not result.shapes_fetched


def test_incomplete_read_keeps_the_readme_hold() -> None:
    result = _evaluate(_followup_shapes(), totals=None)
    assert result.category is None
    assert SPEC_REASON in result.reasons
    assert any(r.startswith("Could not read the complete") for r in result.reasons)
