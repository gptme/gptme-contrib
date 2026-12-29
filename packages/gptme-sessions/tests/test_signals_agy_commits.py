"""Commits and PRs in agy runner logs must reach the shared deliverable shape."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.agy import agy_command_results
from gptme_sessions.agy_signals import _has_quiet_commit, _steps
from gptme_sessions.signals import extract_from_path

PR_URL = "https://github.com/gptme/gptme-contrib/pull/3430"
COMMIT_LINE = "[perf/cache e19eae77a] perf(usage): cache config"


def _extract(tmp_path: Path, command: str, output: str, *, code: int | None = 0) -> dict:
    # Runner output uses CRLF and states the exit code in its header.
    header = f"Duration: 48s\nCommand exited with code {code}.\n\n" if code is not None else ""
    step = {
        "conversation_id": "c1",
        "step_index": 1,
        "state": "DONE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {
            "name": "run_command",
            "parameters": {"CommandLine": command},
            "output": f"{header}Command output:\n{output}\r\n",
        },
    }
    records = [
        {"type": "session_meta", "harness": "agy", "session_id": "s1", "model": "m"},
        # The runner can repeat a terminal update; it must count once.
        {"type": "stream_event", "event": {"event": "step_update", "step_update": step}},
        {"type": "stream_event", "event": {"event": "step_update", "step_update": step}},
    ]
    path = tmp_path / "agy.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    result = extract_from_path(path)
    assert result["format"] == "agy"
    return result


def test_commit_recorded_once_in_shared_shape(tmp_path: Path) -> None:
    result = _extract(
        tmp_path, "git add x && git commit -m 'perf(usage): cache config'", COMMIT_LINE
    )
    value = "perf(usage): cache config (e19eae77a)"
    assert result["git_commits"] == [value]
    assert result["deliverables"] == [value]
    (detail,) = result["deliverable_details"]
    assert (detail["value"], detail["kind"], detail["provenance_class"]) == (
        value,
        "commit",
        "session_committed",
    )


def test_commit_line_from_another_command_is_ignored(tmp_path: Path) -> None:
    result = _extract(tmp_path, "cat old-output.txt", COMMIT_LINE)
    assert result["git_commits"] == []
    assert result["deliverables"] == []


def test_created_pr_recorded(tmp_path: Path) -> None:
    result = _extract(tmp_path, "gh pr create --title x", f"Creating pull request\r\n{PR_URL}")
    assert result["prs_submitted"] == ["PR #3430"]
    assert result["deliverables"] == [PR_URL]
    (detail,) = result["deliverable_details"]
    assert (detail["kind"], detail["provenance_class"]) == ("pull_request", "session_committed")


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("gh pr create --title x", 1),
        ("gh pr create --title x", None),
        ("gh pr view 3430", 0),
        ("rg 'gh pr create' scripts/ ; gh pr list --json url -q '.[].url'", 0),
    ],
    ids=["failed", "unknown-exit", "not-a-create", "quoted-mention"],
)
def test_unproven_pr_not_recorded(tmp_path: Path, command: str, code: int | None) -> None:
    result = _extract(tmp_path, command, PR_URL, code=code)
    assert result["prs_submitted"] == []
    assert result["deliverables"] == []


@pytest.mark.parametrize(
    "command",
    [
        'grep -rn "git commit" notes/',
        "rg -A2 'git commit' old.log",
        'rg -A2 "git commit" old.log',
        "rg 'git-safe-commit' old.log",
    ],
    ids=["grep-double", "rg-single", "rg-double", "safe-commit"],
)
def test_quoted_commit_in_read_only_command_is_not_a_commit(tmp_path: Path, command: str) -> None:
    # Exit 0, no stated subject, no failure text: only the command-position
    # check keeps old "[branch sha] subject" lines out of the deliverables.
    result = _extract(tmp_path, command, COMMIT_LINE)
    assert result["git_commits"] == []
    assert result["deliverables"] == []


def test_repeated_terminal_update_yields_one_command(tmp_path: Path) -> None:
    _extract(tmp_path, "git commit -m 'fix: y'", "[main abc1234] fix: y")
    records = [json.loads(line) for line in (tmp_path / "agy.jsonl").read_text().splitlines()]
    assert len(agy_command_results(records)) == 1


def test_stale_commit_line_in_compound_command_is_ignored(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y'",
        "[main abc1234] feat: x\r\nnothing to commit, working tree clean",
        code=1,
    )
    assert result["git_commits"] == []


@pytest.mark.parametrize(
    ("command", "output", "code"),
    [
        (
            "cat notes/last-run.txt && git commit -F /tmp/msg",
            "[main abc1234] feat: x\r\nnothing to commit",
            1,
        ),
        (
            "cat notes/last-run.txt; git commit --amend --no-edit; echo done",
            "[main abc1234] feat: x\r\nnothing to commit",
            0,
        ),
    ],
)
def test_stale_commit_line_without_stated_subject_is_ignored(
    tmp_path: Path, command: str, output: str, code: int
) -> None:
    assert _extract(tmp_path, command, output, code=code)["git_commits"] == []


def test_commit_without_stated_subject_recorded_on_success(tmp_path: Path) -> None:
    result = _extract(tmp_path, "git commit -F /tmp/msg", COMMIT_LINE)
    assert result["git_commits"] == ["perf(usage): cache config (e19eae77a)"]


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "fix: handle \\`foo\\` args"',
        'git add -A && git commit -m "fix: handle \\`foo\\` args" && git push',
    ],
    ids=["escaped-backticks", "quiet-setup-and-push"],
)
def test_shell_rewritten_subject_still_recorded(tmp_path: Path, command: str) -> None:
    result = _extract(tmp_path, command, "[main def5678] fix: handle `foo` args")
    assert result["git_commits"] == ["fix: handle `foo` args (def5678)"]


@pytest.mark.parametrize(
    "command",
    [
        "cat notes/last-run.txt && git commit -F /tmp/msg",
        "cat notes/last-run.txt; git commit -qm 'fix: y'",
        'MSG="fix: z"; git commit -m "$MSG"',
    ],
    ids=["stale-with-F", "stale-quiet-commit", "variable-subject"],
)
def test_compound_commit_with_unmatched_subject_is_not_guessed(
    tmp_path: Path, command: str
) -> None:
    result = _extract(tmp_path, command, "[main abc1234] feat: x")
    assert result["git_commits"] == []


def test_prs_listed_after_a_create_are_not_recorded(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "gh pr create --fill; gh pr list --json url -q '.[].url'",
        f"{PR_URL}\r\n{PR_URL[:-1]}1",
    )
    assert result["prs_submitted"] == []


@pytest.mark.parametrize(
    "command",
    [
        "git commit -F - <<'EOF'\nfeat: x\n\nbody line\nEOF",
        "cat > /tmp/msg <<EOF\nfeat: x\n\nbody line\nEOF\ngit commit -F /tmp/msg",
        "git add -A && cat > /tmp/msg <<'EOF'\nfeat: x\nEOF\ngit commit -F /tmp/msg && git push",
    ],
    ids=["stdin-heredoc", "heredoc-to-file", "heredoc-to-file-compound"],
)
def test_commit_with_heredoc_message_recorded(tmp_path: Path, command: str) -> None:
    # Heredoc body lines are not command steps (gptme/gptme-contrib#3446).
    result = _extract(tmp_path, command, "[main abc1234] feat: x")
    assert result["git_commits"] == ["feat: x (abc1234)"]


def test_subject_matched_stale_line_from_failed_commit_is_ignored(tmp_path: Path) -> None:
    # The cat printed an old line with the stated subject; the commit itself
    # failed (gptme/gptme-contrib#3446, review thread on #3434).
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y'",
        "[main abc1234] fix: y\r\nnothing to commit, working tree clean",
        code=1,
    )
    assert result["git_commits"] == []


def test_unknown_exit_with_clean_tree_text_does_not_credit_stale_line(
    tmp_path: Path,
) -> None:
    # Same command and output as the failed-commit stale-line case, but the
    # runner log has no "Command exited with code" line (agy_command_results
    # → exit_code None). Unknown is not a proven success, so the clean-tree
    # phrase still drops the stale line (gptme/gptme-contrib#3631 P2).
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y'",
        "[main abc1234] fix: y\r\nnothing to commit, working tree clean",
        code=None,
    )
    assert result["git_commits"] == []


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'fix: y' && git status",
        "git commit -m 'fix: y'; git status --short",
    ],
    ids=["status-and", "status-semicolon"],
)
def test_successful_commit_with_following_git_status_is_recorded(
    tmp_path: Path, command: str
) -> None:
    # A clean tree makes `git status` print "nothing to commit" after a
    # successful commit; that is not commit-failure evidence.
    result = _extract(
        tmp_path,
        command,
        "[main abc1234] fix: y\r\nnothing to commit, working tree clean",
    )
    assert result["git_commits"] == ["fix: y (abc1234)"]


def test_successful_quiet_message_commit_with_following_git_status_is_recorded(
    tmp_path: Path,
) -> None:
    # Same shape with an unstripped message: the fallback path must also keep it.
    result = _extract(
        tmp_path,
        "git commit -F /tmp/msg && git status",
        "[main abc1234] feat: x\r\nnothing to commit, working tree clean",
    )
    assert result["git_commits"] == ["feat: x (abc1234)"]


def test_failed_commit_with_git_status_is_still_ignored(tmp_path: Path) -> None:
    # A nonzero exit keeps "nothing to commit" as failure evidence, so the
    # stale line cat printed is not credited.
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y' && git status",
        "[main abc1234] fix: y\r\nnothing to commit, working tree clean",
        code=1,
    )
    assert result["git_commits"] == []


@pytest.mark.parametrize(
    "command",
    [
        "cat notes/last-run.txt && git commit -m 'fix: y' || true",
        "cat notes/last-run.txt && git commit -m 'fix: y'; echo done",
    ],
    ids=["or-true", "echo-done"],
)
def test_masked_failed_commit_exiting_zero_does_not_credit_stale_line(
    tmp_path: Path, command: str
) -> None:
    # The shell masks the failed commit, so the exit is 0, but no git status
    # step explains the clean-tree text (review of gptme/gptme-contrib#3631).
    result = _extract(
        tmp_path,
        command,
        "[main abc1234] fix: y\r\nnothing to commit, working tree clean",
    )
    assert result["git_commits"] == []


def test_failed_commit_masked_by_trailing_git_status_is_ignored(tmp_path: Path) -> None:
    # `;` lets git status exit 0 over the failed commit, and cat printed the
    # stale line (review of gptme/gptme-contrib#3631).
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt; git commit -m 'fix: y'; git status",
        "[main abc1234] fix: y\r\nnothing to commit, working tree clean",
    )
    assert result["git_commits"] == []


def test_abort_text_is_failure_evidence_even_on_a_zero_exit(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "git commit -m 'fix: y' && git status",
        "[main abc1234] fix: y\r\nAborting commit due to empty commit message.",
    )
    assert result["git_commits"] == []


def test_longer_old_subject_does_not_match_shorter_stated_one(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt; git commit -m 'fix'",
        "[main abc1234] fix: an older change",
    )
    assert result["git_commits"] == []


def test_stale_same_subject_line_before_real_commit_counts_once(tmp_path: Path) -> None:
    # Both lines carry the stated subject; git prints its own line last.
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y'",
        "[main 1111111] fix: y\r\n[main 2222222] fix: y",
    )
    assert result["git_commits"] == ["fix: y (2222222)"]


def test_two_stated_commits_both_recorded(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "git commit -m 'fix: a' && git commit -m 'fix: b'",
        "[main 1111111] fix: a\r\n[main 2222222] fix: b",
    )
    assert result["git_commits"] == ["fix: a (1111111)", "fix: b (2222222)"]


def test_repeated_stated_subject_keeps_each_commit(tmp_path: Path) -> None:
    # The same message committed in two repos: each occurrence needs its own
    # line, so the second must not collapse onto the first commit's SHA.
    result = _extract(
        tmp_path,
        "cd a && git commit -m 'chore: bump' && cd ../b && git commit -m 'chore: bump'",
        "[main 1111111] chore: bump\r\n[main 2222222] chore: bump",
    )
    assert result["git_commits"] == ["chore: bump (1111111)", "chore: bump (2222222)"]


def test_repeated_stated_subject_ignores_stale_line_before_both(tmp_path: Path) -> None:
    # cat prints an old line with the same subject; the two real commits still
    # take the two latest matching lines.
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'chore: bump' && git commit -m 'chore: bump'",
        "[main aaaa] chore: bump\r\n[main 1111111] chore: bump\r\n[main 2222222] chore: bump",
    )
    assert result["git_commits"] == ["chore: bump (1111111)", "chore: bump (2222222)"]


def test_failed_push_does_not_erase_the_commit(tmp_path: Path) -> None:
    # The commit landed; the push after it failed. Quiet git steps print no
    # "[branch sha]" line, so git's own line still proves the commit.
    result = _extract(
        tmp_path,
        "git commit -m 'fix: y' && git push",
        "[main abc1234] fix: y\r\nerror: failed to push some refs to 'origin'",
        code=1,
    )
    assert result["git_commits"] == ["fix: y (abc1234)"]


def test_failed_push_after_message_with_quoted_separators_keeps_the_commit(
    tmp_path: Path,
) -> None:
    # ';' and '&&' inside the quoted message are not step separators: the
    # fragment after them must not count as a printing step (#3688).
    result = _extract(
        tmp_path,
        "git commit -m 'fix: a; b' && git push",
        "[main abc1234] fix: a; b\r\nerror: failed to push some refs to 'origin'",
        code=1,
    )
    assert result["git_commits"] == ["fix: a; b (abc1234)"]
    result = _extract(
        tmp_path,
        'git commit -m "fix: a && b || c" && git push',
        "[main abc1234] fix: a && b || c\r\nerror: failed to push some refs to 'origin'",
        code=1,
    )
    assert result["git_commits"] == ["fix: a && b || c (abc1234)"]


def test_steps_split_only_on_unquoted_separators() -> None:
    assert _steps("git commit -m 'fix: a; b' && git push") == [
        "git commit -m 'fix: a; b' ",
        " git push",
    ]
    assert _steps('git add x; git commit -m "a && b"') == [
        "git add x",
        ' git commit -m "a && b"',
    ]


def test_steps_do_not_merge_across_apostrophe_in_comment(tmp_path: Path) -> None:
    # An apostrophe inside a '#' comment does not open a string, so adjacent
    # printing steps must stay separate from the commit step (#3689).
    command = "cat old.log # don't\ngit commit -m 'fix: y'\ncat x"
    assert _steps(command) == [
        "cat old.log # don't",
        "git commit -m 'fix: y'",
        "cat x",
    ]
    result = _extract(
        tmp_path,
        command,
        "[main abc1234] fix: y\r\n",
        code=1,
    )
    assert result["git_commits"] == []


@pytest.mark.parametrize(
    "word",
    [
        "${#files[@]}",
        "$#",
        "a#b",
        "a\\ #b",
        "a\\\n#b",
        "'#'",
        '"# x"',
        "$(printf x)#suffix",
        "<(printf x)#suffix",
        "$((1 + 2))#suffix",
    ],
)
def test_steps_split_after_a_hash_that_is_not_a_comment(word: str) -> None:
    command = f"echo {word}; git commit -m 'fix: y'; cat x"
    assert _steps(command) == [f"echo {word}", " git commit -m 'fix: y'", " cat x"]


@pytest.mark.parametrize("word", ["$(printf x)#suffix", "<(printf x)#suffix", "$((1 + 2))#suffix"])
def test_hash_attached_to_substitution_does_not_hide_a_failed_cat(
    tmp_path: Path, word: str
) -> None:
    command = f"cat old.log {word} && git commit -m 'fix: y'"
    result = _extract(tmp_path, command, "[main abc1234] fix: y\r\n", code=1)
    assert result["git_commits"] == []
    assert _steps(command) == [f"cat old.log {word} ", " git commit -m 'fix: y'"]


@pytest.mark.parametrize(
    "word",
    ["${x:- #}", "${x:= #}", "${x:+ #}", "${x/ #/replacement}", "${x:- ( #}", "${x:-${y:- #}}"],
)
def test_hash_inside_parameter_expansion_does_not_hide_printing_step(
    tmp_path: Path, word: str
) -> None:
    command = f"git commit --no-edit {word}; cat old.log"
    result = _extract(tmp_path, command, "[main abc1234] fix: y\r\n")
    assert result["git_commits"] == []
    assert _steps(command) == [f"git commit --no-edit {word}", " cat old.log"]


@pytest.mark.parametrize(
    "assignment",
    [
        "V=`git rev-parse HEAD # sha`",
        "V=`# sha`",
        "V=`(git rev-parse HEAD) # don't`",
        r"V=`echo \`date # now\` # sha`",
        "V=${x:-`date # now`}",
        "V=`echo ${x:- #}`",
        "V=`date`#suffix",
    ],
)
def test_comment_in_backticks_does_not_hide_a_printing_step(
    tmp_path: Path, assignment: str
) -> None:
    # Bash ends a comment inside `...` at the closing backtick, not at the newline.
    command = f"{assignment}; cat old.log; git commit -F /tmp/msg"
    assert _steps(command) == [assignment, " cat old.log", " git commit -F /tmp/msg"]
    result = _extract(tmp_path, command, "[main abc1234] fix: stale\r\n")
    assert result["git_commits"] == []


@pytest.mark.parametrize("substitution", ["`date # x`", "`# x`"])
def test_comment_in_backticks_does_not_hide_a_heredoc(tmp_path: Path, substitution: str) -> None:
    # Missing the `<<` left the body in, and its lines then counted as steps.
    command = f"V={substitution}; cat > /tmp/msg <<'EOF'\nfix: a; b\nEOF\ngit commit -F /tmp/msg"
    assert [s.strip() for s in _steps(command)] == [
        f"V={substitution}",
        "cat > /tmp/msg",
        "git commit -F /tmp/msg",
    ]


def test_comment_after_backticks_still_runs_to_the_newline() -> None:
    command = "V=`date # now` # don't; `x`; y\ngit commit -m 'fix: y'"
    assert _steps(command)[-1] == "git commit -m 'fix: y'"
    assert len(_steps(command)) == 2


def test_steps_find_a_comment_after_a_subshell() -> None:
    command = "(true)# don't\ngit commit -m 'fix: y'"
    assert _steps(command) == ["(true)# don't", "git commit -m 'fix: y'"]


def test_steps_find_a_comment_after_a_line_continuation() -> None:
    command = "ls \\\n# don't\ngit commit -m 'fix: y'"
    assert _steps(command)[-1] == "git commit -m 'fix: y'"


@pytest.mark.parametrize(
    "command",
    [
        "echo 'unterminated\ngit commit -m 'fix: y'\ncat x",
        r"echo $'don\'t; git commit -m fake'",
        r"git commit --no-edit; echo $'don\'t; git commit -m fake'",
        r"git commit -m $'don\'t'",
    ],
)
def test_uncertain_quotes_do_not_expose_literal_command_steps(tmp_path: Path, command: str) -> None:
    # ANSI-C quotes are valid shell input, but the masker does not track their
    # escaped apostrophe. Raw splitting must not promote their text to commands.
    assert _steps(command) == []
    result = _extract(tmp_path, command, "[main abc1234] fake\r\n")
    assert result["git_commits"] == []


def test_steps_keep_quoted_separators_after_heredoc_strip() -> None:
    # Separator offsets are found on the heredoc-stripped text and the same
    # text is sliced, so removing a body cannot shift them. The heredoc body
    # holds separators of its own, and the quoted message still does not split.
    command = (
        "cat > /tmp/msg <<'EOF'\nfix: a; b\nEOF\n"
        "git commit -F /tmp/msg && git commit -m 'fix: c; d' && git push"
    )
    assert _steps(command) == [
        "cat > /tmp/msg  ",
        "git commit -F /tmp/msg ",
        " git commit -m 'fix: c; d' ",
        " git push",
    ]


def test_failed_push_after_heredoc_and_quoted_separators_keeps_the_commit(
    tmp_path: Path,
) -> None:
    # The heredoc body's ";" is data and the quoted ";" is not a separator, so
    # neither fragment after them counts as a printing step: the quoted commit
    # is still credited after the push fails. Splitting the raw text drops it.
    result = _extract(
        tmp_path,
        "cat > /tmp/msg <<'EOF'\nfix: a; b\nEOF\n"
        "git commit -F /tmp/msg && git commit -m 'fix: c; d' && git push",
        "[main abc1234] fix: a; b\r\n[main def5678] fix: c; d\r\n"
        "error: failed to push some refs to 'origin'",
        code=1,
    )
    assert result["git_commits"] == ["fix: c; d (def5678)"]


def test_failed_step_that_may_print_before_commit_is_not_credited(tmp_path: Path) -> None:
    # exit 1 with a printing step in the compound: the line may be cat's, and
    # the commit may never have run.
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y'",
        "[main 1111111] fix: y",
        code=1,
    )
    assert result["git_commits"] == []


def test_quiet_commit_does_not_suppress_another_commit(tmp_path: Path) -> None:
    # The quiet commit prints nothing; the other commit still printed its line,
    # and cat before them does not make it ambiguous.
    result = _extract(
        tmp_path,
        "cat old.log && git commit -m 'fix: a' && git commit -qm 'fix: b'",
        "[main 1111111] fix: a",
    )
    assert result["git_commits"] == ["fix: a (1111111)"]


def test_quiet_subject_is_not_credited_from_a_stale_line(tmp_path: Path) -> None:
    # "fix: b" belongs to the quiet commit, so the line cat printed is stale.
    result = _extract(
        tmp_path,
        "cat old.log && git commit -m 'fix: a' && git commit -qm 'fix: b'",
        "[main 1111111] fix: a\r\n[main abc1234] fix: b",
    )
    assert result["git_commits"] == ["fix: a (1111111)"]


def test_attached_short_argument_is_not_a_quiet_flag() -> None:
    # "-mquiet" passes "quiet" as the message; only a cluster char is a flag.
    assert not _has_quiet_commit("git commit -mquiet")
    assert not _has_quiet_commit("git commit -mq")
    assert _has_quiet_commit("git commit -qm 'fix: y'")
    assert _has_quiet_commit("git commit --quiet -m 'fix: y'")


@pytest.mark.parametrize(
    ("command", "output"),
    [
        # -q: git printed nothing, so the only matching line is cat's.
        ("cat notes/last-run.txt; git commit -qm 'fix: y'", "[main abc1234] fix: y"),
        ("cat notes/last-run.txt; git commit --quiet -m 'fix: y'", "[main abc1234] fix: y"),
        # A later step printed the same subject: which line is git's is unknown.
        (
            "git commit -m 'fix: y' && cat old.log",
            "[main 2222222] fix: y\r\n[main abc1234] fix: y",
        ),
    ],
    ids=["quiet-bundled", "quiet-long", "later-step-prints"],
)
def test_stale_line_with_stated_subject_is_not_credited(
    tmp_path: Path, command: str, output: str
) -> None:
    assert _extract(tmp_path, command, output)["git_commits"] == []


@pytest.mark.parametrize("separator", [" && ", "; ", "\n"])
def test_printing_between_commits_does_not_replace_first_sha(
    tmp_path: Path, separator: str
) -> None:
    result = _extract(
        tmp_path,
        separator.join(["git commit -m 'fix: a'", "cat old.log", "git commit -m 'fix: b'"]),
        "[main 1111111] fix: a\r\n[main abc1234] fix: a\r\n[main 2222222] fix: b",
    )
    # The first subject is ambiguous; retain the independently matched second
    # commit, never cat's stale SHA for the first.
    assert result["git_commits"] == ["fix: b (2222222)"]
    assert result["deliverables"] == ["fix: b (2222222)"]
    assert [d["value"] for d in result["deliverable_details"]] == ["fix: b (2222222)"]


def test_quiet_letter_inside_the_message_is_not_a_quiet_flag(tmp_path: Path) -> None:
    result = _extract(
        tmp_path, "git commit -m 'fix: -q handling'", "[main abc1234] fix: -q handling"
    )
    assert result["git_commits"] == ["fix: -q handling (abc1234)"]


@pytest.mark.parametrize(
    "command",
    [
        "git -C /tmp/worktrees/x add -A && git -C /tmp/worktrees/x commit -F /tmp/msg",
        "GIT_AUTHOR_NAME=Bob git add x && git commit -F /tmp/msg",
        "git -c core.hooksPath=/dev/null add x && git commit -F /tmp/msg",
        'git -C "/tmp/work tree" add x && git -C "/tmp/work tree" commit -F /tmp/msg',
        "git --git-dir=/tmp/x/.git --work-tree=/tmp/x add x && git commit -F /tmp/msg",
    ],
    ids=["dash-C", "env-prefix", "dash-c", "quoted-dash-C", "git-dir-work-tree"],
)
def test_quiet_step_with_git_global_options_is_credited(tmp_path: Path, command: str) -> None:
    # gptme-contrib#3718: off-repo worktrees put -C before the subcommand.
    result = _extract(tmp_path, command, COMMIT_LINE)
    assert result["git_commits"] == ["perf(usage): cache config (e19eae77a)"]


def test_dash_C_git_status_after_commit_is_recorded(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "git -C /tmp/wt commit -F /tmp/msg && git -C /tmp/wt status",
        "[main abc1234] feat: x\r\nnothing to commit, working tree clean",
    )
    assert result["git_commits"] == ["feat: x (abc1234)"]


def test_dash_C_non_quiet_step_still_blocks_the_fallback(tmp_path: Path) -> None:
    # Global options do not make an arbitrary subcommand quiet: "log" can print
    # an old "[branch sha] subject"-like line, so the no-subject fallback stays off.
    result = _extract(
        tmp_path, "git -C /tmp/wt log -1 && git -C /tmp/wt commit -F /tmp/msg", COMMIT_LINE, code=1
    )
    assert result["git_commits"] == []


def test_quoted_assignments_without_git_fail_fast() -> None:
    # Overlapping word alternatives made this backtrack exponentially
    # (about 2 minutes at 30 assignments) before returning no match.
    import time

    from gptme_sessions.agy_signals import _QUIET_STEP_RE

    for word in ('"{}"', "'{}'"):
        step = " ".join(f"A{i}={word.format(i)}" for i in range(40)) + " make"
        start = time.monotonic()
        assert _QUIET_STEP_RE.match(step) is None
        assert time.monotonic() - start < 1.0
    options = "git " + " ".join(f'-c "k{i}=v"' for i in range(40)) + " log"
    start = time.monotonic()
    assert _QUIET_STEP_RE.match(options) is None
    assert time.monotonic() - start < 1.0


def _planner(step_index: int, *commands: str) -> dict:
    return {
        "step_index": step_index,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "created_at": "2026-12-24T10:00:00Z",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": c}} for c in commands],
    }


def _write_brain(home: Path, *records: dict) -> None:
    logs = home / ".gemini/antigravity-cli/brain/c1/.system_generated/logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


LONG_BODY = "## Summary\n" + "Reads the usage cache once per run. " * 20
PR_COMMAND = f"cd /tmp/w && gh pr create --title 'perf: cache' --body '{LONG_BODY}'"
# The cut falls inside the file list, so the commit itself is lost.
COMMIT_COMMAND = (
    "git add "
    + " ".join(f"src/usage/cache_{i:02}.py" for i in range(30))
    + " && git commit -m 'perf(usage): cache config'"
)


def _cut(command: str) -> str:
    # What the runner stream keeps: 512 characters and an ellipsis.
    assert len(command) > 512
    return command[:512] + "\u2026"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("AGY_BRAIN_DIR", raising=False)
    return home


def test_cut_pr_create_is_credited_from_the_brain_log(tmp_path: Path, home: Path) -> None:
    _write_brain(home, _planner(0, PR_COMMAND))
    assert _extract(tmp_path, _cut(PR_COMMAND), PR_URL)["deliverables"] == [PR_URL]


def test_cut_commit_is_credited_from_the_brain_log(tmp_path: Path, home: Path) -> None:
    _write_brain(home, _planner(0, COMMIT_COMMAND))
    result = _extract(tmp_path, _cut(COMMIT_COMMAND), COMMIT_LINE)
    assert result["git_commits"] == ["perf(usage): cache config (e19eae77a)"]


@pytest.mark.parametrize(
    "records",
    [
        pytest.param([], id="no planner step"),
        pytest.param([_planner(0, "gh pr list")], id="another command"),
        # Only the planner step right before the tool step issued it.
        pytest.param([_planner(-1, PR_COMMAND), _planner(0, "gh pr list")], id="older step"),
        pytest.param([_planner(1, PR_COMMAND)], id="not an earlier step"),
        # Parallel calls that differ after the cut: which one ran is unknown.
        pytest.param([_planner(0, PR_COMMAND, PR_COMMAND + " --draft")], id="ambiguous"),
    ],
)
def test_cut_command_stays_cut_without_one_exact_source(
    tmp_path: Path, home: Path, records: list[dict]
) -> None:
    _write_brain(home, *records)
    assert _extract(tmp_path, _cut(PR_COMMAND), PR_URL)["deliverables"] == []


def test_cut_command_without_a_brain_log_is_left_alone(tmp_path: Path, home: Path) -> None:
    assert _extract(tmp_path, _cut(PR_COMMAND), PR_URL)["deliverables"] == []


def test_command_one_character_over_the_limit_is_restored(tmp_path: Path, home: Path) -> None:
    command = PR_COMMAND[:512] + "'"
    _write_brain(home, _planner(0, command))
    assert _extract(tmp_path, _cut(command), PR_URL)["deliverables"] == [PR_URL]


def test_cut_command_without_a_home_directory_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    monkeypatch.delenv("AGY_BRAIN_DIR", raising=False)
    assert _extract(tmp_path, _cut(PR_COMMAND), PR_URL)["deliverables"] == []


def test_brain_dir_override_is_used(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    _write_brain(other, _planner(0, PR_COMMAND))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(other / ".gemini/antigravity-cli/brain"))
    assert _extract(tmp_path, _cut(PR_COMMAND), PR_URL)["deliverables"] == [PR_URL]
