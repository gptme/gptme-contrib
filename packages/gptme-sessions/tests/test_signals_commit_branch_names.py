"""``_COMMIT_RE`` must accept every branch label git prints in its commit summary.

git prints ``[<branch> <sha>] <subject>`` where ``<branch>`` can contain ``.``,
``@``, ``+`` (e.g. ``release-1.2``, ``dependabot/...-1.2.3``, ``user@fix``), and
for a detached HEAD it prints ``[detached HEAD <sha>]``. The old pattern only
allowed ``[a-zA-Z0-9_/-]`` so those commits never reached ``git_commits`` and the
session was graded at the 0.25 floor despite committing.
"""

import pytest

from gptme_sessions.signals import extract_signals, extract_signals_cc, grade_signals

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


# Captured from real git; each prints "[detached HEAD <sha>]" for a rewritten commit.
_REBASE_RUNS = [
    (
        "git rebase -i HEAD~2",
        "Rebasing (2/2)\r[detached HEAD 868424d] c2\n"
        " Date: Mon Dec 21 04:58:43 2026 +0000\n"
        " 2 files changed, 2 insertions(+)\n"
        "\r\x1b[KSuccessfully rebased and updated refs/heads/master.\n",
    ),
    (
        "git rebase --continue",
        "[detached HEAD 0f01be0] side4\n"
        " 1 file changed, 1 insertion(+), 1 deletion(-)\n"
        "\r\x1b[KSuccessfully rebased and updated refs/heads/side.\n",
    ),
]


@pytest.mark.parametrize(("command", "result"), _REBASE_RUNS)
def test_rebase_rewrites_are_not_credited_as_commits(command, result):
    signals = extract_signals_cc(_bash("t1", command, result))

    assert signals["git_commits"] == []


@pytest.mark.parametrize(("command", "result"), _REBASE_RUNS)
def test_rebase_rewrites_are_not_credited_by_gptme_extractor(command, result):
    msgs = [
        {"role": "assistant", "content": f"```shell\n{command}\n```"},
        {"role": "system", "content": result, "timestamp": "2026-12-21T01:00:05Z"},
    ]

    assert extract_signals(msgs)["git_commits"] == []


def test_detached_head_commit_is_credited_by_gptme_extractor():
    msgs = [
        {"role": "assistant", "content": '```shell\ngit commit -m "fix: thing"\n```'},
        {
            "role": "system",
            "content": "[detached HEAD abc1234] fix: thing\n 1 file changed",
            "timestamp": "2026-12-21T01:00:05Z",
        },
    ]

    assert extract_signals(msgs)["git_commits"] == ["fix: thing (abc1234)"]
