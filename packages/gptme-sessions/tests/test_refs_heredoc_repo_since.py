"""``refs`` finds a PR opened with a heredoc body, and never answers a wrong "no"."""

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import session_index
from gptme_sessions.github_refs import RefEvent, _repo_flag_slug, extract_refs
from gptme_sessions.index_cli import _parse_since, refs_command
from gptme_sessions.transcript import NormalizedMessage

URL = "https://github.com/o/r/pull/102"
TEXT = """## Summary
It's "done" with `code`, (parens) and $5; see https://github.com/x/y/pull/9
Closes #12
"""


def refs(
    command: str, output: str | None = URL
) -> list[tuple[str | None, int | None, str, int | None]]:
    call = NormalizedMessage(
        role="assistant",
        content="",
        tool_name="Bash",
        tool_input={"command": command},
        tool_call_id="t",
    )
    result = NormalizedMessage(
        role="tool_result", content=output or "", tool_result=output, tool_call_id="t"
    )
    events: list[RefEvent] = extract_refs([call, result] if output is not None else [call])
    return [(e.repo, e.number, e.action, e.ok) for e in events]


CREATED = ("o/r", 102, "created", 1)
LINKED = ("o/r", 12, "linked", 1)


@pytest.mark.parametrize(
    "command",
    [
        f"gh pr create -R o/r --title x --body \"$(cat <<'EOF'\n{TEXT}EOF\n)\"",
        f"gh pr create -R o/r --body \"$(cat <<'EOF'\n{TEXT}EOF\n)\" --title x --draft",
        f"gh pr create -R o/r --title x --body-file - <<'EOF'\n{TEXT}EOF",
        f"gh pr create -R o/r --title x -F - <<'EOF'\n{TEXT}EOF\n",
        f"gh pr create -R o/r --title x --body-file=- <<'EOF'\n{TEXT}EOF\n",
        f"gh pr create -R o/r --title x -F- <<'EOF'\n{TEXT}EOF\n",
        'gh pr create -R o/r --title x --body "$(cat <<EOF\nCloses #12\nEOF\n)"',
    ],
)
def test_pr_with_a_heredoc_body_is_credited(command: str) -> None:
    assert refs(command) == [CREATED, LINKED]


def test_heredoc_body_after_a_push_still_links() -> None:
    command = (
        "git push -u origin fix && gh pr create -R o/r --title 'fixes #3' "
        f"--body \"$(cat <<'EOF'\n{TEXT}EOF\n)\""
    )
    assert ("o/r", 12, "linked", None) in refs(command)
    assert not [r for r in refs(command) if r[1] in (3, 9)]


def test_heredoc_body_in_a_shell_script_argument_links() -> None:
    command = f"(gh pr create -R o/r --title x --body \"$(cat <<'EOF'\n{TEXT}EOF\n)\")"
    assert refs(command) == [("o/r", 12, "linked", None)]


def test_stdin_heredoc_in_a_subshell_links() -> None:
    command = f"(cd wt && gh pr create -R o/r --title x -F - <<'EOF'\n{TEXT}EOF\n)"
    assert refs(command) == [("o/r", 12, "linked", None)]


def test_equal_commands_keep_their_own_stdin_heredoc() -> None:
    comment = "gh pr comment 5 -R o/r -F - <<'EOF'\nFixes #{}\nEOF\n"
    rows = refs(comment.format(1) + comment.format(2), "")
    assert [r[:2] for r in rows if r[2] == "linked"] == [("o/r", 1), ("o/r", 2)]


def test_heredoc_before_the_arguments_does_not_hide_them() -> None:
    assert refs("gh api --input - <<'EOF' repos/o/r/pulls/5/comments\n{}\nEOF", "") == [
        ("o/r", 5, "commented", 1)
    ]


def test_a_quoted_heredoc_example_swallows_no_commands() -> None:
    command = (
        "# e.g. gh pr create --body \"$(cat <<'EOF'\n"
        "gh pr merge 5 -R o/r\n"
        "gh pr create -R o/r --title x --body \"$(cat <<'EOF'\nCloses #12\nEOF\n)\""
    )
    assert refs(command) == [("o/r", 5, "merged", None), ("o/r", 12, "linked", None)]


def test_commands_named_in_a_heredoc_body_are_not_actions() -> None:
    body = "It's ready:\n1) then run\ngh pr merge 5 -R o/r\n"
    command = f"gh pr comment 102 -R o/r --body \"$(cat <<'EOF'\n{body}EOF\n)\""
    assert refs(command, "") == [("o/r", 102, "commented", 1)]


def test_body_read_from_a_file_does_not_hide_the_pr() -> None:
    assert refs('gh pr create -R o/r --title x --body "$(cat body.md)"') == [CREATED]


@pytest.mark.parametrize(
    "body",
    [
        "$(cat body.md >&2)",
        "$(cat body.md; gh pr view 102 -R o/r)",
        "$(./make-body.sh)",
        "$(cat <<EOF\n$(./make-body.sh)\nEOF\n)",
    ],
)
def test_other_substitutions_still_leave_the_output_unclaimed(body: str) -> None:
    rows = refs(f'gh pr create -R o/r --title x --body "{body}"')
    assert not [r for r in rows if r[2] == "created"]


def test_heredoc_of_another_command_links_nothing() -> None:
    rows = refs(
        "cat > notes.md <<'EOF'\nCloses #7\nEOF\n"
        "gh pr create -R o/r --title x --body-file - <<'EOF'\nCloses #12\nEOF"
    )
    assert rows == [("o/r", 12, "linked", None)]


@pytest.mark.parametrize(
    "flag, repo",
    [
        ('-R "$REPO"', None),
        ("--repo=$REPO", None),
        ('-R "${OWNER}/r"', None),
        ('-R "$(cat repo.txt)"', None),
        ("-R ghe.example.com/o/r", None),
        ("-R O/R", "o/r"),
        ("-R github.com/o/r", "o/r"),
        ("-R https://github.com/o/r.git", "o/r"),
    ],
)
def test_only_a_named_repo_is_stored(flag: str, repo: str | None) -> None:
    assert refs(f"gh pr comment 12 {flag} -b done", "ok") == [(repo, 12, "commented", 1)]


def test_a_variable_repo_is_not_replaced_by_the_checkout(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/here/checkout.git\n'
    )
    command = f'cd {tmp_path} && gh pr view 12 -R "$REPO"'
    assert [r[0] for r in refs(command)] == [None]


@pytest.mark.parametrize(
    "command, repo",
    [
        ('REPO=O/R; gh pr view 12 -R "$REPO"', "o/r"),
        ("cd /x && R='o/r'\ngh pr view 12 --repo ${R}", None),
        ('R=o/r N=12; gh api "repos/$R/pulls/12"', "o/r"),
        ("R=o/r; (gh pr view 12 -R $R)", "o/r"),
        ("R=o/r; echo $(gh pr view 12 -R $R)", "o/r"),
        ("R=o/r\nfor n in 1 2; do gh pr view 12 -R $R; done # for all of R", "o/r"),
        ("cd /x || exit 1\nR=o/r\ngh pr view 12 -R $R", "o/r"),
        ("R=o/r; if true; then gh pr view 12 -R $R; fi", "o/r"),
        (
            "for f in a b; do if true; then echo; fi; done; "
            "if test $F; then R=o/r; fi; gh pr view 12 -R $R",
            None,
        ),
        ("if a; then if b; then :; fi; R=o/r; fi; gh pr view 12 -R $R", None),
        ('if [ -n "$F" ]; then R=o/r; fi; gh pr view 12 -R $R', None),
        ('if [ -n "$F" ]; then\n  R=o/r\nfi\ngh pr view 12 -R $R', None),
        ('[ -n "$R" ] || R=o/r; gh pr view 12 -R $R', None),
        ('[ -n "$F" ] && R=o/r; gh pr view 12 -R $R', None),
        ("f() { R=o/r; }; gh pr view 12 -R $R", None),
        ("R=o/r; unset R; gh pr view 12 -R $R", None),
        ("gh pr view 12 -R $R; R=o/r; gh pr view 13 -R $R", None),
        ("(gh pr view 12 -R $R); R=o/r", None),
        ("R=o/r; (R=$X; gh pr view 12 -R $R)", None),
        ("R=o/r; R=x/y; gh pr view 12 -R $R", None),
        ("R=o/r; for R in a/b c/d; do gh pr view 12 -R $R; done", None),
        ("R=o/r; read -r R < f; gh pr view 12 -R $R", None),
        ("R=o/r gh pr view 12 -R $R", None),
        ("true | R=o/r; gh pr view 12 -R $R", None),
        ("R=o/r | cat; gh pr view 12 -R $R", None),
        ("R=o/r & gh pr view 12 -R $R", None),
        ("R=o/r && true & gh pr view 12 -R $R", None),
        ("R=o/r && true | cat & gh pr view 12 -R $R", None),
        ("R=o/r && gh pr view 12 -R $R", "o/r"),
        ("R=o/r; gh pr view 12 -R $R 2>&1 | cat", "o/r"),
        ("sleep 1 & R=o/r; gh pr view 12 -R $R", "o/r"),
        ("(R=o/r); gh pr view 12 -R $R", None),
        ("R=$1; gh pr view 12 -R $R", None),
        ("OR=o/r; gh pr view 12 -R $R", None),
    ],
)
def test_a_repo_variable_set_once_in_the_command_is_resolved(
    command: str, repo: str | None
) -> None:
    assert [(r[0], r[2]) for r in refs(command) if r[1] == 12] == [(repo, "viewed")]


@pytest.mark.parametrize("assignment", ["OUT=$(R=o/r)", "OUT=`R=o/r`", 'OUT="$(R=o/r)"'])
def test_a_substitution_assignment_cannot_escape_to_the_parent(assignment: str) -> None:
    assert refs(f'{assignment}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


def test_a_cat_heredoc_example_in_a_subshell_comment_hides_no_command() -> None:
    command = "(\n# example $(cat <<'true'\ngh pr merge 5 -R o/r\ntrue\n)"
    assert refs(command) == [("o/r", 5, "merged", None)]


@pytest.mark.parametrize(
    "redirects, expected",
    [
        ("<<'A' <<'B'", [("o/r", 2, "linked", 1)]),
        ("3<<'A' <<'B'", [("o/r", 2, "linked", 1)]),
        ("<<'A' 3<<'B'", [("o/r", 1, "linked", 1)]),
        ("0<<'A' 3<<'B'", [("o/r", 1, "linked", 1)]),
        ("3<<'A' 4<<'B'", []),
    ],
)
def test_only_the_last_stdin_heredoc_is_a_comment_body(redirects: str, expected: list) -> None:
    command = f"gh pr comment 5 -R o/r -F - {redirects}\nCloses #1\nA\nCloses #2\nB\n"
    assert refs(command, "") == [("o/r", 5, "commented", 1)] + expected


@pytest.mark.parametrize("separator", ["; ", "\n", " && "])
@pytest.mark.parametrize("inherited", ["", "R=x/y; "])
def test_a_cd_guarded_assignment_is_not_an_unconditional_repo(
    separator: str, inherited: str
) -> None:
    command = inherited + "cd /does-not-exist && R=o/r" + separator + 'gh pr view 12 -R "$R"'
    assert refs(command) == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("source", ["cat", "stdin"])
@pytest.mark.parametrize("expansion", ["$N", "${N}", "$((N))", "$?", "$$", "$1"])
def test_dynamic_unquoted_heredoc_links_are_not_literal(source: str, expansion: str) -> None:
    body = f"Closes #12{expansion}\n"
    argument = (
        f'--body "$(cat <<EOF\n{body}EOF\n)"' if source == "cat" else f"-F - <<EOF\n{body}EOF\n"
    )
    assert refs(f"N=3; gh pr comment 5 -R o/r {argument}", "") == [("o/r", 5, "commented", None)]


@pytest.mark.parametrize("source", ["cat", "stdin"])
def test_quoted_heredoc_dollars_remain_literal(source: str) -> None:
    body = "Closes #12$N\n"
    argument = (
        f"--body \"$(cat <<'EOF'\n{body}EOF\n)\""
        if source == "cat"
        else f"-F - <<'EOF'\n{body}EOF\n"
    )
    assert refs(f"gh pr comment 5 -R o/r {argument}", "") == [("o/r", 5, "commented", 1), LINKED]


@pytest.mark.parametrize(
    "redirect, linked",
    [
        ("</dev/null", False),
        ("0</dev/null", False),
        ("<&3", False),
        ("0<&3", False),
        ("0>&3", False),
        ("0>/dev/null", False),
        ("<&-", False),
        ("<>/dev/null", False),
        ("<<<'empty'", False),
        ("3</dev/null", True),
        ("3<&0", True),
        ("2>/dev/null", True),
        ("--title x3</dev/null", False),
        ("--title '3'</dev/null", False),
        ("--title '</dev/null'", True),
        (r"--title \</dev/null", True),
    ],
)
@pytest.mark.parametrize("later", [True, False])
def test_a_later_stdin_redirect_replaces_a_heredoc(
    redirect: str, linked: bool, later: bool
) -> None:
    redirects = f"<<'EOF' {redirect}" if later else f"{redirect} <<'EOF'"
    command = f"gh pr comment 5 -R o/r -F - {redirects}\nCloses #12\nEOF\n"
    assert refs(command, "") == [("o/r", 5, "commented", 1)] + (
        [LINKED] if linked or not later else []
    )


@pytest.mark.parametrize("wrapper", ["env", "env --", "command env", "timeout 1 env"])
def test_an_environment_only_command_cannot_assign_a_parent_repo(wrapper: str) -> None:
    assert refs(f'{wrapper} R=o/r; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("flag", ["--body", "-b", "--title", "-t", "--label", "-l"])
@pytest.mark.parametrize("value", ["--body-file=-", "-F-", "--body-file", "-F"])
def test_an_option_value_is_not_a_stdin_body_flag(flag: str, value: str) -> None:
    command = f"gh pr comment 5 -R o/r {flag} '{value}' <<'EOF'\nCloses #12\nEOF\n"
    assert refs(command, "") == [("o/r", 5, "commented", 1)]


@pytest.mark.parametrize("flag", ["--body-file", "-F"])
def test_a_real_body_file_is_consumed_not_read_as_a_reference(flag: str) -> None:
    """``notes.txt`` is the flag's value: not a positional and not a body."""
    assert refs(f"gh pr comment 5 -R o/r {flag} notes.txt", "") == [("o/r", 5, "commented", 1)]


@pytest.mark.parametrize(
    "value",
    [
        "owner/repo",
        "Owner/Repo",
        "owner/repo.git",
        "owner/repo.git/",
        "github.com/owner/repo/",
        "https://github.com/owner/repo",
    ],
)
def test_repo_flag_accepts_the_forms_gh_accepts(value: str) -> None:
    assert _repo_flag_slug(value) == "owner/repo"


@pytest.mark.parametrize("value", ["$REPO", "gitlab.com/owner/repo", "owner/repo#12", "-"])
def test_repo_flag_rejects_what_it_cannot_resolve(value: str) -> None:
    assert _repo_flag_slug(value) is None


@pytest.mark.parametrize("source", ["cat", "stdin"])
@pytest.mark.parametrize("quoted", [False, True])
def test_a_backslash_newline_in_a_heredoc_is_not_a_literal_link(source: str, quoted: bool) -> None:
    delimiter = "'EOF'" if quoted else "EOF"
    body = "Closes #1\\\n2\n"
    argument = (
        f'--body "$(cat <<{delimiter}\n{body}EOF\n)"'
        if source == "cat"
        else f"-F - <<{delimiter}\n{body}EOF\n"
    )
    assert refs(f"gh pr comment 5 -R o/r {argument}", "") == [("o/r", 5, "commented", 1)] + (
        [("o/r", 1, "linked", 1)] if quoted else []
    )


@pytest.mark.parametrize("quote", ["", '"'])
@pytest.mark.parametrize("flag", ["--body", "-b", "--body="])
@pytest.mark.parametrize("wrapper", ["{}", "({})", 'echo "$({})"', "echo $({})"])
@pytest.mark.parametrize("result", ["", None])
def test_cat_heredoc_links_require_a_quoted_substitution(
    quote: str, flag: str, wrapper: str, result: str | None
) -> None:
    separator = "" if flag.endswith("=") else " "
    command = (
        f"gh pr comment 5 -R o/r {flag}{separator}{quote}$(cat <<'EOF'\nCloses #12\nEOF\n){quote}"
    )
    rows = refs(wrapper.format(command), result)
    assert [r for r in rows if r[2] == "linked"] == (
        [("o/r", 12, "linked", 1 if wrapper == "{}" and result is not None else None)]
        if quote
        else []
    )


@pytest.mark.parametrize(
    "builtin",
    [
        "read <<< x/y",
        "read -r <<< x/y",
        "read -p prompt < f",
        "read -u 3",
        "read -t 1",
        "command read <<< x/y",
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_read_invalidates_the_implicit_reply_repo(builtin: str, nested: bool) -> None:
    use = f'{builtin}; gh pr view 12 -R "$REPLY"'
    command = f"REPLY=o/r; ({use})" if nested else f"REPLY=o/r; {use}"
    assert refs(command) == [(None, 12, "viewed", None)]


def test_read_does_not_invalidate_an_unrelated_repo() -> None:
    assert refs('R=o/r; read <<< x/y; gh pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


@pytest.mark.parametrize("word", ['"R=o/r"', "'R=o/r'", r"R\=o/r", "'R'=o/r", 'R""=o/r'])
@pytest.mark.parametrize("prefix", ["", "X=a/b "])
def test_a_quoted_assignment_word_is_a_command(word: str, prefix: str) -> None:
    assert refs(f'{prefix}{word}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("assignment", ["R=o/r", "R='o/r'", 'R="o/r"', "X='a b' R=o/r"])
def test_quoting_only_an_assignment_value_still_sets_a_repo(assignment: str) -> None:
    assert refs(f'{assignment}; gh pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


@pytest.mark.parametrize("blank_lines", [0, 1, 3])
@pytest.mark.parametrize("suffix", ["", "2", "23"])
@pytest.mark.parametrize("wrapper", ["{}", 'echo "$({})"'])
def test_cat_substitution_removes_newlines_before_concatenation(
    blank_lines: int, suffix: str, wrapper: str
) -> None:
    body = "Closes #1\n" + "\n" * blank_lines
    command = f"gh pr comment 5 -R o/r --body \"$(cat <<'EOF'\n{body}EOF\n){suffix}\""
    rows = refs(wrapper.format(command), "")
    assert [r for r in rows if r[2] == "linked"] == [
        ("o/r", int("1" + suffix), "linked", 1 if wrapper == "{}" else None)
    ]


@pytest.mark.parametrize("builtin", ["readarray -t R < repos.txt", "getopts ab R -a"])
def test_builtin_writes_invalidate_a_repo_variable(builtin: str) -> None:
    assert refs(f'R=o/r; {builtin}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize(
    "argument, repo",
    [
        ("'$R'", None),
        (r"\$R", None),
        ('"\\$R"', None),
        ('"$R"', "o/r"),
        ("$R", "o/r"),
        ('"${R}"', "o/r"),
        ("'o/'\"${R#*/}\"", None),
    ],
)
def test_repo_flag_expansion_preserves_shell_quoting(argument: str, repo: str | None) -> None:
    assert refs(f"R=o/r; gh pr view 12 -R {argument}") == [(repo, 12, "viewed", None)]


@pytest.mark.parametrize(
    "argument, expected",
    [
        ("'repos/$R/pulls/12'", []),
        (r"repos/\$R/pulls/12", []),
        ('"repos/\\$R/pulls/12"', []),
        ('"repos/$R/pulls/12"', [("o/r", 12, "viewed", None)]),
        ("repos/${R}/pulls/12", [("o/r", 12, "viewed", None)]),
        ("'repos/'\"$R\"'/pulls/12'", [("o/r", 12, "viewed", None)]),
    ],
)
def test_api_expansion_preserves_shell_quoting(argument: str, expected: list) -> None:
    assert refs(f"R=o/r; gh api {argument}") == expected


@pytest.mark.parametrize("substitution", ['$(gh pr view 12 -R "$R")', '`gh pr view 12 -R "$R"`'])
@pytest.mark.parametrize("assign_first", [False, True])
def test_substitutions_see_only_preceding_assignments(
    substitution: str, assign_first: bool
) -> None:
    command = f"R=o/r OUT={substitution}" if assign_first else f"OUT={substitution} R=o/r"
    command += '; gh pr view 13 -R "$R"'
    assert refs(command) == [
        ("o/r" if assign_first else None, 12, "viewed", None),
        ("o/r", 13, "viewed", None),
    ]


@pytest.mark.parametrize(
    "since, age",
    [
        ("2 days ago", timedelta(days=2)),
        ("1.5d", timedelta(days=1.5)),
        ("30min", timedelta(minutes=30)),
        ("2weeks", timedelta(weeks=2)),
        ("2h", timedelta(hours=2)),
    ],
)
def test_since_takes_what_discover_takes(since: str, age: timedelta) -> None:
    start = datetime.fromisoformat(_parse_since(since) or "")
    assert abs(datetime.now(timezone.utc) - age - start) < timedelta(seconds=30)


def test_since_takes_a_time_and_all() -> None:
    assert _parse_since("2026-08-24T10:00:00Z") == "2026-08-24T10:00:00+00:00"
    assert _parse_since("2026-08-24 10:00:00+02:00") == "2026-08-24T10:00:00+02:00"
    assert _parse_since("all") is None
    assert _parse_since(None) is None


def test_since_reads_a_time_without_offset_as_local(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Europe/Stockholm")
        time.tzset()
        try:
            midnight = datetime.fromisoformat(_parse_since("2026-08-24 00:00") or "")
            day = datetime.fromisoformat(_parse_since("2026-08-24") or "")
        finally:
            patch.undo()
            time.tzset()
    assert midnight.isoformat() == "2026-08-24T00:00:00+02:00"
    assert abs(midnight - day) < timedelta(seconds=5)


@pytest.mark.parametrize("since", ["yesterday", "2026-13-45T00:00", "99999999999d"])
def test_since_refuses_what_it_cannot_read(
    since: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(session_index.INDEX_ENV, str(tmp_path / "none.sqlite"))
    out = CliRunner().invoke(refs_command, ["o/r#12", "--since", since, "--json"])
    assert out.exit_code == 2
    assert "--since" in out.output
    with pytest.raises(json.JSONDecodeError):
        json.loads(out.output)


@pytest.mark.parametrize("write", ["R[0]=x/y", "R[1]=x/y", "R[0]+=suffix", "R[A[0]]=x/y"])
def test_array_writes_invalidate_a_repo_variable(write: str) -> None:
    assert refs(f'R=o/r; {write}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("delimiter", ["EOF", "'EOF'"])
def test_cat_tab_heredoc_strips_tabs_before_trimming_newlines(delimiter: str) -> None:
    command = (
        f'gh pr create -R o/r --title x --body "Closes #1$(cat <<-{delimiter}\n\t2\n\t\n\tEOF\n)"'
    )
    assert refs(command) == [CREATED, LINKED]


@pytest.mark.parametrize("substitution", ["<(cat notes.md)", ">(cat notes.md)"])
def test_process_substitution_cannot_supply_a_created_url(substitution: str) -> None:
    command = f"gh pr create -R o/r --title x --body y 2> {substitution}"
    assert not [r for r in refs(command) if r[2] == "created"]


@pytest.mark.parametrize(
    "intervening", ["source config.sh", ". config.sh", 'eval "$SETUP"', "change_repo"]
)
def test_opaque_shell_calls_invalidate_repo_inference(intervening: str) -> None:
    assert refs(f'R=o/r; {intervening}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


def test_a_new_assignment_after_an_opaque_call_is_known() -> None:
    assert refs('change_repo; R=o/r; gh pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


@pytest.mark.parametrize(
    "earlier",
    [
        "cat > notes.md <<'X'\nIt's ready\nX\n",
        "gh pr comment 5 -R o/r -F - <<'X'\nIt's ready\nX\n",
        "cat > notes.md <<'X'\nAn open \" quote\nX\n",
        "cat > notes.md <<'X'\nIt's $(not a command)\nX\n",
        "gh pr comment 5 -R o/r --body \"$(cat <<'X'\nIt's ready\nX\n)\"\n",
    ],
)
def test_earlier_heredoc_quotes_do_not_hide_a_later_body(earlier: str) -> None:
    command = earlier + "gh pr create -R o/r --title t --body \"$(cat <<'EOF'\nCloses #12\nEOF\n)\""
    assert ("o/r", 12, "linked", None) in refs(command)


@pytest.mark.parametrize(
    "intervening",
    [
        "for n in 1 2; do echo $n; done",
        "if true; then echo ready; fi",
        "case x in x) echo ready;; esac",
        "{ echo ready; }",
    ],
)
def test_closing_reserved_words_preserve_a_known_repo(intervening: str) -> None:
    assert refs(f'R=o/r; {intervening}; gh pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


def test_double_bracket_test_can_change_a_repo_variable() -> None:
    # Bash overwrites BASH_REMATCH for a regex comparison, with no visible assignment.
    assert refs('BASH_REMATCH=o/r; [[ x/y =~ .+ ]]; gh pr view 12 -R "$BASH_REMATCH"') == [
        (None, 12, "viewed", None)
    ]


@pytest.mark.parametrize(
    "builtin", ["printf -vR x/y", 'printf -v"R" x/y', "command printf -vR x/y", "printf -vR[0] x/y"]
)
def test_attached_printf_destination_invalidates_a_repo(builtin: str) -> None:
    assert refs(f'R=o/r; {builtin}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("example", ["Example: <<EOF", "Example: <<'EOF'", "Example: <<-EOF"])
def test_a_literal_heredoc_opener_in_a_body_does_not_hide_the_pr(example: str) -> None:
    command = (
        f"gh pr create -R o/r --title x --body \"$(cat <<'EOF'\n{example}\nCloses #12\nEOF\n)\""
    )
    assert refs(command) == [CREATED, LINKED]


@pytest.mark.parametrize("reference", ["#1", "o/r#1", "https://github.com/o/r/issues/1"])
@pytest.mark.parametrize("substitution", ["$(printf 2)", "`printf 2`", "$(cat suffix.txt)"])
def test_unknown_adjacent_expansion_does_not_invent_a_link(
    reference: str, substitution: str
) -> None:
    command = (
        f"gh pr comment 5 -R o/r --body \"$(cat <<'EOF'\nCloses {reference}\nEOF\n){substitution}\""
    )
    assert not [row for row in refs(command, "") if row[2] == "linked"]


@pytest.mark.parametrize(
    "builtin",
    [
        'printf -v "R" x/y',
        "printf -v 'R' x/y",
        'printf -v "R[0]" x/y',
        'command printf -v "R" x/y',
        'read "R"',
        'readarray "R"',
        'mapfile "R"',
        'unset "R"',
        'getopts a "R"',
    ],
)
def test_quoted_builtin_destinations_invalidate_a_repo(builtin: str) -> None:
    assert refs(f'R=o/r; {builtin}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("reference", ["#1", "o/r#1", "https://github.com/o/r/issues/1"])
@pytest.mark.parametrize("suffix", ["${N}", "$N", "${N:-2}", "$2"])
def test_unknown_parameter_suffix_does_not_invent_a_link(reference: str, suffix: str) -> None:
    command = (
        f"N=2; gh pr comment 5 -R o/r --body \"$(cat <<'EOF'\nCloses {reference}\nEOF\n){suffix}\""
    )
    assert not [row for row in refs(command, "") if row[2] == "linked"]


@pytest.mark.parametrize("delimiter", ["'EOF'", "EOF"])
@pytest.mark.parametrize("tabs", [False, True])
def test_first_cat_terminator_does_not_swallow_an_executed_command(
    delimiter: str, tabs: bool
) -> None:
    dash, tab = ("-", "\t") if tabs else ("", "")
    command = (
        f'gh pr create -R o/r --title x --body "$(cat <<{dash}{delimiter}\n'
        f"{tab}text\n{tab}EOF\ngh pr merge 9 -R x/y\n"
        f'cat <<{dash}{delimiter}\n{tab}more\n{tab}EOF\n)"'
    )
    rows = refs(command)
    assert ("x/y", 9, "merged", None) in rows
    assert not [row for row in rows if row[2] == "created"]


@pytest.mark.parametrize("body", ["'Closes #12 ${N}'", '"Closes #12 \\$N"'])
def test_literal_parameter_text_does_not_hide_a_known_link(body: str) -> None:
    assert ("o/r", 12, "linked", 1) in refs(f"gh pr comment 5 -R o/r --body {body}", "")


def test_unknown_parameter_default_is_not_a_literal_link() -> None:
    assert not [
        row
        for row in refs('gh pr comment 5 -R o/r --body "${N:-Closes #12}"', "")
        if row[2] == "linked"
    ]


def test_printf_writing_a_different_variable_preserves_a_known_repo() -> None:
    assert refs('R=o/r; printf -v "OTHER" x/y; gh pr view 12 -R "$R"') == [
        ("o/r", 12, "viewed", None)
    ]


@pytest.mark.parametrize("read", ["read -aR", 'read -a"R"', "command read -aR", "read -raR"])
def test_attached_read_array_destination_invalidates_a_repo(read: str) -> None:
    assert refs(f'R=o/r; {read} <<< x/y; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("executable", ["/usr/bin/gh", "./gh", "command /usr/bin/gh"])
def test_located_gh_preserves_a_known_repo(executable: str) -> None:
    assert refs(f'R=o/r; {executable} pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


@pytest.mark.parametrize("substitution", ["$(printf 2)", "`printf 2`", "$(cat suffix.txt)"])
@pytest.mark.parametrize("quoted", [False, True])
def test_substituted_assignment_is_not_a_literal_repository(
    substitution: str, quoted: bool
) -> None:
    value = f'"o/r{substitution}"' if quoted else f"o/r{substitution}"
    assert refs(f'R={value}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("value", ["o/rSUBST", "'o/rSUBST'", '"o/rSUBST"'])
def test_literal_subst_in_a_repository_name_is_preserved(value: str) -> None:
    assert refs(f'R={value}; gh pr view 12 -R "$R"') == [("o/rsubst", 12, "viewed", None)]


def test_dynamic_assignment_does_not_invalidate_an_independent_literal_assignment() -> None:
    assert refs('R=o/r OUT=$(printf 2); gh pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


@pytest.mark.parametrize(
    "builtin", ["mapfile -t", "readarray -t", "mapfile", "readarray", "command mapfile -t"]
)
def test_implicit_mapfile_destination_invalidates_a_repository(builtin: str) -> None:
    assert refs(f'MAPFILE=o/r; {builtin} <<< x/y; gh pr view 12 -R "$MAPFILE"') == [
        (None, 12, "viewed", None)
    ]


@pytest.mark.parametrize("builtin", ["mapfile -t", "readarray -t"])
def test_implicit_mapfile_write_preserves_an_unrelated_repository(builtin: str) -> None:
    assert refs(f'R=o/r; {builtin} <<< x/y; gh pr view 12 -R "$R"') == [("o/r", 12, "viewed", None)]


@pytest.mark.parametrize("substitution", ["$(printf 2)", "`printf 2`", "$(cat suffix.txt)"])
@pytest.mark.parametrize("quoted", [False, True])
def test_direct_substituted_repository_is_unresolved(substitution: str, quoted: bool) -> None:
    value = f'"o/r{substitution}"' if quoted else f"o/r{substitution}"
    # Plain cat retains the existing exception for paired-output confirmation;
    # its unknown contents still cannot prove which repository was used.
    ok = 1 if substitution == "$(cat suffix.txt)" else None
    assert refs(f"gh pr view 12 -R {value}") == [(None, 12, "viewed", ok)]


def test_substitution_placeholder_cannot_expand_as_a_known_repo_variable() -> None:
    assert refs('SUBST=o/r; gh pr view 12 -R "$(printf x/y)"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("value", ["o/{sub}", "{sub}/r", "{sub}", "o/r{sub}"])
@pytest.mark.parametrize("indirect", [False, True])
def test_heredoc_placeholder_is_not_a_repository(value: str, indirect: bool) -> None:
    value = value.format(sub="$(cat <<'EOF'\nr\nEOF\n)")
    command = f'R="{value}"; gh pr view 12 -R "$R"' if indirect else f'gh pr view 12 -R "{value}"'
    assert refs(command) == [(None, 12, "viewed", None if indirect else 1)]


@pytest.mark.parametrize("value", ["o/{sub}", "{sub}/r", "o/r{sub}"])
def test_heredoc_placeholder_in_an_api_repository_is_unresolved(value: str) -> None:
    value = value.format(sub="$(cat <<'EOF'\nr\nEOF\n)")
    # As with unknown repository variables, this is not a literal API endpoint.
    assert refs(f'gh api "repos/{value}/pulls/12"') == []


@pytest.mark.parametrize("command", ["gh pr view", "curl"])
@pytest.mark.parametrize("target", ["https://github.com/o/{sub}/pull/12", "o/{sub}#12"])
def test_heredoc_placeholder_is_not_a_positional_reference(command: str, target: str) -> None:
    target = target.format(sub="$(cat <<'EOF'\nr\nEOF\n)")
    assert refs(f'{command} "{target}"') == []


@pytest.mark.parametrize("target", ["{sub}x/r#12", "x/{sub}r#12", "x/r#12{sub}"])
def test_a_reference_joined_to_opaque_heredoc_output_is_not_trusted(target: str) -> None:
    target = target.format(sub="$(cat <<'EOF'\no\nEOF\n)")
    assert refs(f'curl "{target}"') == []


@pytest.mark.parametrize("name", ["__REFS_notes__", "__REFS_HEREDOC_0__"])
def test_a_literal_repository_with_refs_in_its_name_is_preserved(name: str) -> None:
    assert refs(f'gh pr view 12 -R "o/{name}"') == [(f"o/{name.lower()}", 12, "viewed", 1)]


@pytest.mark.parametrize("marker", ["__REFS_STDIN_0__", "__REFS_FD_0__"])
def test_a_literal_marker_does_not_change_the_target(marker: str) -> None:
    assert refs(f"gh pr view {marker} 12 -R o/r") == []


@pytest.mark.parametrize("marker", ["__REFS_STDIN_0__", "__REFS_FD_0__"])
@pytest.mark.parametrize("redirect", ["", " <<'EOF'\ntext\nEOF\n"])
def test_a_literal_marker_in_a_repo_is_not_a_heredoc(marker: str, redirect: str) -> None:
    assert refs(f"gh pr view 12 -R o/{marker}{redirect}") == [
        (f"o/{marker.lower()}", 12, "viewed", 1)
    ]


def test_a_literal_body_marker_is_not_restored_from_another_heredoc() -> None:
    command = (
        'gh pr comment 5 -R o/r --body "Closes __REFS_HEREDOC_0__~; '
        "example $(cat <<'EOF'\n#12\nEOF\n)\""
    )
    assert refs(command) == [("o/r", 5, "commented", 1)]


def test_heredoc_in_a_head_argument_does_not_invent_a_fork() -> None:
    call = NormalizedMessage(
        role="assistant",
        content="",
        tool_name="Bash",
        tool_input={"command": "gh pr create -R o/r --head \"$(cat <<'EOF'\nfeat\nEOF\n)\""},
        tool_call_id="t",
    )
    result = NormalizedMessage(role="tool_result", content=URL, tool_result=URL, tool_call_id="t")
    event = next(e for e in extract_refs([call, result]) if e.action == "created")
    assert event.repo == "o/r"
    assert event.head_repo is None
    assert event.branch is None


def test_heredoc_in_a_push_refspec_does_not_hide_the_push() -> None:
    call = NormalizedMessage(
        role="assistant",
        content="",
        tool_name="Bash",
        tool_input={"command": "git push origin \"$(cat <<'EOF'\nfeat\nEOF\n)\""},
        tool_call_id="t",
    )
    result = NormalizedMessage(role="tool_result", content="ok", tool_result="ok", tool_call_id="t")
    events = extract_refs([call, result])
    assert len(events) == 1
    assert events[0].action == "pushed"
    assert events[0].ok == 1
    assert events[0].branch is None


@pytest.mark.parametrize(
    "write",
    [
        'printf -v "$D" x/y',
        'printf -v"$D" x/y',
        'printf -v "$(printf R)" x/y',
        'read "$D" <<< x/y',
        'read -a"$D" <<< x/y',
        'mapfile -t "$D" <<< x/y',
        'readarray -t "$D" <<< x/y',
        'unset "$D"',
        'getopts a "$D"',
    ],
)
def test_unknown_builtin_destination_invalidates_a_repository(write: str) -> None:
    assert refs(f'R=o/r; D=R; {write}; gh pr view 12 -R "$R"') == [(None, 12, "viewed", None)]


@pytest.mark.parametrize("runner", ["bash -c", "timeout 540 bash -c", "sh -c"])
def test_a_shell_script_argument_gets_the_repo_of_its_parent(runner: str) -> None:
    script = "until ! gh pr view 12 -R $R | grep -q pending; do sleep 15; done"
    assert [r[:2] for r in refs(f'R=o/r; {runner} "{script}"')] == [("o/r", 12)]
    # Single quotes hand the script a literal $R, which is not exported.
    assert [r[:2] for r in refs(f"R=o/r; {runner} '{script}'")] == [(None, 12)]
    # What ran in between may still have changed the variable.
    assert [r[:2] for r in refs(f'R=o/r; {runner} "true"; gh pr view 12 -R $R')] == [(None, 12)]


@pytest.mark.parametrize(
    "branch",
    [
        "prod) source prod.sh",
        "(prod) source prod.sh",
        "prod|dev) . ./prod.sh",
        "prod) if source prod.sh; then :; fi",
        "prod) case y in y) source prod.sh;; esac",
        "prod) set_repo",
        "dev) echo ready ;; prod) source prod.sh",
        "(dev) echo ready ;; (prod) source prod.sh",
    ],
)
def test_an_opaque_command_in_a_case_branch_forgets_the_repo(branch: str) -> None:
    command = f'R=o/r; case "$M" in {branch} ;; esac; gh pr view 12 -R "$R"'
    assert [r[:2] for r in refs(command)] == [(None, 12)]


@pytest.mark.parametrize("branch", ["prod) echo ready ;;", "prod) ;;"])
def test_a_harmless_first_case_branch_keeps_the_repo(branch: str) -> None:
    command = f'R=o/r; case "$M" in {branch} esac; gh pr view 12 -R "$R"'
    assert [r[:2] for r in refs(command)] == [("o/r", 12)]


@pytest.mark.parametrize("redirect", ["", " >/dev/null", " 2>&1", " &>log"])
def test_a_subshell_keeps_the_repo_of_its_parent(redirect: str) -> None:
    assert [r[:2] for r in refs(f'R=o/r; (echo x){redirect}; gh pr view 12 -R "$R"')] == [
        ("o/r", 12)
    ]


@pytest.mark.parametrize(
    "body",
    [
        '"Closes #1$(cat <<EOF\n$N\nEOF\n)"',
        "\"Closes #1\"$(cat <<'EOF'\n2\nEOF\n)",
        '"$(cat <<EOF\n$N\nEOF\n)Closes #1"',
    ],
)
def test_text_beside_an_unreadable_heredoc_is_no_link(body: str) -> None:
    """Bash posts ``Closes #13`` here, so ``#1`` would be the wrong issue."""
    assert refs(f"N=3; gh pr comment 5 -R o/r --body {body}") == [("o/r", 5, "commented", None)]


def test_an_expansion_beside_a_link_in_a_stdin_body_is_no_link() -> None:
    command = "N=3; gh pr comment 5 -R o/r --body-file - <<EOF\nCloses #1$N\nEOF"
    assert refs(command) == [("o/r", 5, "commented", None)]


def test_text_beside_a_literal_heredoc_is_joined_like_bash_does() -> None:
    body = "\"Closes #1$(cat <<'EOF'\n2\nEOF\n)\""
    assert LINKED in refs(f"gh pr comment 5 -R o/r --body {body}")


@pytest.mark.parametrize("name", ['"$(git branch --show-current)"', '"$B"', "feat/`date`", "x:$B"])
def test_a_branch_the_shell_computes_is_unknown(name: str) -> None:
    def branches(command: str) -> list[tuple[str, str | None, str | None]]:
        call = NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": command},
            tool_call_id="t",
        )
        result = NormalizedMessage(
            role="tool_result", content=URL, tool_result=URL, tool_call_id="t"
        )
        return [(e.action, e.branch, e.head_repo) for e in extract_refs([call, result])]

    # A create with a substitution in it is not credited from its output at all.
    created = branches(f"gh pr create -R o/r --head {name} --body x")
    assert created in ([], [("created", None, None)])
    assert branches(f"git push origin {name}") == [("pushed", None, None)]
    assert branches("git push origin feat/x") == [("pushed", "feat/x", None)]
