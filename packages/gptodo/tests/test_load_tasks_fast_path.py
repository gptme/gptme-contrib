"""Differential tests for fast-path frontmatter parsing and single-pass count_subtasks."""

from __future__ import annotations

import pytest

from gptodo.frontmatter_compat import _fast_parse_frontmatter, frontmatter
from gptodo.utils import SubtaskCount, count_subtasks

FAST_PATH_CASES = [
    pytest.param(
        "---\nstate: todo\npriority: high\ntags:\n  - perf\n  - code\n---\n\n# Title\n",
        True,
        id="flat-with-block-list",
    ),
    pytest.param(
        "---\nstate: active\ncreated: '2026-12-24T10:28:46+00:00'\nassigned_to: \"bob\"\ntags: []\n---\nBody\n",
        True,
        id="quoted-scalars-and-empty-list",
    ),
    pytest.param(
        "---\nstate: waiting\nwaiting_for: 'external_review: PR #123'\n---\n",
        True,
        id="colon-inside-single-quotes",
    ),
    pytest.param(
        "---\nstate: todo\ndepends:\n- task-a\n- task-b\n---\n# Body",
        True,
        id="unindented-block-list",
    ),
    # Fallback cases (must return None from _fast_parse_frontmatter and match PyYAML)
    pytest.param(
        "---\nstate: todo\nsuccess_criterion: >-\n  Multi-line folded scalar.\n---\nBody\n",
        False,
        id="fallback-block-scalar",
    ),
    pytest.param(
        "---\nstate: todo\nvalue:\n  kind: internal\n  note: nested\n---\nBody\n",
        False,
        id="fallback-nested-dict",
    ),
    pytest.param(
        "---\nstate: todo\nparallelizable: true\nwaiting_spell_count: 2\n---\nBody\n",
        False,
        id="fallback-bool-and-int",
    ),
    pytest.param(
        "---\nstate: todo\ncreated: 2026-12-24\n---\nBody\n",
        False,
        id="fallback-unquoted-date",
    ),
    pytest.param(
        "---\nstate: todo # inline comment\n---\nBody\n",
        False,
        id="fallback-inline-comment",
    ),
    pytest.param(
        "---\n# leading comment\nstate: todo\n---\nBody\n",
        False,
        id="fallback-comment-line",
    ),
    pytest.param(
        "---\nstate: todo\nnote: 'it''s escaped'\n---\nBody\n",
        False,
        id="fallback-escaped-single-quote",
    ),
    pytest.param(
        '---\nstate: todo\nnote: "line1\\nline2"\n---\nBody\n',
        False,
        id="fallback-escaped-double-quote",
    ),
    pytest.param(
        "---\nstate: todo\nempty_key:\npriority: high\n---\nBody\n",
        False,
        id="fallback-null-key",
    ),
    pytest.param(
        "---\r\nstate: todo\r\n---\r\nBody\r\n",
        False,
        id="fallback-crlf",
    ),
    pytest.param(
        "# No frontmatter at all\n\nJust markdown.\n",
        False,
        id="fallback-no-frontmatter",
    ),
]


@pytest.mark.parametrize(("raw", "expect_fast"), FAST_PATH_CASES)
def test_fast_frontmatter_matches_pyyaml(raw: str, expect_fast: bool) -> None:
    fast = _fast_parse_frontmatter(raw)
    assert (fast is not None) is expect_fast

    actual = frontmatter.loads(raw)
    expected = frontmatter._module.loads(raw)
    assert dict(actual.metadata) == dict(expected.metadata)
    assert actual.content == expected.content
    for k in expected.metadata:
        assert type(actual.metadata[k]) is type(expected.metadata[k])


def test_fast_frontmatter_with_bom() -> None:
    raw = "\ufeff---\nstate: todo\npriority: high\n---\n\n# BOM task\n"
    post = frontmatter.loads(raw)
    assert post.metadata == {"state": "todo", "priority": "high"}
    assert post.content == "# BOM task"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("- [x] a\n- [ ] b\n- ✅ c\n- 🏃 d\n", SubtaskCount(2, 4, 0)),
        ("- [-] skipped\n- [SKIP] also skipped\n", SubtaskCount(0, 2, 2)),
        ("- [x] ~~struck done~~\n- [ ] ~~struck pending~~\n", SubtaskCount(0, 2, 2)),
        (
            "- [-] Use - [ ] thing (deferred: X)\n- [SKIP] Had - [x] inside\n- [x] real\n",
            SubtaskCount(1, 3, 2),
        ),
        (
            "- [x] ~~struck~~ - [ ] trailing pending\n",
            SubtaskCount(0, 2, 1),
        ),
        (
            "1. [x] ordered done\n2) [ ] ordered pending\n* [x] star done\n+ [ ] plus pending\n",
            SubtaskCount(2, 4, 0),
        ),
        (
            "> - [x] quoted done\n> 1. [ ] quoted pending\n> - [-] quoted skip\n",
            SubtaskCount(1, 3, 1),
        ),
    ],
)
def test_count_subtasks_single_pass_edge_cases(content: str, expected: SubtaskCount) -> None:
    assert count_subtasks(content) == expected
