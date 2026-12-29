"""A failed watch, clean or status must not look like success to a script."""

import pytest

pytest.importorskip("chromadb")

from click.testing import CliRunner

from gptme_rag import cli as cli_module


@pytest.mark.parametrize("command", ["watch", "clean", "status"])
def test_failure_exits_nonzero(command, tmp_path, monkeypatch):
    not_a_dir = tmp_path / "index"
    not_a_dir.write_text("file", encoding="utf-8")
    monkeypatch.setattr(cli_module, "default_persist_dir", not_a_dir)
    args = {
        "watch": ["watch", str(tmp_path), "--persist-dir", str(not_a_dir)],
        "clean": ["clean", "--force", "--persist-dir", str(not_a_dir)],
        "status": ["status"],
    }[command]

    result = CliRunner().invoke(cli_module.cli, args)

    assert "❌ Error" in result.output
    assert result.exit_code == 1
    assert not_a_dir.read_text(encoding="utf-8") == "file"
