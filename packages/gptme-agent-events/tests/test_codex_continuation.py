"""A Codex command that yields and finishes in a later continuation poll (#2546)."""

from __future__ import annotations

import json

import pytest

from gptme_agent_events import CodexExtractor


def codex(rtype, payload, ts="2026-11-12T12:00:00.000Z"):
    return {"type": rtype, "timestamp": ts, "payload": payload}


def call(call_id, name, args):
    return codex(
        "response_item",
        {"type": "function_call", "name": name, "call_id": call_id, "arguments": json.dumps(args)},
    )


def output(call_id, out):
    return codex(
        "response_item", {"type": "custom_tool_call_output", "call_id": call_id, "output": out}
    )


def result(exit_code, stdout):
    return [json.dumps({"exit_code": exit_code, "output": stdout})]


def kinds(events):
    return [e.kind for e in events if e.kind != "tool"]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("exit_code", [0, 128])
def test_structured_session_continuation_lands(tmp_path, wrapped, exit_code):
    ex = CodexExtractor("r")
    ex.feed(codex("turn_context", {"cwd": str(tmp_path)}))
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    running = [json.dumps({"session_id": 7, "output": "running hooks"})]
    assert kinds(ex.feed(output("start", running))) == []
    assert ex.has_open_calls
    # A poll that is itself still running carries the command on again.
    ex.feed(call("poll1", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll1", running))) == []
    if wrapped:
        src = 'text(JSON.stringify(await tools.write_stdin({session_id: 7, chars: ""})));'
        poll = codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "poll2", "input": src},
        )
    else:
        poll = call("poll2", "write_stdin", {"session_id": 7, "chars": ""})
    ex.feed(poll)
    events = ex.feed(output("poll2", result(exit_code, "[master 6528ea53] x\n")))
    assert kinds(events) == (["commit"] if exit_code == 0 else ["error"])
    if exit_code == 0:
        assert events[0].detail["sha"] == "6528ea53"
    assert not ex.has_open_calls


def test_text_cell_continuation_lands_push():
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git push origin master"}))
    assert kinds(ex.feed(output("start", "Script running with cell ID 22"))) == []
    ex.feed(call("poll", "wait", {"cell_id": "22"}))
    assert kinds(ex.feed(output("poll", result(0, "To github.com:o/r.git\n")))) == ["push"]


@pytest.mark.parametrize("yielded", [False, True])
@pytest.mark.parametrize("command", ["git commit -m x", "git push origin master"])
@pytest.mark.parametrize("exit_code", [None, 0, 128])
def test_cell_landing_requires_exit_status_regardless_of_timing(yielded, command, exit_code):
    """Hiding an exec result behind text('done') cannot prove command success."""
    ex = CodexExtractor("r")
    src = f"await tools.exec_command({{cmd: {json.dumps(command)}}}); text('done');"
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "start", "input": src},
        )
    )
    call_id = "start"
    if yielded:
        assert kinds(ex.feed(output(call_id, "Script running with cell ID 22"))) == []
        ex.feed(call("poll", "wait", {"cell_id": "22"}))
        call_id = "poll"
    out = "done" if exit_code is None else result(exit_code, "done")
    events = kinds(ex.feed(output(call_id, out)))
    expected = [] if exit_code is None else ["error" if exit_code else command.split()[1]]
    assert events == expected
    assert not ex.has_open_calls


@pytest.mark.parametrize(
    "poll_out",
    [
        "write_stdin failed: Unknown process id 7",
        [json.dumps({"output": "Unknown process id 7"})],
    ],
)
def test_poll_error_without_exit_code_does_not_land(poll_out):
    """A poll result with no exit status is not proof the resumed command landed."""
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", poll_out))) == []
    assert not ex.has_open_calls


def test_poll_for_another_handle_does_not_land():
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    ex.feed(call("poll", "write_stdin", {"session_id": 8, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == []


def test_two_running_handles_are_not_attributed():
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    two = [json.dumps({"session_id": 7, "output": ""}), json.dumps({"session_id": 8, "output": ""})]
    ex.feed(output("start", two))
    assert not ex.has_open_calls
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == []


def test_exec_cell_with_its_own_command_does_not_land_resumed_commit():
    """Mixed cells land only their own command, never the resumed command.

    Aggregate output cannot attribute success to the resumed handle. Leave it
    yielded for a pure poll or expiry; reflogs cover otherwise missed landings.
    """
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "git push origin master"});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    events = ex.feed(output("cell1", result(0, "[master 6528ea53] x\nTo github.com:o/r.git\n")))
    assert kinds(events) == ["push"]
    assert ex.has_open_calls


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def test_abandoned_yielded_command_expires(monkeypatch):
    """A yielded command that is never polled again must not pin the extractor."""
    import gptme_agent_events.extractors as ex_mod

    clock = _Clock()
    monkeypatch.setattr(ex_mod, "time", clock)
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    assert ex.has_open_calls
    clock.now += ex_mod._YIELDED_TTL_S + 1
    assert not ex.has_open_calls
    # A poll after expiry has nothing to resume and lands nothing.
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == []


def test_running_cell_with_two_commands_is_not_attributed_to_one_handle():
    """A cell that resumed one command and runs another cannot pick a handle."""
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "git push origin master"});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    # The commit exited; the push yields a new session that owns only itself.
    running = [json.dumps({"session_id": 9, "output": "pushing"})]
    assert kinds(ex.feed(output("cell1", running))) == []
    ex.feed(call("poll", "write_stdin", {"session_id": 9, "chars": ""}))
    events = ex.feed(output("poll", result(0, "To github.com:o/r.git\n")))
    assert kinds(events) == []
    assert ex.has_open_calls  # the original commit is still yielded


def test_non_landing_own_command_is_not_a_pure_continuation_poll():
    """A poll cell that also runs a non-landing command keeps its own identity.

    Empty landing kinds do not mean "no command of its own": the cell's result
    must not be read as the resumed handle's, so a new session it yields cannot
    inherit the commit.
    """
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "sleep 600"});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    # The commit exited; the cell's own sleep yields a new session.
    running = [json.dumps({"session_id": 9, "output": ""})]
    assert kinds(ex.feed(output("cell1", running))) == []
    ex.feed(call("poll", "write_stdin", {"session_id": 9, "chars": ""}))
    events = ex.feed(output("poll", result(0, "To github.com:o/r.git\n")))
    assert kinds(events) == []
    assert ex.has_open_calls  # the original commit is still yielded


def test_poll_cell_with_its_own_non_landing_command_does_not_land_resumed_commit():
    """Even a commit line in mixed output cannot prove the resumed command."""
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "sleep 1"});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    events = ex.feed(output("cell1", result(0, "[master 6528ea53] x\n")))
    assert kinds(events) == []
    assert ex.has_open_calls


def test_hyphenated_handle_id_matches():
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    # The structured output keeps the raw id; the poll's JS/JSON argument must
    # tokenize it the same way or the continuation never matches.
    running = [json.dumps({"session_id": "ab-12", "output": ""})]
    assert kinds(ex.feed(output("start", running))) == []
    ex.feed(call("poll", "write_stdin", {"session_id": "ab-12", "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == ["commit"]


def test_poll_cell_without_commit_evidence_does_not_land_resumed_commit():
    """The cell's exit code is its own command's, not the resumed commit's.

    ``text(JSON.stringify(await tools.exec_command(...)))`` reports only that
    command's output, so a successful cell is no proof the resumed commit
    landed. The handle stays yielded for a poll that can actually prove it.
    """
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "sleep 1"});'
        " text(JSON.stringify(b));"
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    assert kinds(ex.feed(output("cell1", result(0, "")))) == []
    assert ex.has_open_calls
    # A later poll on the same handle still reports it, with the real sha.
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == ["commit"]
    assert not ex.has_open_calls


def test_poll_cell_running_the_same_landing_kind_does_not_double_land():
    """A resumed commit and the cell's own commit share one commit line."""
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "git commit -m y"});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    events = ex.feed(output("cell1", result(0, "[master 6528ea53] y\n")))
    # One commit line, one commit: the cell's own. The resumed one is unproven
    # and stays yielded rather than being reported with the wrong sha.
    assert kinds(events) == ["commit"]
    assert ex.has_open_calls


def test_expired_yielded_handle_is_not_resumed():
    """A poll arriving after the TTL must not land an abandoned command."""
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    assert "session:7" in ex._yielded
    entry, at = ex._yielded["session:7"]
    ex._yielded["session:7"] = (entry, at - 10**6)
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == []
    assert not ex.has_open_calls


@pytest.mark.parametrize("workdir", ['"sub"', "dir"])
def test_ambiguous_own_workdir_does_not_prove_resumed_commit(workdir):
    """An ambiguous-workdir own commit must not prove the resumed commit (#3202).

    Even when feed() blanks the cell's pending kinds, its command text still
    prevents treating it as a pure poll. Mixed output never lands the resume.
    """
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        f' const b = await tools.exec_command({{cmd: "git commit -m y", workdir: {workdir}}});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    # The cell's own commit line names sha abc1234, not the resumed command's.
    events = ex.feed(output("cell1", result(0, "[master abc1234] y\n")))
    assert kinds(events) == []
    assert ex.has_open_calls  # the resumed commit stays yielded, not guessed


def test_pr_url_alone_does_not_prove_resumed_push():
    """`gh pr create` output must not prove a resumed git push (#3202)."""
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git push origin master"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    src = (
        'const a = await tools.write_stdin({session_id: 7, chars: ""});'
        ' const b = await tools.exec_command({cmd: "gh pr create --fill"});'
    )
    ex.feed(
        codex(
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "cell1", "input": src},
        )
    )
    events = ex.feed(output("cell1", result(0, "https://github.com/o/r/pull/42\n")))
    # The cell's own `gh pr create` lands pr_open; the resumed push does not
    # land from a URL it never printed.
    assert kinds(events) == ["pr_open"]
    assert ex.has_open_calls


def test_interrupted_pure_poll_expires(monkeypatch):
    """Taking over a handle must not remove its abandoned-call retention bound."""
    import gptme_agent_events.extractors as ex_mod

    clock = _Clock()
    monkeypatch.setattr(ex_mod, "time", clock)
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert ex.has_open_calls
    clock.now += ex_mod._YIELDED_TTL_S + 1
    assert not ex.has_open_calls
    # A late result cannot resurrect a command already evicted for inactivity.
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == []


def test_two_text_running_handles_are_not_attributed():
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(
        output("start", "Process running with session ID 7\nProcess running with session ID 8\n")
    )
    assert not ex.has_open_calls
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == []


def test_interrupted_mixed_poll_expires(monkeypatch):
    import gptme_agent_events.extractors as ex_mod

    clock = _Clock()
    monkeypatch.setattr(ex_mod, "time", clock)
    ex = CodexExtractor("r")
    ex.feed(call("start", "exec_command", {"cmd": "git commit -m x"}))
    ex.feed(output("start", [json.dumps({"session_id": 7, "output": ""})]))
    ex.feed(
        codex(
            "response_item",
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "mixed",
                "input": 'await tools.write_stdin({session_id: 7}); await tools.exec_command({cmd: "sleep 1"});',
            },
        )
    )
    assert ex.has_open_calls
    assert "mixed" in ex._mixed_calls
    clock.now += ex_mod._YIELDED_TTL_S + 1
    assert not ex.has_open_calls
    assert not ex._mixed_calls
