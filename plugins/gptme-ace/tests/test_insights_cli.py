"""Exercise the insight listing against real storage, not a permissive mock."""

import json
from unittest.mock import patch

from click.testing import CliRunner
from gptme_ace.storage import InsightStorage
from gptme_ace.visualization import cli


def test_insights_list_uses_storage_api(tmp_path):
    storage = InsightStorage(tmp_path)
    pending = storage.store_raw_insight(
        category="workflow",
        title="Preserve keyboard access",
        description="Keep the green button keyboard-accessible.",
        evidence=["session-1"],
        confidence=0.9,
        source_sessions=["session-1"],
    )
    approved = storage.store_raw_insight(
        category="workflow",
        title="Already approved",
        description="Not pending.",
        evidence=[],
        confidence=0.8,
        source_sessions=["session-2"],
    )
    storage.update_status(approved, "raw", "approved")
    with patch("gptme_ace.visualization.InsightStorage", return_value=storage):
        runner = CliRunner()
        text = runner.invoke(cli, ["insights", "list"])
        assert text.exit_code == 0, text.output or repr(text.exception)
        assert pending[:12] in text.output
        assert "keyboard-accessible" in text.output
        assert "session-1" in text.output
        assert approved[:12] not in text.output
        assert "session-2" not in text.output
        assert "Not pending." not in text.output
        result = runner.invoke(cli, ["insights", "list", "--json-output"])
        assert result.exit_code == 0, result.output or repr(result.exception)
        records = json.loads(result.output)
        assert len(records) == 1
        assert records[0]["metadata"]["insight_id"] == pending
        assert records[0]["description"] == "Keep the green button keyboard-accessible."
        limited = runner.invoke(cli, ["insights", "list", "--limit", "0", "-j"])
        assert limited.exit_code == 0
        assert json.loads(limited.output) == []
