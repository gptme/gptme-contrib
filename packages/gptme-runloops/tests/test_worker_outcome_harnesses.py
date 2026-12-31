"""The ship/engage/observe label is the same for every harness.

Split from ``test_worker_records.py``, which is over the file-size limit.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from gptme_runloops.worker_records import (
    augment_with_outcome_subtype,
    detect_worker_outcome_subtype,
)


def _claude_code(cmd: str) -> dict:
    block = {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}
    return {"type": "assistant", "message": {"content": [block]}}


def _grok(cmd: str) -> dict:
    return {
        "type": "tool_call",
        "toolCallId": "call-1",
        "toolName": "run_terminal_command",
        "title": "run_terminal_command",
        "kind": "execute",
        "status": "pending",
        "rawInput": {"command": cmd, "description": "x"},
        "content": [],
        "locations": [],
    }


def _codex(cmd: str) -> dict:
    payload = {
        "type": "function_call",
        "name": "exec_command",
        "arguments": json.dumps({"cmd": cmd}),
        "call_id": "call-1",
    }
    return {"type": "response_item", "payload": payload}


def _codex_code_mode(cmd: str) -> dict:
    source = (
        f"text(await tools.exec_command({{cmd:{json.dumps(cmd)},yield_time_ms:9}}));"
    )
    payload = {
        "type": "custom_tool_call",
        "name": "exec",
        "input": source,
        "call_id": "call-1",
    }
    return {"type": "response_item", "payload": payload}


def _codex_shell(command: str | list[str]) -> dict:
    """Codex's legacy ``shell`` tool, which also accepts a direct argv."""
    payload = {
        "type": "function_call",
        "name": "shell",
        "arguments": json.dumps({"command": command}),
        "call_id": "call-1",
    }
    return {"type": "response_item", "payload": payload}


GROK_FIRST_ROW = {"type": "available_commands", "tools": [], "commands": []}
HARNESSES = [_claude_code, _grok, _codex, _codex_code_mode]


def _label(tmp_path: Path, *entries: dict) -> str:
    path = tmp_path / "trajectory.jsonl"
    lines = [json.dumps(e) for e in entries]
    if "payload" in entries[0]:
        meta = {"type": "session_meta", "payload": {"id": "s", "cwd": "/"}}
        lines.insert(0, json.dumps(meta))
    if "toolCallId" in entries[0]:
        lines.insert(0, json.dumps(GROK_FIRST_ROW))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return detect_worker_outcome_subtype(path)


@pytest.mark.parametrize("entry", HARNESSES)
@pytest.mark.parametrize(
    ("cmd", "label"),
    [
        ("cd /repo && gh pr create --fill", "ship"),
        ("git push origin HEAD", "engage"),
        ("gh api repos/o/r/issues/5/comments -f body=hi", "engage"),
        ("gh pr view 5 --comments", "observe"),
        ("rg 'gh pr create' docs", "observe"),
    ],
)
def test_every_harness_gets_the_same_label(tmp_path, entry, cmd, label) -> None:
    assert _label(tmp_path, entry(cmd)) == label


@pytest.mark.parametrize(
    ("command", "label"),
    [
        (["bash", "-lc", "cd /repo && gh pr create --fill"], "ship"),
        (["/bin/sh", "-c", "git push origin HEAD"], "engage"),
        # `bash -c <script> [arg...]`: the extras are positional parameters.
        (["bash", "-c", "echo hi", ";", "gh", "pr", "create"], "observe"),
        (["bash", "-c", "echo hi", "bash", "gh", "pr", "create"], "observe"),
        (["git", "push", "origin", "HEAD"], "engage"),
        (["gh", "pr", "create", "--fill"], "ship"),
        (["gh", "pr", "view", "5", "--comments"], "observe"),
    ],
)
def test_codex_command_lists_are_not_reduced_to_the_last_arg(
    tmp_path, command, label
) -> None:
    assert _label(tmp_path, _codex_shell(command)) == label


@pytest.mark.parametrize(
    ("cmd", "label"),
    [
        # The separator is inside quotes: the shell never runs a second command.
        ('git commit -m "fix; gh pr create"', "observe"),
        ('echo "a; git push"', "observe"),
        ("echo 'a && gh pr create'", "observe"),
        # An escaped quote opens no span, so the push after it is still seen.
        ("printf don\\'t; git push origin HEAD", "engage"),
        ("echo a\\;b && gh pr create --fill", "ship"),
        # An escaped separator is data.
        ("echo a\\; git push", "observe"),
        # A real separator outside quotes is still a command.
        ("cd /repo && gh pr create --fill", "ship"),
        ("git commit -m done && git push", "engage"),
        # A quoted assignment value is still a value, so the command after it
        # is seen; an empty quoted value is one too.
        ('TOKEN="value" git push origin HEAD', "engage"),
        ("TOKEN='a b' gh pr create --fill", "ship"),
        ('env A="" B=1 git push', "engage"),
        ('TOKEN="value" gh pr view 5', "observe"),
    ],
)
def test_separators_inside_quotes_are_not_commands(tmp_path, cmd, label) -> None:
    assert _label(tmp_path, _claude_code(cmd)) == label


@pytest.mark.parametrize(
    ("command", "label"),
    [
        (["bash", "-lc", "cd /repo && gh pr create --fill"], "ship"),
        # `-c` after a script path belongs to the script; the command is a
        # positional parameter that never runs.
        (["bash", "script.sh", "-lc", "gh pr create"], "observe"),
        # Option flags may precede the inline-script flag.
        (["bash", "-e", "-c", "git push origin HEAD"], "engage"),
    ],
)
def test_a_wrapper_reads_only_its_inline_script(tmp_path, command, label) -> None:
    assert _label(tmp_path, _codex_shell(command)) == label


@pytest.mark.parametrize("value", [[], None, 42, "text"])
@pytest.mark.parametrize("harness", ["claude-code", "gptme"])
@pytest.mark.parametrize(
    ("command", "label"),
    [("gh pr create --fill", "ship"), ("git push origin HEAD", "engage")],
)
def test_non_object_rows_do_not_hide_later_commands(
    tmp_path, value, harness, command, label
) -> None:
    """An odd JSON value must not stop scanning the rest of the trajectory."""
    entry = (
        _claude_code(command)
        if harness == "claude-code"
        else {
            "role": "assistant",
            "content": "@shell(call-1): " + json.dumps({"command": command}),
        }
    )
    path = tmp_path / "trajectory.jsonl"
    path.write_text(
        json.dumps(value) + "\n" + json.dumps(entry) + "\n", encoding="utf-8"
    )
    assert detect_worker_outcome_subtype(path) == label


def test_a_malformed_assistant_entry_is_observe(tmp_path) -> None:
    """One odd line must not abort the session-record write."""
    assert _label(tmp_path, {"type": "assistant", "message": "not-a-dict"}) == "observe"
    assert _label(tmp_path, {"type": "assistant", "message": None}) == "observe"


@pytest.mark.parametrize(
    ("cmd", "label"),
    [
        # Reading comments is a read; the same endpoint with a body is a reply.
        ("gh api repos/o/r/pulls/5/comments --jq '.[].body'", "observe"),
        ("gh api repos/o/r/issues/5/comments --paginate", "observe"),
        ("gh api repos/o/r/pulls/5/comments -f body=done", "engage"),
        # Writes made another way than `gh pr comment` or a plain `git push`.
        ("gh api -X POST repos/o/r/pulls/5/comments/1/replies -f body=x", "engage"),
        ("timeout 300 git push origin HEAD", "engage"),
        ("python3 /w/reply-to-thread.py o/r 5 1 done", "engage"),
        ("/w/safe-pr-create.sh --repo o/r --title x", "ship"),
    ],
)
def test_reads_and_writes_through_other_commands(tmp_path, cmd, label) -> None:
    assert _label(tmp_path, _claude_code(cmd)) == label


def _codex_exec_source(source: str) -> dict:
    """Codex code mode: the raw JavaScript passed to the ``exec`` tool."""
    payload = {
        "type": "custom_tool_call",
        "name": "exec",
        "input": source,
        "call_id": "call-1",
    }
    return {"type": "response_item", "payload": payload}


@pytest.mark.parametrize(
    ("command", "label"),
    [
        # A direct argv is exec'd without a shell, so separators inside an
        # element are data — the quoted command was never executed.
        (["git", "commit", "-m", "fix; gh pr create"], "observe"),
        (["git", "commit", "-m", "fix\ngh pr create"], "observe"),
        (["git", "commit", "-m", "a && git push"], "observe"),
        (["echo", ";", "gh", "pr", "create"], "observe"),
    ],
)
def test_separators_inside_a_direct_argv_element_are_not_commands(
    tmp_path, command, label
) -> None:
    assert _label(tmp_path, _codex_shell(command)) == label


@pytest.mark.parametrize(
    ("source", "label"),
    [
        ('await tools.exec_command({cmd: "git push origin HEAD"});', "engage"),
        ('await tools.exec_command({"cmd": "git push origin HEAD"});', "engage"),
        ('await tools.exec_command({"cmd": "gh pr create --fill"});', "ship"),
        ("await tools.exec_command({cmd: 'gh pr create --fill'});", "ship"),
        ('await tools.exec_command({"cmd": "gh pr view 5"});', "observe"),
        # The command merely quoted as data is still not a command.
        ('await tools.exec_command({"cmd": "rg \'gh pr create\' docs"});', "observe"),
    ],
)
def test_codex_code_mode_reads_a_quoted_cmd_key(tmp_path, source, label) -> None:
    assert _label(tmp_path, _codex_exec_source(source)) == label


@pytest.mark.parametrize(
    ("source", "label"),
    [
        # The command is not written in the call: it ran, but was not read.
        ('const a = {cmd: "git push"}; await tools.exec_command(a);', "unknown"),
        (
            'for (const cmd of ["gh pr create"]) await tools.exec_command({cmd});',
            "unknown",
        ),
        ('await tools["exec_command"]({cmd: "git push"});', "unknown"),
        ("await Promise.all(cmds.map(tools.exec_command));", "unknown"),
        # A command that was read decides, whatever else is in the script.
        (
            'await tools.exec_command(a); await tools.exec_command({cmd: "git push"});',
            "engage",
        ),
        # Template strings are read like the other quotes.
        ("await tools.exec_command({cmd: `git push origin ${b}`});", "engage"),
        ("await tools.exec_command({cmd: `cd x\ngh pr create`});", "ship"),
        ("await tools.exec_command({cmd: `gh pr view ${n}`});", "observe"),
        # JavaScript escapes are decoded, so the second line is a command.
        (r"await tools.exec_command({cmd: 'cd x\ngh pr create'});", "ship"),
        (r"await tools.exec_command({cmd: `cd x\ngit push`});", "engage"),
        # Escapes that JavaScript allows and JSON does not.
        (r"""await tools.exec_command({cmd: "echo don\'t\ngit push"});""", "observe"),
        (r"""await tools.exec_command({cmd: "echo \'a\'\ngit push"});""", "engage"),
        (
            r"""await tools.exec_command({cmd: "echo \x41 \ud83d\ude00\ngit push"});""",
            "engage",
        ),
        # Only a part of the command is written in the call.
        ('await tools.exec_command({cmd: "cd x && " + push});', "unknown"),
        ('await tools.exec_command({cmd: "git push" + flags});', "engage"),
        ("await tools.exec_command({cmd: `${c}`});", "unknown"),
        ("await tools.exec_command({cmd: `cd ${d} && ${c}`});", "unknown"),
        # Only the object's own key is the command.
        (
            """await tools.exec_command({cmd: r, why: "run cmd: 'gh pr create'"});""",
            "unknown",
        ),
        (
            """await tools.exec_command({cmd: "ls", why: ", cmd: 'git push'"});""",
            "observe",
        ),
        ('await tools.exec_command({cmd: "ls", env: {cmd: "git push"}});', "observe"),
        ('await tools.exec_command({cmd: "ls", a: [{cmd: "git push"}]});', "observe"),
        (
            'await tools.exec_command({env: {A: "1"}, cmd: "git push" /* x */});',
            "engage",
        ),
        ('await tools.exec_command({cmd: ok ? "ls" : "git push"});', "unknown"),
        ('await tools.exec_command({workdir: "/x", "cmd" : "git push"});', "engage"),
        # A quote in a regular expression opens no string; a division is no regex.
        (
            """const s = o.replace(/'/g, ""); await tools.exec_command({cmd: "git push"});""",
            "engage",
        ),
        (
            """const s = o.split(/["/`]/); await tools.exec_command({cmd: "git push"});""",
            "engage",
        ),
        (
            """const n = a / 2; await tools.exec_command({cmd: "git push"}); b / 2;""",
            "engage",
        ),
        # Mentions that run nothing.
        ("// tools.exec_command(a)\ntext(1);", "observe"),
        ("text('tools.exec_command(a)');", "observe"),
        ("text('exec_command'); my_exec_command(a);", "observe"),
    ],
)
def test_a_code_mode_command_that_cannot_be_read_is_not_observe(
    tmp_path, source, label
) -> None:
    assert _label(tmp_path, _codex_exec_source(source)) == label


def test_an_unrecognised_trajectory_is_unknown(tmp_path) -> None:
    """No agent turn was read, which is not evidence of a read-only pass."""
    path = tmp_path / "trajectory.jsonl"
    path.write_text('not json\n{"type": "something_new"}\n', encoding="utf-8")
    assert detect_worker_outcome_subtype(path) == "unknown"


@pytest.mark.parametrize("error", [ModuleNotFoundError, KeyError, AttributeError])
def test_a_failing_reader_does_not_stop_the_record(
    tmp_path, monkeypatch, error
) -> None:
    def fail(path):
        raise error("reader")

    monkeypatch.setattr("gptme_sessions.transcript.read_transcript", fail)
    path = tmp_path / "trajectory.jsonl"
    path.write_text(json.dumps(_grok("git push")) + "\n", encoding="utf-8")
    record = augment_with_outcome_subtype({"outcome": "productive"}, path)
    assert record == {"outcome": "productive", "outcome_subtype": "unknown"}


@pytest.mark.parametrize(
    "entries",
    [
        # Claude Code: assistant turns that ran no Bash command.
        [
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "x"}]},
            }
        ],
        # gptme: an assistant message with no tool call.
        [{"role": "assistant", "content": "nothing to run"}],
    ],
)
def test_claude_code_and_gptme_never_reach_the_fallback(
    tmp_path, monkeypatch, entries
) -> None:
    """A pass that ran no command stays ``observe`` whatever the fallback finds."""

    ship = SimpleNamespace(
        role="assistant", tool_name="Bash", tool_input={"command": "gh pr create"}
    )
    monkeypatch.setattr(
        "gptme_sessions.transcript.read_transcript",
        lambda path: SimpleNamespace(messages=[ship]),
    )
    path = tmp_path / "trajectory.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    assert detect_worker_outcome_subtype(path) == "observe"


@pytest.mark.parametrize(
    ("source", "label"),
    [
        # A `cmd` literal in a comment is not a call.
        (
            '// cmd: "gh pr create"\nawait tools.exec_command({cmd: "gh pr view 5"});',
            "observe",
        ),
        (
            '/* {cmd: "gh pr create"} */ await tools.exec_command({cmd: "gh pr view 5"});',
            "observe",
        ),
        # Nor is one in a data object that no exec_command call receives.
        (
            'const notes = {cmd: "gh pr create"};\n'
            'await tools.exec_command({cmd: "gh pr view 5"});',
            "observe",
        ),
        # A commented-out key inside the call's own object is skipped too.
        (
            'await tools.exec_command({\n  // cmd: "gh pr create",\n'
            '  cmd: "gh pr view 5",\n});',
            "observe",
        ),
        # A `//` inside a string is not a comment: the real call after it counts.
        (
            'const u = "https://x.test"; await tools.exec_command({cmd: "git push"});',
            "engage",
        ),
        # Every call in the script is read, each from its own object.
        (
            'await tools.exec_command({cmd: "gh pr view 5"});\n'
            'await tools.exec_command({cmd: "gh pr create --fill", yield_time_ms: 9});',
            "ship",
        ),
        # The call itself is still read when other text surrounds it.
        (
            '// done\nconst r = await tools.exec_command({cmd: "git push origin HEAD"});',
            "engage",
        ),
    ],
)
def test_codex_code_mode_reads_only_the_exec_command_object(
    tmp_path, source, label
) -> None:
    assert _label(tmp_path, _codex_exec_source(source)) == label
