"""``_COMMIT_RE`` must accept every branch label git prints in its commit summary.

git prints ``[<branch> <sha>] <subject>`` where ``<branch>`` can contain ``.``,
``@``, ``+`` (e.g. ``release-1.2``, ``dependabot/...-1.2.3``, ``user@fix``), and
for a detached HEAD it prints ``[detached HEAD <sha>]``. The old pattern only
allowed ``[a-zA-Z0-9_/-]`` so those commits never reached ``git_commits`` and the
session was graded at the 0.25 floor despite committing.
"""

import pytest

from gptme_sessions.signals import extract_signals_cc, grade_signals

_BRANCH_LABELS = [
    "master",
    "main",
    "release-1.2",
    "dependabot/npm_and_yarn/foo-1.2.3",
    "user@fix",
    "feat/x+1",
    "detached HEAD",
]


def _bash(tool_id: str, command: str, result: str) -> list[dict]:
    return [
        {
            "type": "assistant",
            "cwd": "/home/bob/bob",
            "timestamp": "2026-12-21T01:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": "Bash",
                        "input": {"command": command, "cwd": "/home/bob/bob"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-21T01:00:05Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": result,
                        "is_error": False,
                    }
                ]
            },
        },
    ]


@pytest.mark.parametrize("label", _BRANCH_LABELS)
def test_commit_summary_on_any_branch_label_is_credited(label):
    result = f"[{label} abc1234] fix: thing\n 1 file changed, 2 insertions(+)"
    signals = extract_signals_cc(_bash("t1", 'git commit -m "fix: thing"', result))

    assert signals["git_commits"] == ["fix: thing (abc1234)"]
    assert grade_signals(signals) >= 0.6


def test_root_commit_marker_still_matches():
    result = "[master (root-commit) abc1234] feat: initial\n 1 file changed"
    signals = extract_signals_cc(_bash("t1", 'git commit -m "feat: initial"', result))

    assert signals["git_commits"] == ["feat: initial (abc1234)"]


@pytest.mark.parametrize(
    "result",
    [
        "[INFO] abc1234 finished",
        # Timestamped log line: `:` is not allowed in a git ref name, so this
        # must not be read as branch `12:00:01` + sha `deadbeef`.
        "[12:00:01 deadbeef] done",
        "[foo~1 abc1234] tagged",
        "[foo^ abc1234] caret",
        "[foo?bar abc1234] glob",
        "[foo*bar abc1234] glob",
        "[foo\\bar abc1234] backslash",
    ],
)
def test_non_commit_bracket_line_is_not_credited(result):
    # Lines that are not git commit summaries must not be counted.
    signals = extract_signals_cc(_bash("t1", "make build", result))

    assert signals["git_commits"] == []
    assert grade_signals(signals) < 0.6
