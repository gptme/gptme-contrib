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


def test_exec_cell_with_its_own_command_keeps_that_landing():
    """A cell that polls a yielded handle *and* runs its own command keeps both.

    The cell's own landing kinds must not be overwritten by the resumed entry,
    and the yielded command stays resumable by a later pure poll.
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
    assert kinds(ex.feed(output("cell1", result(0, "To github.com:o/r.git\n")))) == ["push"]
    # The yielded commit was not discarded; a later pure poll still lands it.
    ex.feed(call("poll", "write_stdin", {"session_id": 7, "chars": ""}))
    assert kinds(ex.feed(output("poll", result(0, "[master 6528ea53] x\n")))) == ["commit"]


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
