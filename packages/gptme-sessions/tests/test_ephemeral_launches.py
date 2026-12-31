"""Positive and negative fixtures for the ephemeral_launches behavior counter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gptme_session_records.behavior_counters import VERSIONS, count_messages
from gptme_session_records.ephemeral_launches import ephemeral_launches
from gptme_sessions.transcript import NormalizedMessage, read_transcript


def _shell_call(
    cmd: str,
    *,
    call_id: str = "c1",
    tool: str = "Bash",
    result: str | None = "ok",
    is_error: bool = False,
) -> list[NormalizedMessage]:
    msgs = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name=tool,
            tool_call_id=call_id,
            tool_input={"command": cmd},
        )
    ]
    if result is not None:
        msgs.append(
            NormalizedMessage(
                role="tool_result",
                content=result,
                tool_call_id=call_id,
                tool_result=result,
                is_error=is_error,
            )
        )
    return msgs


def test_three_distinct_ssh_codex_launches_in_one_parent() -> None:
    msgs = [
        *_shell_call(
            "ssh worker1 'codex exec --ephemeral \"secret prompt 1\"'",
            call_id="c1",
        ),
        *_shell_call(
            "ssh -o BatchMode=yes worker2 'codex exec --ephemeral \"secret prompt 2\"'",
            call_id="c2",
        ),
        *_shell_call(
            "ssh -p 2222 worker3 'codex exec --ephemeral \"secret prompt 3\"'",
            call_id="c3",
        ),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 3
    assert got["confirmed"] == 3
    assert got["observable_launches"] == 3
    assert got["confirmed_launches"] == 3
    assert got["launching_harness"] == "claude-code"
    assert got["targets"] == {"codex": 3}
    assert got["observable_targets"] == {"codex": 3}
    assert len(got["evidence"]) == 3
    for item in got["evidence"]:
        assert item["target"] == "codex"
        assert item["subcommand"] == "exec"
        assert item["flags"] == ["--ephemeral"]
        assert item["via"] == ["ssh"]
        assert item["confirmed"] is True
        # Redacted: no hostnames or prompts in evidence.
        blob = str(item)
        assert "worker" not in blob
        assert "secret prompt" not in blob


def test_three_launches_in_one_shell_call() -> None:
    cmd = (
        "ssh h1 'codex exec --ephemeral \"p1\"' & "
        "ssh h2 'codex exec --ephemeral \"p2\"' & "
        "ssh h3 'codex exec --ephemeral \"p3\"' & wait"
    )
    got = ephemeral_launches(_shell_call(cmd), "gptme")
    assert got["count"] == 3
    assert got["observable_launches"] == 3
    assert got["launching_harness"] == "gptme"


def test_claude_watch_and_wrappers() -> None:
    msgs = [
        *_shell_call(
            "watch -n 10 'claude -p \"private prompt\" --no-session-persistence'",
            call_id="c1",
            tool="shell",
        ),
        *_shell_call(
            "env FOO=bar timeout 60 nohup bash -c 'claude --no-session-persistence -p hi'",
            call_id="c2",
            tool="run_command",
        ),
        *_shell_call(
            "systemd-run --user -- codex exec --ephemeral 'run tests'",
            call_id="c3",
            tool="exec_command",
        ),
    ]
    got = ephemeral_launches(msgs, "agy")
    assert got["count"] == 3
    assert got["targets"] == {"claude": 2, "codex": 1}
    assert got["evidence"][0]["via"] == ["watch"]
    assert got["evidence"][1]["via"] == ["bash-c"]
    assert got["evidence"][2]["via"] == ["systemd-run"]
    assert "private prompt" not in str(got["evidence"])


def test_separates_attempts_from_confirmed_execution() -> None:
    msgs = [
        # Confirmed execution
        *_shell_call("codex exec --ephemeral 'a'", call_id="c1", result="done", is_error=False),
        # Failed / refused launch
        *_shell_call(
            "codex exec --ephemeral 'b'",
            call_id="c2",
            result="Exit code: 127",
            is_error=False,
        ),
        # Tool error
        *_shell_call(
            "claude --no-session-persistence -p 'c'",
            call_id="c3",
            result="blocked",
            is_error=True,
        ),
        # No tool_result at all
        *_shell_call("codex exec --ephemeral 'd'", call_id="c4", result=None),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 4
    assert got["confirmed"] == 1
    assert [e["confirmed"] for e in got["evidence"]] == [True, False, False, False]


def test_deduplicates_repeated_tool_call_id() -> None:
    call = NormalizedMessage(
        role="assistant",
        content="",
        tool_name="Bash",
        tool_call_id="dup1",
        tool_input={"command": "codex exec --ephemeral 'hi'"},
    )
    res = NormalizedMessage(
        role="tool_result",
        content="ok",
        tool_call_id="dup1",
        tool_result="ok",
    )
    got = ephemeral_launches([call, call, res], "claude-code")
    assert got["count"] == 1
    assert got["observable_launches"] == 1


def test_observable_launches_without_ephemeral_flag() -> None:
    msgs = [
        *_shell_call("codex exec 'normal task'", call_id="c1"),
        *_shell_call("claude -p 'normal task'", call_id="c2"),
        *_shell_call("gptme 'normal task'", call_id="c3"),
        *_shell_call("python3 -m gptme 'normal task'", call_id="c4"),
        # Mentioning --ephemeral inside the quoted prompt is NOT a flag!
        *_shell_call("codex exec 'do not pass --ephemeral here'", call_id="c5"),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 0
    assert got["confirmed"] == 0
    assert got["observable_launches"] == 5
    assert got["confirmed_launches"] == 5
    assert got["observable_targets"] == {"codex": 2, "claude": 1, "gptme": 2}
    assert got["targets"] == {}
    assert got["evidence"] == []


def test_negative_fixtures_do_not_count() -> None:
    msgs = [
        # Prose in assistant/user messages
        NormalizedMessage(
            role="user",
            content="Measure codex exec --ephemeral and claude --no-session-persistence.",
        ),
        NormalizedMessage(
            role="assistant",
            content="I saw someone run `codex exec --ephemeral` over ssh.",
        ),
        # Non-shell tools
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Grep",
            tool_call_id="n1",
            tool_input={"command": "codex exec --ephemeral"},
        ),
        # Searches
        *_shell_call("rg '--ephemeral' packages/", call_id="n2"),
        *_shell_call("git grep --no-session-persistence", call_id="n3"),
        # Help & version
        *_shell_call("codex --help", call_id="n4"),
        *_shell_call("codex exec --help", call_id="n5"),
        *_shell_call("claude --help", call_id="n6"),
        *_shell_call("codex --version", call_id="n7"),
        *_shell_call("man codex", call_id="n8"),
        # Quoted examples & heredocs
        *_shell_call("echo 'codex exec --ephemeral'", call_id="n9"),
        *_shell_call('printf "%s\\n" "claude --no-session-persistence"', call_id="n10"),
        *_shell_call("cat <<EOF\ncodex exec --ephemeral\nEOF", call_id="n11"),
        # Prompts / issue bodies / commit messages
        *_shell_call(
            "gh issue create --title 'test' --body 'codex exec --ephemeral'",
            call_id="n12",
        ),
        *_shell_call(
            "git commit -m 'docs: ban claude --no-session-persistence'",
            call_id="n13",
        ),
        # Unrelated commands
        *_shell_call("pytest tests/test_ephemeral_launches.py", call_id="n14"),
        *_shell_call("python3 -c \"print('codex exec --ephemeral')\"", call_id="n15"),
        # Echoed tool_result
        NormalizedMessage(
            role="tool_result",
            content="codex exec --ephemeral\nclaude --no-session-persistence",
            tool_call_id="n16",
            tool_result="codex exec --ephemeral",
        ),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 0
    assert got["observable_launches"] == 0
    assert got["evidence"] == []


def test_wired_into_count_messages_and_versions() -> None:
    msgs = _shell_call("codex exec --ephemeral 'hi'", call_id="c1")
    counts = count_messages(msgs, "claude-code")
    assert counts.versions["ephemeral_launches"] == VERSIONS["ephemeral_launches"]
    assert counts.ephemeral_launches["count"] == 1
    assert counts.ephemeral_launches["confirmed"] == 1


_WATCH_CMD = (
    "run ssh -n example 'cd work && umask 077; codex exec --ephemeral "
    "--sandbox workspace-write -o report.txt synthetic > worker.log 2>&1 "
    "&& tail -c 480 report.txt'"
)


def _watch_call(content: str, call_id: str, result: str | None = "Armed watch w") -> list:
    msgs = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="watch",
            tool_call_id=call_id,
            tool_input={"content": content},
        )
    ]
    if result is not None:
        msgs.append(
            NormalizedMessage(
                role="tool_result",
                content=result,
                tool_call_id=call_id,
                tool_result=result,
            )
        )
    return msgs


def test_native_watch_run_launches_are_counted() -> None:
    msgs = [
        *_watch_call(_WATCH_CMD, "w1"),
        *_watch_call(_WATCH_CMD.replace("example", "other") + " --timeout 10m", "w2"),
        *_watch_call("until codex exec --ephemeral hi --every 30s", "w3"),
    ]
    got = ephemeral_launches(msgs, "gptme")
    assert got["count"] == 3
    assert got["confirmed"] == 0
    assert got["targets"] == {"codex": 3}
    assert all(e["tool"] == "watch" for e in got["evidence"])
    assert "example" not in str(got["evidence"]) and "worker.log" not in str(got["evidence"])


def test_native_watch_armed_only_is_not_confirmed() -> None:
    """Armed watch w1 (run) is a schedule receipt, not execution evidence."""
    msgs = [
        *_watch_call(_WATCH_CMD, "w1", result="Armed watch w1 (run)"),
    ]
    got = ephemeral_launches(msgs, "gptme")
    assert got["count"] == 1
    assert got["confirmed"] == 0
    assert got["observable_launches"] == 1
    assert got["confirmed_launches"] == 0
    assert got["evidence"][0]["confirmed"] is False


def test_native_watch_fired_event_confirms_execution() -> None:
    msgs = [
        *_watch_call(_WATCH_CMD, "w1", result="Armed watch w1 (run)"),
        NormalizedMessage(role="system", content="Watch w1 (run) fired: condition met"),
    ]
    got = ephemeral_launches(msgs, "gptme")
    assert got["count"] == 1
    assert got["confirmed"] == 1
    assert got["confirmed_launches"] == 1
    assert got["evidence"][0]["confirmed"] is True


def test_native_watch_without_result_is_an_attempt_only() -> None:
    got = ephemeral_launches(_watch_call(_WATCH_CMD, "w1", result=None), "gptme")
    assert got["count"] == 1
    assert got["confirmed"] == 0


def test_native_watch_cancel_list_and_quoted_examples_do_not_count() -> None:
    msgs = [
        *_watch_call("cancel w1", "w1"),
        *_watch_call("list", "w2"),
        *_watch_call("wait", "w3"),
        *_watch_call("timer 5m", "w4"),
        *_watch_call("run echo 'codex exec --ephemeral hi'", "w5"),
        *_watch_call("run rg -- '--ephemeral' packages/", "w6"),
        *_watch_call("run codex --help", "w7"),
        *_watch_call("cancel codex exec --ephemeral", "w8"),
    ]
    got = ephemeral_launches(msgs, "gptme")
    assert got["count"] == 0
    assert got["observable_launches"] == 0


def test_shell_watch_run_prefix_is_unwrapped() -> None:
    bare = ephemeral_launches(_shell_call("ssh -n example 'codex exec --ephemeral hi'"), "gptme")
    prefixed = ephemeral_launches(
        _shell_call("watch run ssh -n example 'codex exec --ephemeral hi'"), "gptme"
    )
    assert bare["count"] == prefixed["count"] == 1
    assert ephemeral_launches(_shell_call("watch cancel w1"), "gptme")["count"] == 0


def test_native_watch_through_read_transcript(tmp_path: Path) -> None:
    rows: list[dict] = []
    for n in (1, 2, 3):
        rows.append(
            {
                "role": "assistant",
                "content": "@watch(w%d): %s" % (n, json.dumps({"content": _WATCH_CMD})),
                "timestamp": "2026-12-30T12:00:0%dZ" % n,
            }
        )
        rows.append(
            {
                "role": "system",
                "content": "Armed watch w%d" % n,
                "call_id": "w%d" % n,
                "timestamp": "2026-12-30T12:00:0%dZ" % n,
            }
        )
    f = tmp_path / "conversation.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    msgs = read_transcript(tmp_path).messages
    got = ephemeral_launches(msgs, "gptme")
    assert got["count"] == 3
    assert got["confirmed"] == 0
    assert got["targets"] == {"codex": 3}


def test_gptme_verbose_flag_is_a_launch_not_a_version_probe() -> None:
    msgs = [
        *_shell_call("gptme -v 'fix the tests'", call_id="a"),
        *_shell_call("python3 -m gptme -v --non-interactive 'task'", call_id="b"),
        *_shell_call("gptme --version", call_id="c"),
        *_shell_call("claude -v", call_id="d"),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["observable_launches"] == 2
    assert got["observable_targets"] == {"gptme": 2}


def test_subshell_group_and_substitution_launches_are_counted() -> None:
    msgs = [
        *_shell_call("(codex exec --ephemeral 'task') &", call_id="a"),
        *_shell_call("out=$(claude --no-session-persistence -p hi)", call_id="b"),
        *_shell_call("{ codex exec --ephemeral x; }", call_id="c"),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 3
    assert got["targets"] == {"codex": 2, "claude": 1}


def test_npx_package_specs_resolve_to_their_target() -> None:
    msgs = [
        *_shell_call("npx @anthropic-ai/claude-code --no-session-persistence -p x", call_id="a"),
        *_shell_call(
            "npx -y @anthropic-ai/claude-code@latest --no-session-persistence", call_id="b"
        ),
        *_shell_call("npx @openai/codex exec --ephemeral 'x'", call_id="c"),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 3
    assert got["targets"] == {"claude": 2, "codex": 1}


def test_heredoc_fed_to_a_shell_is_a_launch_but_an_example_is_not() -> None:
    msgs = [
        *_shell_call(
            "ssh worker 'bash -s' <<'EOF'\ncodex exec --ephemeral \"task\"\nEOF", call_id="a"
        ),
        *_shell_call("bash <<EOF\nclaude --no-session-persistence -p x\nEOF", call_id="b"),
        *_shell_call("cat > notes.sh <<EOF\ncodex exec --ephemeral x\nEOF", call_id="c"),
        *_shell_call("cat <<EOF\ncodex exec --ephemeral x\nEOF", call_id="d"),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 2
    assert got["targets"] == {"codex": 1, "claude": 1}


def test_watch_with_a_bare_operator_is_rejected_by_gptme_and_does_not_count() -> None:
    """gptme's watch runner rejects an unquoted `&&`, so nothing launches."""
    watch = NormalizedMessage(
        role="assistant",
        content="",
        tool_name="watch",
        tool_call_id="w1",
        tool_input={"content": "run cd /tmp && codex exec --ephemeral x"},
    )
    assert ephemeral_launches([watch], "gptme")["observable_launches"] == 0


def test_claude_prompt_named_like_a_subcommand_and_double_quoted_substitution() -> None:
    msgs = [
        *_shell_call("claude -p help --no-session-persistence", call_id="a"),
        *_shell_call("claude doctor", call_id="b"),
        *_shell_call('out="$(codex exec --ephemeral task)"', call_id="c"),
        *_shell_call("echo '$(codex exec --ephemeral task)'", call_id="d"),
    ]
    got = ephemeral_launches(msgs, "gptme")
    assert got["count"] == 2
    assert got["targets"] == {"codex": 1, "claude": 1}


def test_conditional_launch_is_observable_but_not_confirmed() -> None:
    # The paired result says the shell exited 0, not that the skipped branch ran.
    for cmd in (
        "true || codex exec --ephemeral task",
        "false && codex exec --ephemeral task; echo done",
        "test -d x && codex exec --ephemeral task || echo failed",
        "true || (cd repo; codex exec --ephemeral task)",
        "if false; then codex exec --ephemeral task; fi",
        "if true; then echo ok; elif codex exec --ephemeral task; then echo no; fi",
        "if true; then echo ok; else codex exec --ephemeral task; fi",
        "if false && codex exec --ephemeral task; then echo no; fi",
        "while false; do codex exec --ephemeral task; done",
        "for x in; do codex exec --ephemeral task; done",
        "for ((i=0; i<0; i+=$(codex exec --ephemeral task))); do echo no; done",
        "case a in b) codex exec --ephemeral task;; esac",
        "false && if codex exec --ephemeral task; then echo no; fi; echo done",
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == 1, cmd
        assert got["confirmed"] == 0, cmd
        assert got["confirmed_launches"] == 0, cmd
        assert got["evidence"][0]["conditional"] is True, cmd


def test_successful_and_chain_and_plain_launch_stay_confirmed() -> None:
    for cmd in (
        "codex exec --ephemeral task",
        "cd repo && codex exec --ephemeral task",
        "cd repo && codex exec --ephemeral task && echo ok",
        "codex exec --ephemeral task || echo failed",
        "codex exec --ephemeral task; echo done",
        # The shell always runs a condition and the words it loops or switches on.
        "if codex exec --ephemeral task; then echo ok; fi",
        "if ! codex exec --ephemeral task; then echo failed; fi",
        "if cd repo; codex exec --ephemeral task; then echo ok; fi",
        "while codex exec --ephemeral task; do break; done",
        "until codex exec --ephemeral task; do sleep 1; done",
        "for x in $(codex exec --ephemeral task); do echo $x; done",
        "for ((i=$(codex exec --ephemeral task); i<1; i++)); do echo $i; done",
        "for ((i=0; i<$(codex exec --ephemeral task); i++)); do echo $i; done",
        'case "$(codex exec --ephemeral task)" in a) echo a;; esac',
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == 1, cmd
        assert got["confirmed"] == 1, cmd
        assert got["evidence"][0]["conditional"] is False, cmd


def test_only_the_conditional_launch_in_a_call_loses_confirmation() -> None:
    got = ephemeral_launches(
        _shell_call("codex exec --ephemeral a; true || claude -p --no-session-persistence b"),
        "claude-code",
    )
    assert got["count"] == 2
    assert got["confirmed"] == 1


def test_separators_inside_a_trailing_shell_comment_are_not_launches() -> None:
    for cmd in (
        "cd repo  # usage: cd repo && codex exec --ephemeral task",
        "echo hi # try: x; claude -p --no-session-persistence y",
        "ls\n# codex exec --ephemeral task || true\nls",
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == 0, cmd
        assert got["observable_launches"] == 0, cmd


def test_hash_that_is_not_a_comment_does_not_hide_a_launch() -> None:
    for cmd in (
        "echo a#b && codex exec --ephemeral task",
        "echo $# && codex exec --ephemeral task",
        "echo '# x' && codex exec --ephemeral task # trailing",
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == 1, cmd
        assert got["confirmed"] == 1, cmd


def test_quoted_substitutions_obey_comments_and_conditionals() -> None:
    for cmd in (
        'true || echo "$(codex exec --ephemeral task)"',
        'false && echo "$(codex exec --ephemeral task)"; echo done',
        'if false; then echo "$(codex exec --ephemeral task)"; fi',
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == 1, cmd
        assert got["confirmed"] == got["confirmed_launches"] == 0, cmd
        assert got["evidence"][0]["conditional"] is True, cmd
    for cmd in (
        'echo ok # "$(codex exec --ephemeral task)"',
        '# "$(codex exec --ephemeral task)"\necho ok',
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == got["observable_launches"] == 0, cmd
    got = ephemeral_launches(
        _shell_call('cd repo && echo "$(codex exec --ephemeral task)"'), "claude-code"
    )
    assert got["count"] == got["confirmed"] == 1


def test_uncalled_function_definitions_are_not_launch_attempts() -> None:
    for cmd in (
        "run() { codex exec --ephemeral x; }",
        "run () {\n codex exec --ephemeral x\n}",
        "function run { codex exec --ephemeral x; }",
        "function run() { codex exec --ephemeral x; }",
        "run() ( codex exec --ephemeral x )",
        "run() { echo foo}; codex exec --ephemeral x; }",
        "run() { echo ${name}; codex exec --ephemeral x; }",
        'run() { echo "}"; { codex exec --ephemeral x; }; }',
        'run() { echo "$(codex exec --ephemeral x)"; }',
        "run() {\n# } is a comment\ncodex exec --ephemeral x;\n}",
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == got["observable_launches"] == 0, cmd
        got = ephemeral_launches(
            _shell_call(cmd + "; claude -p --no-session-persistence real"), "claude-code"
        )
        assert got["count"] == got["confirmed"] == 1, cmd
        assert got["targets"] == {"claude": 1}, cmd


def test_heredoc_shell_named_arguments_are_not_shell_executables() -> None:
    for prefix in ("cat > bash", "cat bash", "printf bash", "ssh worker cat bash"):
        cmd = prefix + " <<'EOF'\ncodex exec --ephemeral x\nEOF"
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == got["observable_launches"] == 0, cmd
    for prefix in ("bash script.sh", "bash -c 'cat'", "ssh worker 'bash script.sh'"):
        cmd = prefix + " <<'EOF'\ncodex exec --ephemeral x\nEOF"
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == got["observable_launches"] == 0, cmd


def test_heredoc_delimiter_must_fill_the_line() -> None:
    for first_line in ("", "notes\n"):
        for middle in ("EOF example", " EOF", "\tEOF"):
            cmd = f"cat <<'EOF'\n{first_line}{middle}\ncodex exec --ephemeral task\nEOF"
            got = ephemeral_launches(_shell_call(cmd), "claude-code")
            assert got["count"] == got["observable_launches"] == 0, cmd
    cmd = "cat <<-'EOF'\nEOF example\ncodex exec --ephemeral task\n\tEOF"
    got = ephemeral_launches(_shell_call(cmd), "claude-code")
    assert got["count"] == got["observable_launches"] == 0


def test_whole_conditional_body_is_unconfirmed() -> None:
    for cmd in (
        "if false; then echo skipped; codex exec --ephemeral task; fi",
        "if true; then echo yes; else echo skipped; codex exec --ephemeral task; fi",
        "while false; do echo skipped; codex exec --ephemeral task; done",
        "for x in; do echo skipped; codex exec --ephemeral task; done",
        "if true; then if false; then echo skipped; fi; codex exec --ephemeral task; fi",
    ):
        got = ephemeral_launches(_shell_call(cmd), "claude-code")
        assert got["count"] == 1, cmd
        assert got["confirmed"] == got["confirmed_launches"] == 0, cmd
        got = ephemeral_launches(
            _shell_call(cmd + "; claude -p --no-session-persistence actual"), "claude-code"
        )
        assert got["count"] == 2, cmd
        assert got["confirmed"] == 1, cmd


def test_unquoted_heredoc_expands_substitutions_but_not_literal_commands() -> None:
    for body in (
        "$(codex exec --ephemeral task)",
        "'$(codex exec --ephemeral task)'",  # quotes in the body are literal
        "`codex exec --ephemeral task`",
        '"$(codex exec --ephemeral task)"',
    ):
        got = ephemeral_launches(_shell_call("cat <<EOF\n" + body + "\nEOF"), "claude-code")
        assert got["count"] == got["confirmed"] == 1, body
        got = ephemeral_launches(_shell_call("true || cat <<EOF\n" + body + "\nEOF"), "claude-code")
        assert got["count"] == 1, body
        assert got["confirmed"] == 0, body
        for delimiter in ("'EOF'", '"EOF"'):
            got = ephemeral_launches(
                _shell_call("cat <<" + delimiter + "\n" + body + "\nEOF"), "claude-code"
            )
            assert got["count"] == got["observable_launches"] == 0, body
    got = ephemeral_launches(
        _shell_call(
            "cat <<EOF\ncodex exec --ephemeral literal\n\\$(codex exec --ephemeral escaped)\nEOF"
        ),
        "claude-code",
    )
    assert got["count"] == got["observable_launches"] == 0


@pytest.mark.parametrize(
    ("cmd", "launches", "confirmed"),
    [
        # The rest of a heredoc's own line still runs.
        ("cat <<EOF; codex exec --ephemeral a\ntext\nEOF", 1, 1),
        ('echo "$(cat <<EOF; codex exec --ephemeral a\ntext\nEOF\necho b)"', 1, 1),
        # A script on stdin is skipped together with its shell.
        ("true || bash <<'EOF'\ncodex exec --ephemeral a\nEOF", 1, 0),
        # A skipped group is skipped as a whole.
        ("true || { echo b; codex exec --ephemeral a; }", 1, 0),
        ("! { echo b; codex exec --ephemeral a; }", 1, 1),
        # The outer shell runs the substitution once, before bash starts.
        ('bash -c "echo $(codex exec --ephemeral a)"', 1, 1),
    ],
)
def test_shell_structure(cmd: str, launches: int, confirmed: int) -> None:
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["count"], got["confirmed"]) == (launches, confirmed)


@pytest.mark.parametrize(
    "cmd",
    [
        # Separators and flags quoted inside the inner command stay prose (f8be4092ef4b).
        "bash -c 'echo \"done; codex exec --ephemeral x\"'",
        "ssh host 'git commit -m \"x && claude --no-session-persistence\"'",
        'bash -c "echo \\"done; codex exec --ephemeral x\\""',
        'bash -c \'bash -c "echo \\"a; codex exec --ephemeral\\""\'',
    ],
)
def test_quoted_separators_in_an_inner_command_are_not_launches(cmd: str) -> None:
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["observable_launches"], got["count"]) == (0, 0)


def test_nested_and_chain_does_not_confirm_when_the_outer_status_is_another_command() -> None:
    cmd = "bash -c 'false && codex exec --ephemeral task'; echo ok"
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["observable_launches"], got["confirmed_launches"]) == (1, 0)
    assert (got["count"], got["confirmed"]) == (1, 0)
    # The wrapper decides the status, so the inner chain still confirms.
    cmd = "bash -c 'true && codex exec --ephemeral task'"
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["count"], got["confirmed"]) == (1, 1)


def test_concatenated_bash_c_argument_counts_its_substitution_once() -> None:
    cmd = "bash -c 'echo '\"$(codex exec --ephemeral task)\""
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["observable_launches"], got["count"]) == (1, 1)


@pytest.mark.parametrize("opt", ["-C", "--cd", "-m", "-c", "--model"])
def test_codex_option_operands_are_not_subcommands(opt: str) -> None:
    got = ephemeral_launches(
        _shell_call(f"codex {opt} help exec --ephemeral task", call_id="c"), "claude-code"
    )
    assert got is not None
    assert (got["observable_launches"], got["count"]) == (1, 1)


def test_bare_substitution_bash_c_argument_counts_once() -> None:
    cmd = "bash -c $(codex exec --ephemeral task)"
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["observable_launches"], got["count"]) == (1, 1)


@pytest.mark.parametrize(
    "cmd",
    [
        "(cd repo && codex exec --ephemeral task)",
        "{ cd repo && codex exec --ephemeral task; }",
        "bash -c '(cd repo && codex exec --ephemeral task)'",
    ],
)
def test_group_status_confirms_the_chain_that_ends_it(cmd: str) -> None:
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["count"], got["confirmed"]) == (1, 1)


def test_group_followed_by_another_command_does_not_confirm_its_chain() -> None:
    cmd = "(false && codex exec --ephemeral task); echo ok"
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["count"], got["confirmed"]) == (1, 0)


def test_unknown_without_the_bash_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gptme_session_records.ephemeral_launches._PARSER", None)
    assert ephemeral_launches(_shell_call("codex exec a", call_id="c"), "codex") is None


@pytest.mark.parametrize(
    ("cmd", "count"),
    [
        ("claude --system-prompt '--no-session-persistence' -p hi", 0),
        ("claude --system-prompt '--help' --no-session-persistence -p hi", 1),
        ("codex -m --ephemeral exec task", 0),
        # -r works with and without a session ID.
        ("claude -r --no-session-persistence -p hi", 1),
        ("claude -r abc --no-session-persistence -p hi", 1),
    ],
)
def test_flag_text_as_the_value_of_an_option_is_not_a_flag(cmd: str, count: int) -> None:
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["observable_launches"], got["count"], got["confirmed"]) == (1, count, count)


@pytest.mark.parametrize(
    ("cmd", "confirmed"),
    [
        ("! { false && codex exec --ephemeral task; }", 0),
        ("! (false && codex exec --ephemeral task)", 0),
        ("echo é; ! { false && codex exec --ephemeral task; }", 0),
        ("! { ! { false && codex exec --ephemeral task; }; }", 0),
        # What follows the group still decides, and an unconditional launch ran.
        ("! { false; } && codex exec --ephemeral task", 1),
        ("! { codex exec --ephemeral task; }", 1),
    ],
)
def test_success_of_a_negated_group_does_not_confirm_its_chain(cmd: str, confirmed: int) -> None:
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["count"], got["confirmed"]) == (1, confirmed)


@pytest.mark.parametrize(
    ("cmd", "count", "confirmed"),
    [
        # The outer shell expands the body before the inner one reads it.
        ('bash <<EOF\nfalse && echo "$(codex exec --ephemeral task)"; true\nEOF', 1, 1),
        ("bash <<EOF\n: '$(codex exec --ephemeral \"a (b\")'\nEOF", 1, 1),
        ("bash <<EOF\nfalse && echo `codex exec --ephemeral task`; true\nEOF", 1, 1),
        ("bash <<EOF\necho é ${x:-$(codex exec --ephemeral a)}\nEOF", 1, 1),
        ("bash <<EOF\n$(codex exec --ephemeral a)\ncodex exec --ephemeral b\nEOF", 2, 2),
        # Not expanded outside: the inner shell skips it.
        ('bash <<"EOF"\nfalse && echo "$(codex exec --ephemeral task)"; true\nEOF', 1, 0),
        ('bash <<EOF\nfalse && echo "\\$(codex exec --ephemeral task)"; true\nEOF', 1, 0),
        # The command that owns the heredoc may be skipped itself.
        ("false && bash <<EOF || true\necho $(codex exec --ephemeral a)\nEOF", 1, 0),
    ],
)
def test_outer_shell_runs_substitutions_of_a_heredoc_fed_to_a_shell(
    cmd: str, count: int, confirmed: int
) -> None:
    got = ephemeral_launches(_shell_call(cmd, call_id="c"), "claude-code")
    assert got is not None
    assert (got["count"], got["confirmed"]) == (count, confirmed)


def test_a_parser_failure_leaves_only_this_counter_unknown() -> None:
    """A generated script chaining ~1500 commands overflows the parser's recursion.

    Before the fix that RecursionError escaped ``count_messages``, so
    ``count_record`` returned None and the session lost its other five counters.
    """
    chain = " && ".join(["true"] * 1500) + " && codex exec --ephemeral 'x'"
    msgs = _shell_call(chain)
    with pytest.raises(RecursionError):
        ephemeral_launches(msgs, "claude-code")
    counts = count_messages(msgs, "claude-code")
    assert counts.ephemeral_launches is None
    assert counts.failed_calls["calls"] == 1


def test_list_valued_command_keeps_its_argument_boundaries() -> None:
    msgs = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_call_id="c1",
            tool_input={"command": ["bash", "-c", "codex exec --ephemeral task"]},
        ),
        NormalizedMessage(
            role="tool_result", content="ok", tool_call_id="c1", tool_result="ok", is_error=False
        ),
    ]
    got = ephemeral_launches(msgs, "claude-code")
    assert got["count"] == 1


@pytest.mark.parametrize(
    "cmd, count",
    [
        ("bash 3<<'EOF'\ncodex exec --ephemeral task\nEOF", 0),
        ("bash </dev/null 3<<'EOF'\ncodex exec --ephemeral task\nEOF", 0),
        ("bash <<'EOF' </dev/null\ncodex exec --ephemeral task\nEOF", 0),
        ("bash </dev/null <<'EOF'\ncodex exec --ephemeral task\nEOF", 1),
        ("bash <<'EOF' 2>/dev/null\ncodex exec --ephemeral task\nEOF", 1),
    ],
)
def test_heredoc_feeds_a_shell_only_when_it_is_the_stdin_read(cmd: str, count: int) -> None:
    got = ephemeral_launches(_shell_call(cmd), "claude-code")
    assert got["count"] == count


_TASK = "codex exec --ephemeral task"


@pytest.mark.parametrize(
    ("command", "count"),
    [
        # Redirects apply in order; closing or copying descriptor 0 counts too.
        (f"bash <<'EOF' 0<&-\n{_TASK}\nEOF", 0),
        (f"bash <<'EOF' <&-\n{_TASK}\nEOF", 0),
        (f"bash <<'EOF' <&3 3</dev/null\n{_TASK}\nEOF", 0),
        (f"bash 3<<'EOF' <&3\n{_TASK}\nEOF", 1),
        (f"bash <<'EOF' 0<&0 2>&1\n{_TASK}\nEOF", 1),
        (f"bash <<'EOF' < <(true)\n{_TASK}\nEOF", 0),
        (f"bash <<< '{_TASK}'", 1),
        (f"cat <<< '{_TASK}'", 0),
        # ssh can keep the heredoc from the remote command.
        (f"ssh -n worker 'bash -s' <<'EOF'\n{_TASK}\nEOF", 0),
        (f"ssh -Tn worker bash <<'EOF'\n{_TASK}\nEOF", 0),
        (f"ssh -f worker bash <<'EOF'\n{_TASK}\nEOF", 0),
        (f"ssh -o StdinNull=yes worker bash <<'EOF'\n{_TASK}\nEOF", 0),
        (f"ssh worker -n bash <<'EOF'\n{_TASK}\nEOF", 0),
        (f"ssh -lnobody worker bash <<'EOF'\n{_TASK}\nEOF", 1),
        (f"ssh -N worker '{_TASK}'", 0),
        (f"ssh worker 'cd work && bash -s' <<'EOF'\n{_TASK}\nEOF", 1),
        (f"ssh worker 'cat > script; bash' <<'EOF'\n{_TASK}\nEOF", 0),
        # Shell options with a value.
        (f"bash -o pipefail -c '{_TASK}'", 1),
        (f"bash -euo pipefail -c '{_TASK}'", 1),
        (f"bash -O extglob +o posix -c '{_TASK}'", 1),
        (f"bash -c -e '{_TASK}'", 1),
        (f"bash --rcfile file -c '{_TASK}'", 1),
        (f"bash -n -c '{_TASK}'", 0),
        (f"bash script.sh -c '{_TASK}'", 0),
        (f"bash -o pipefail <<'EOF'\n{_TASK}\nEOF", 1),
        (f"bash -s -- argument <<'EOF'\n{_TASK}\nEOF", 1),
        (f"bash -o pipefail script.sh <<'EOF'\n{_TASK}\nEOF", 0),
        # The same wrappers are understood for a script on stdin.
        (f"timeout 60 bash <<'EOF'\n{_TASK}\nEOF", 1),
        (f"{{ cd /; bash; }} <<'EOF'\n{_TASK}\nEOF", 1),
        (f"{{ bash; bash; }} <<'EOF'\n{_TASK}\nEOF", 1),
        (f"true | bash <<'EOF'\n{_TASK}\nEOF", 1),
    ],
)
def test_one_reading_of_shell_options_and_stdin(command: str, count: int) -> None:
    got = ephemeral_launches(_shell_call(command), "claude-code")
    assert got is not None
    assert (got["count"], got["observable_launches"]) == (count, count)
