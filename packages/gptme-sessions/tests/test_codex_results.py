"""Status and text of Codex tool results, shared by transcripts and event streams."""

import json

import pytest

from gptme_sessions.codex_results import decode_codex_result
from gptme_sessions.transcript import _codex_output_text

HEADER = "Script completed\nWall time 1.0 seconds\nOutput:\n"


def done(output="x", exit_code=0):
    return json.dumps({"chunk_id": "a", "exit_code": exit_code, "output": output})


def blocks(*texts):
    return [{"type": "input_text", "text": t} for t in (HEADER, *texts)]


def truncated(*lines, total=None):
    total = len(lines) if total is None else total
    return (
        "Warning: truncated output (original token count: 10906)\n"
        f"Total output lines: {total}\n\n" + "\n".join(lines)
    )


def test_results_below_the_truncation_warning_carry_their_status():
    result = decode_codex_result(blocks(truncated(done("one"), done("two", 3))))
    assert result.exit_code == 3
    assert not result.cut
    assert result.text.endswith("one\ntwo")


def test_a_running_command_below_the_warning_keeps_its_handle():
    running = json.dumps({"chunk_id": "b", "session_id": 7, "output": ""})
    result = decode_codex_result(blocks(truncated(done(), running)))
    assert result.handles == {"session:7"}


def test_a_result_that_codex_cut_out_is_reported():
    result = decode_codex_result(blocks(truncated(done(), total=2)))
    assert result.exit_code == 0
    assert result.cut


def test_a_legacy_failure_below_a_truncation_warning_is_an_error():
    # Older results have no chunk_id; a successful sibling must not mask one.
    legacy_line = json.dumps({"exit_code": 2, "output": "push failed"})
    output = blocks(done("ok"), truncated(legacy_line))
    result = decode_codex_result(output)
    assert result.exit_code == 2
    assert not result.cut
    assert _codex_output_text(output)[1]


def test_a_failure_without_an_output_field_is_an_error():
    status = json.dumps({"chunk_id": "a", "wall_time_seconds": 0.1, "exit_code": 1})
    text, failed = _codex_output_text(blocks(status, "refused"))
    assert failed
    assert text.endswith("refused")


@pytest.mark.parametrize(
    "stdout",
    [
        "Process exited with code 1",
        "log line\n" + done(exit_code=1),
        "log line\nWarning: truncated output (original token count: 1)\n" + done(exit_code=1),
    ],
)
def test_text_a_script_printed_has_no_status(stdout):
    result = decode_codex_result(blocks(stdout))
    assert result.exit_code is None
    assert result.text.endswith(stdout)


def test_stdout_of_a_finished_command_is_not_searched_for_results():
    text = "Process exited with code 0\nOutput:\n" + done(exit_code=1)
    result = decode_codex_result(text)
    assert result.exit_code == 0
    assert result.text == text


def test_an_image_block_adds_no_text():
    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    result = decode_codex_result([*blocks(done("x", 2)), image])
    assert result.exit_code == 2
    assert "AAAA" not in result.text


@pytest.mark.parametrize("total", [3, 900])
@pytest.mark.parametrize(
    "status, exit_code, handles",
    [
        ("Process exited with code 1", 1, set()),
        ("Process exited with code 0", 0, set()),
        ("Process running with session ID 42", None, {"session:42"}),
    ],
)
def test_the_header_below_a_truncation_warning_is_read(status, exit_code, handles, total):
    result = decode_codex_result(truncated("Chunk ID: x", status, "Output:", "log", total=total))
    assert result.exit_code == exit_code
    assert result.handles == handles
    assert not result.cut, "lines missing from one command's output don't hide its status"


def test_a_failed_script_is_seen_below_a_truncation_warning():
    result = decode_codex_result(truncated("Script failed", "Output:", done(), total=900))
    assert result.script_failed
    assert result.exit_code == 0
    assert result.cut


def test_a_rejection_with_a_scripts_own_wording_does_not_fail_the_result():
    row = json.dumps({"status": "rejected", "reason": "Upload failed: 403"})
    text, failed = _codex_output_text(blocks(row))
    assert not failed
    assert text.endswith(row)


def test_an_outputless_failure_beside_a_success_in_an_array_is_an_error():
    status = {"chunk_id": "b", "exit_code": 1}
    array = json.dumps([{"chunk_id": "a", "exit_code": 0, "output": "ok"}, status])
    result = decode_codex_result(blocks(array))
    assert result.exit_code == 1
    assert _codex_output_text(blocks(array))[1]
    wrapped = json.dumps([{"status": "fulfilled", "value": status}, json.loads(done())])
    assert decode_codex_result(blocks(wrapped)).exit_code == 1


def test_a_rejection_beside_results_is_a_command_that_could_not_run():
    array = json.dumps(
        [json.loads(done()), {"status": "rejected", "reason": "sandbox denied git push"}]
    )
    result = decode_codex_result(blocks(array))
    assert result.could_not_run
    assert _codex_output_text(blocks(array))[1]


def test_a_truncation_warning_below_an_older_header_marks_the_cut():
    old_header = "Script completed\nOutput:\n"
    body = truncated(done(), total=2)
    result = decode_codex_result([{"type": "input_text", "text": old_header + body}])
    assert result.exit_code == 0
    assert result.cut
    whole = decode_codex_result([{"type": "input_text", "text": old_header + truncated(done())}])
    assert not whole.cut


def test_stdout_that_starts_with_script_failed_is_not_a_failed_script():
    printed = json.dumps({"chunk_id": "a", "exit_code": 0, "output": "Script failed is a message"})
    result = decode_codex_result([{"type": "input_text", "text": printed}])
    assert not result.script_failed
    assert result.exit_code == 0


def test_a_rejection_with_an_error_object_beside_results_could_not_run():
    array = json.dumps([json.loads(done()), {"status": "rejected", "reason": {}}])
    result = decode_codex_result(blocks(array))
    assert result.could_not_run
    assert _codex_output_text(blocks(array))[1]


def test_unframed_tool_payload_mentioning_exit_code_is_not_an_error() -> None:
    """Plain-string non-shell results (e.g. MCP) without a Codex header stay text."""
    text = "build log: Process exited with code 1 (retrying)\nok"
    r = decode_codex_result(text)
    assert r.exit_code is None
    assert r.handles == frozenset()
    assert _codex_output_text(text) == (text, False)

    with_output_line = "build log: Process exited with code 1\nOutput:\nok"
    r2 = decode_codex_result(with_output_line)
    assert r2.exit_code is None
    assert _codex_output_text(with_output_line) == (with_output_line, False)


@pytest.mark.parametrize("prefix", ["", " ", "\n", "\t"])
@pytest.mark.parametrize("cut", [False, True])
def test_legacy_process_header_context_is_preserved_below_a_warning(prefix, cut):
    text = prefix + "Process exited with code 1\nOutput:\napplication text"
    if cut:
        text = truncated(text)
    assert decode_codex_result(text, allow_legacy_shell_result=False).exit_code is None
    assert decode_codex_result(text).exit_code == 1


def test_unwrapped_application_json_without_result_identity_has_no_status():
    text = json.dumps({"exit_code": 1, "output": "application data"})
    assert decode_codex_result(text, allow_legacy_shell_result=False).exit_code is None
    assert decode_codex_result(text, allow_legacy_shell_result=False).text == text


def test_malformed_script_header_does_not_promote_application_status():
    result = decode_codex_result("Script completed\nProcess exited with code 1\napplication data")
    assert result.exit_code is None


def test_malformed_completed_script_does_not_invent_running_handles():
    result = decode_codex_result("Script completed\nProcess running with session ID 123\n")
    assert result.handles == frozenset()


def test_js_framing_keeps_older_result_blocks_without_chunk_ids():
    # The same bytes occur in genuine older write_stdin/wait results. Framing
    # establishes that context; dictionary fields alone cannot identify origin.
    legacy = json.dumps({"exit_code": 1, "output": "tests failed"})
    result = decode_codex_result(blocks(legacy), allow_legacy_shell_result=False)
    assert result.exit_code == 1
    assert result.text.endswith("tests failed")
