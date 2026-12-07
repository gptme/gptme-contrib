"""The release-docs follow-up shape that waives the README hold (gptme#5761).

Erik approved (2026-12-07): the post-release docs PR may self-merge when every
file has the exact release-docs shape for the one version whose notes page is
verified identical to its tag. Anything else returns no version.
"""

from __future__ import annotations

from typing import Any

import pytest
from gptme_review.release_notes_exemption import release_docs_followup

V = "0.40.0"
PAGE = f"docs/releases/v{V}.md"
LINK = f"https://github.com/gptme/gptme/releases/tag/v{V}"

README = (
    "@@ -101,6 +101,8 @@ development.\n"
    " \n"
    " ## 📢 News\n"
    " \n"
    f"+- **2026-12-20** - [v{V}]({LINK}): Thing one,\n"
    "+  and thing two\n"
    " - **2026-12-02** - [v0.39.0](https://github.com/gptme/gptme/releases/tag/"
    "v0.39.0): older\n"
    " - **2026-09** - older still\n"
)
PYPROJECT = (
    "@@ -1,6 +1,6 @@\n"
    " [project]\n"
    ' name = "gptme"\n'
    '-version = "0.39.0"\n'
    f'+version = "{V}"\n'
    ' description = "Powerful AI agent"\n'
    " authors = [\n"
)
ACP = PYPROJECT.replace('"gptme"', '"gptme-acp"')
LOCK = (
    "@@ -2128,7 +2128,7 @@ wheels = [\n"
    " \n"
    " [[package]]\n"
    ' name = "gptme"\n'
    '-version = "0.39.0"\n'
    f'+version = "{V}"\n'
    ' source = { editable = "." }\n'
    " dependencies = [\n"
)
CHANGELOG = (
    "@@ -8,6 +8,7 @@ The changelog\n"
    " .. toctree::\n"
    "    :maxdepth: 1\n"
    " \n"
    f"+   releases/v{V}.md\n"
    "    releases/v0.39.0.md\n"
)


def shapes(**patches: str | None) -> list[dict[str, Any]]:
    """The full follow-up; a keyword overrides one file's patch (None drops it)."""
    files = {
        "docs/changelog.rst": CHANGELOG,
        "README.md": README,
        "pyproject.toml": PYPROJECT,
        "packages/gptme-acp/pyproject.toml": ACP,
        "uv.lock": LOCK,
        "tests/test_docs_changelog.py": "@@ -1 +1 @@\n-a\n+b\n",
    }
    keys = {
        "changelog": "docs/changelog.rst",
        "readme": "README.md",
        "pyproject": "pyproject.toml",
        "acp": "packages/gptme-acp/pyproject.toml",
        "lock": "uv.lock",
    }
    for key, patch in patches.items():
        files[keys[key]] = patch  # type: ignore[assignment]
    out: list[dict[str, Any]] = [
        {"path": PAGE, "status": "added", "patch": "@@ -0,0 +1 @@\n+x\n"}
    ]
    out += [
        {"path": path, "status": "modified", "patch": patch}
        for path, patch in files.items()
        if patch is not None
    ]
    return out


def version(file_shapes: list[dict[str, Any]], verbatim=(PAGE,)) -> str | None:
    return release_docs_followup(file_shapes, set(verbatim))[0]


def test_full_followup_is_proven() -> None:
    assert release_docs_followup(shapes(), {PAGE}) == (V, "")


@pytest.mark.parametrize("drop", ["readme", "pyproject", "acp", "lock", "changelog"])
def test_subset_of_the_followup_is_proven(drop: str) -> None:
    assert version(shapes(**{drop: None})) == V


def test_page_not_verbatim_is_not_proven() -> None:
    assert version(shapes(), verbatim=()) is None


def test_second_release_page_is_not_proven() -> None:
    extra = {"path": "docs/releases/v0.39.1.md", "status": "added", "patch": "+x"}
    assert version([*shapes(), extra], verbatim=(PAGE, extra["path"])) is None


@pytest.mark.parametrize(
    "extra",
    [
        {"path": "docs/index.rst", "status": "modified", "patch": "@@ -1 +1 @@\n+x"},
        {"path": "gptme/cli/main.py", "status": "modified", "patch": "@@ -1 +1 @@\n+x"},
        {"path": "AGENTS.md", "status": "modified", "patch": "@@ -1 +1 @@\n+x"},
    ],
)
def test_second_unrelated_file_is_not_proven(extra: dict[str, Any]) -> None:
    result, why = release_docs_followup([*shapes(), extra], {PAGE})
    assert result is None
    assert extra["path"] in why


def test_missing_patch_is_not_proven() -> None:
    file_shapes = shapes()
    for shape in file_shapes:
        if shape["path"] == "README.md":
            del shape["patch"]
    assert version(file_shapes) is None


def test_renamed_file_is_not_proven() -> None:
    file_shapes = shapes()
    file_shapes[1]["previous_path"] = "docs/old.rst"
    assert version(file_shapes) is None


@pytest.mark.parametrize(
    "readme",
    [
        # A removed line anywhere in README.
        README.replace(
            " - **2026-09** - older still\n", "-- **2026-09** - older still\n"
        ),
        # Added outside News (no News heading before the additions).
        README.replace(" ## 📢 News\n", " ## Getting started\n"),
        # News bullet appended below the existing entries, not prepended.
        README.replace(f"+- **2026-12-20** - [v{V}]({LINK}): Thing one,\n", "").replace(
            "+  and thing two\n", ""
        )
        + f"+- **2026-12-20** - [v{V}]({LINK}): late\n",
        # Bullet links another release.
        README.replace(f"tag/v{V}", "tag/v0.39.0"),
        # Not a bullet.
        README.replace("+- **2026-12-20**", "+**2026-12-20**"),
        # A second, unindented added line (a new block, not a continuation).
        README.replace("+  and thing two\n", "+## Sponsored\n"),
        # A blank added line splitting off a following block.
        README.replace("+  and thing two\n", "+\n+  indented\n"),
        # A second hunk with additions elsewhere in README.
        README + "@@ -300,3 +302,4 @@\n context\n+- extra\n context\n",
        # Additions not contiguous.
        README.replace("+  and thing two\n", "   context\n+  and thing two\n"),
    ],
)
def test_tampered_readme_is_not_proven(readme: str) -> None:
    assert version(shapes(readme=readme)) is None


@pytest.mark.parametrize(
    "pyproject",
    [
        # Wrong version.
        PYPROJECT.replace(f'+version = "{V}"', '+version = "0.40.1"'),
        # A dependency added alongside the bump.
        PYPROJECT + "@@ -40,3 +40,4 @@ dependencies = [\n"
        '     "click",\n+    "evil-package",\n     "rich",\n',
        # Version moved backwards.
        PYPROJECT.replace('-version = "0.39.0"', '-version = "0.41.0"'),
        # A version key outside [project].
        PYPROJECT.replace(" [project]\n", " [tool.other]\n"),
        # A pre-release old version that does not parse.
        PYPROJECT.replace('-version = "0.39.0"', '-version = "0.39.0rc1"'),
        # Only an addition.
        PYPROJECT.replace('-version = "0.39.0"\n', ""),
        # A no-newline marker.
        PYPROJECT + "\\ No newline at end of file\n",
        # Text before the first hunk.
        "garbage\n" + PYPROJECT,
    ],
)
def test_tampered_pyproject_is_not_proven(pyproject: str) -> None:
    assert version(shapes(pyproject=pyproject)) is None


def test_acp_pyproject_must_name_gptme_acp() -> None:
    assert version(shapes(acp=PYPROJECT)) is None


@pytest.mark.parametrize(
    "lock",
    [
        # Another package's version.
        LOCK.replace(' name = "gptme"\n', ' name = "anthropic"\n'),
        # A second edit elsewhere in the lock.
        LOCK + "@@ -10,3 +10,3 @@\n [[package]]\n-x\n+y\n",
        # Wrong version.
        LOCK.replace(f'+version = "{V}"', '+version = "0.41.0"'),
    ],
)
def test_tampered_lock_is_not_proven(lock: str) -> None:
    assert version(shapes(lock=lock)) is None


@pytest.mark.parametrize(
    "changelog",
    [
        CHANGELOG.replace(f"releases/v{V}.md", "releases/v0.41.0.md"),
        CHANGELOG + "@@ -20,1 +21,1 @@\n-old\n+new\n",
        CHANGELOG.replace(f"+   releases/v{V}.md\n", f"+   releases/v{V}.md\n+   x\n"),
    ],
)
def test_tampered_changelog_is_not_proven(changelog: str) -> None:
    assert version(shapes(changelog=changelog)) is None
