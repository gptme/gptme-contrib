"""Codex results of commands run in parallel (``Promise.allSettled``) in one cell."""

import json

import pytest

from gptme_sessions.transcript import read_transcript

HEADER = "Script completed\nWall time 1.0 seconds\nOutput:\n"


def done(output, exit_code=0):
    return {"chunk_id": "a1", "wall_time_seconds": 0.1, "exit_code": exit_code, "output": output}


def fulfilled(value):
    return {"status": "fulfilled", "value": value}


def result_of(tmp_path, *texts):
    """The normalized result of a call whose output holds *texts* after the header."""
    rows = [
        {"type": "session_meta", "payload": {"originator": "codex_exec", "id": "s"}},
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c",
                "output": [{"type": "input_text", "text": t} for t in (HEADER, *texts)],
            },
        },
    ]
    path = tmp_path / "rollout-1.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (message,) = read_transcript(path).messages
    return message


def test_a_failed_command_in_an_array_is_an_error(tmp_path):
    entries = [fulfilled(done("first\nline")), fulfilled(done("boom", exit_code=2))]
    message = result_of(tmp_path, json.dumps(entries))
    assert message.is_error
    assert message.content.endswith("first\nline\nboom")


def test_an_array_of_successes_is_not_an_error(tmp_path):
    message = result_of(tmp_path, json.dumps([fulfilled(done("one")), done("two")]))
    assert not message.is_error
    assert message.content.endswith("one\ntwo")


@pytest.mark.parametrize("as_array", [True, False])
def test_a_command_that_could_not_run_is_an_error(tmp_path, as_array):
    entry = {"status": "rejected", "reason": "exec_command failed: sandbox denied"}
    message = result_of(tmp_path, json.dumps([entry] if as_array else entry))
    assert message.is_error
    assert message.content.endswith("sandbox denied")


def test_a_command_still_running_in_an_array_keeps_its_session(tmp_path):
    running = {"chunk_id": "b2", "session_id": 7, "output": "so far"}
    message = result_of(tmp_path, json.dumps([fulfilled(running)]))
    assert not message.is_error
    assert message.content.endswith("so far\nProcess running with session ID 7")


@pytest.mark.parametrize(
    "printed",
    [
        [1, 2],
        [],
        [{"output": "a script's own rows", "exit_code": 1}],
        [{"status": "rejected"}],
        [{"status": "rejected", "reason": "duplicate"}, {"id": 3}],
        {"status": "rejected", "reason": "duplicate"},
        [fulfilled("text")],
    ],
)
def test_json_a_script_printed_stays_as_it_was(tmp_path, printed):
    message = result_of(tmp_path, json.dumps(printed))
    assert not message.is_error
    assert message.content.endswith(json.dumps(printed))


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("suffix", ["", "\n", "\n\n"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_a_failure_in_a_later_multiline_result_block_is_an_error(tmp_path, wrapped, suffix, legacy):
    entries = [done("two"), done("boom", exit_code=2)]
    if legacy:
        for entry in entries:
            del entry["chunk_id"]
    if wrapped:
        entries = [fulfilled(entry) for entry in entries]
    message = result_of(
        tmp_path, json.dumps(done("one")), "\n".join(map(json.dumps, entries)) + suffix
    )
    assert message.is_error
    assert message.content.endswith("one\ntwo\nboom")


@pytest.mark.parametrize("reason", [{}, "sandbox denied git push"])
@pytest.mark.parametrize("reverse", [False, True])
def test_a_rejected_entry_in_a_separate_block_is_an_error(tmp_path, reason, reverse):
    entries = [fulfilled(done("one")), {"status": "rejected", "reason": reason}]
    if reverse:
        entries.reverse()
    message = result_of(tmp_path, *map(json.dumps, entries))
    assert message.is_error


def test_a_legacy_fulfilled_result_in_a_separate_block_is_an_error(tmp_path):
    entry = fulfilled({"exit_code": 2, "output": "boom"})
    message = result_of(tmp_path, json.dumps(entry))
    assert message.is_error
    assert message.content.endswith("boom")


def test_a_rejection_printed_inside_successful_stdout_is_not_an_error(tmp_path):
    stdout = json.dumps({"status": "rejected", "reason": {}})
    message = result_of(tmp_path, json.dumps(fulfilled(done(stdout))))
    assert not message.is_error
    assert message.content.endswith(stdout)


@pytest.mark.parametrize("reason", [{}, "sandbox denied git push"])
def test_a_rejected_entry_in_a_multiline_block_is_an_error(tmp_path, reason):
    entries = [fulfilled(done("two")), {"status": "rejected", "reason": reason}]
    message = result_of(tmp_path, json.dumps(done("one")), "\n".join(map(json.dumps, entries)))
    assert message.is_error


@pytest.mark.parametrize("reason", [{}, "sandbox denied git push"])
def test_a_rejected_entry_in_the_header_block_is_an_error(tmp_path, reason):
    entries = [fulfilled(done("one")), {"status": "rejected", "reason": reason}]
    path = tmp_path / "rollout-1.jsonl"
    result_of(tmp_path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["payload"]["output"] = HEADER + "\n".join(map(json.dumps, entries))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (message,) = read_transcript(path).messages
    assert message.is_error
