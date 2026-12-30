"""Positive and negative fixtures for the ephemeral_launches behavior counter."""

from __future__ import annotations

from gptme_session_records.behavior_counters import VERSIONS, count_messages
from gptme_session_records.ephemeral_launches import ephemeral_launches
from gptme_sessions.transcript import NormalizedMessage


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
