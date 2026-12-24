"""Which new gptme modules may merge without Erik (gptme_review.internal_modules)."""

from __future__ import annotations

import pytest
from gptme_review.internal_modules import MAX_ADDED_LINES, new_modules_are_internal

NEW = "gptme/guards/_new.py"


def _shape(line: str | None, added: int = 5) -> dict:
    body = None if line is None else "\n".join([f"+{line}"] + ["+x"] * (added - 1))
    patch = None if body is None else f"@@ -0,0 +1,{added} @@\n{body}"
    return {"path": NEW, "status": "added", "additions": added, "patch": patch}


@pytest.mark.parametrize(
    "title",
    ["refactor(server): extract validation", "fix(guards): refuse secrets", "perf: x"],
)
def test_plain_plumbing_is_internal(title: str) -> None:
    assert new_modules_are_internal(title, [_shape("def check(): ...")], {NEW})


@pytest.mark.parametrize("title", ["feat(guards): ask first (#1)", "fix(api)!: drop x"])
def test_feature_and_breaking_titles_are_not(title: str) -> None:
    assert not new_modules_are_internal(title, [_shape("def check(): ...")], {NEW})


@pytest.mark.parametrize(
    "line",
    [
        "    register_hook(remind)",
        "tool = ToolSpec(",
        '@api.route("/avatar")',
        "import click",
        'os.environ.get("GPTME_BASH")',
        'config.get_env_bool("GPTME_X")',
    ],
)
def test_user_visible_lines_are_not(line: str) -> None:
    assert not new_modules_are_internal("fix(x): y", [_shape(line)], {NEW})


def test_moved_lines_are_not_new_but_each_removal_counts_once() -> None:
    line = 'config.get_env_bool("GPTME_X")'
    old = {
        "path": "gptme/old.py",
        "status": "modified",
        "additions": 0,
        "patch": f"@@ @@\n-{line}",
    }
    assert new_modules_are_internal("refactor: move", [_shape(line), old], {NEW})
    twice = _shape(f"{line}\n+{line}")
    assert not new_modules_are_internal("refactor: move", [twice, old], {NEW})


@pytest.mark.parametrize(
    "line",
    [
        "tool = ToolSpec(",
        "import click",
        "@click.pass_context",
        "    register_hook(remind)",
        "value = os.environ.get(",  # the name is on the next line
        "value = os.environ[name]",
        'value = os.getenv(name, "GPTME_X")',
        'register_hook(os.environ["GPTME_X"])',
    ],
)
def test_a_removed_twin_does_not_clear_a_registration_or_unnamed_read(
    line: str,
) -> None:
    old = {
        "path": "gptme/tools/foo.py",
        "status": "removed",
        "additions": 0,
        "patch": f"@@ @@\n-{line}",
    }
    assert not new_modules_are_internal("refactor: x", [_shape(line), old], {NEW})


def test_size_bound_and_unreadable_patch_fail_closed() -> None:
    ok, big = MAX_ADDED_LINES, MAX_ADDED_LINES + 1
    assert new_modules_are_internal("fix: x", [_shape("y", ok)], {NEW})
    assert not new_modules_are_internal("fix: x", [_shape("y", big)], {NEW})
    assert not new_modules_are_internal("fix: x", [_shape(None)], {NEW})


@pytest.mark.parametrize(
    ("additions", "patch", "internal"),
    [
        (0, None, True),  # a binary, a pure rename or a deletion adds no line
        (3, None, False),
        (None, "@@ @@\n+x", False),
        (MAX_ADDED_LINES, "@@ @@\n+x", False),  # GitHub's count, not the patch's
    ],
)
def test_other_files_count_with_githubs_own_number(
    additions: int | None, patch: str | None, internal: bool
) -> None:
    data = {"path": "gptme/data/models.json", "additions": additions, "patch": patch}
    shapes = [_shape("def check(): ..."), data]
    assert new_modules_are_internal("fix: x", shapes, {NEW}) is internal
