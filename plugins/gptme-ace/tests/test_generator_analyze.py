"""`generator analyze` on the two kinds of log that yield no chains."""

from click.testing import CliRunner
from gptme_ace.generator import cli


def test_jsonl_conversation_is_an_error(tmp_path):
    log = tmp_path / "conversation.jsonl"
    log.write_text('{"role": "user", "content": "hi"}\n')
    result = CliRunner().invoke(cli, ["analyze", str(log), "--dry-run"])
    assert result.exit_code == 1
    assert "conversation.jsonl" in result.output


def test_text_log_without_chains_still_exits_zero(tmp_path):
    log = tmp_path / "20270101-120000.log"
    log.write_text("<think>no action follows</think>\nJust prose.\n")
    result = CliRunner().invoke(cli, ["analyze", str(log), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "No chains found" in result.output
