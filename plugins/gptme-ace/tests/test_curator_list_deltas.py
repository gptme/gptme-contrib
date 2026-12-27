"""Tests for CuratorAgent.list_deltas and CLI list resilience against malformed delta files."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from gptme_ace.curator import CuratorAgent, cli


def _make_curator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CuratorAgent:
    monkeypatch.chdir(tmp_path)
    curator = CuratorAgent(dry_run=True)
    curator.delta_dir = tmp_path / "deltas"
    (curator.delta_dir / "pending").mkdir(parents=True, exist_ok=True)
    return curator


def _valid_delta(
    delta_id: str = "delta-1",
    created: str = "2026-12-27T10:00:00Z",
    lesson_id: str = "lesson-1",
    operations: list | None = None,
    source_insights: list | None = None,
) -> dict:
    return {
        "delta_id": delta_id,
        "lesson_id": lesson_id,
        "operations": [{"type": "add", "section": "rules", "content": "x"}]
        if operations is None
        else operations,
        "created": created,
        "source_insights": ["ins-1"] if source_insights is None else source_insights,
    }


def _write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_list_deltas_returns_valid_sorted_descending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    _write_json(pending / "old.json", _valid_delta("delta-old", "2026-12-26T10:00:00Z"))
    _write_json(pending / "new.json", _valid_delta("delta-new", "2026-12-27T10:00:00Z"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-new", "delta-old"]
    assert result[0]["operations_count"] == 1


def test_list_deltas_skips_corrupt_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    (pending / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_list_deltas_skips_invalid_utf8_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    (pending / "bad_bytes.json").write_bytes(b"\xff\xfe\x00\x01")
    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_list_deltas_skips_unreadable_json_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    (pending / "unreadable.json").mkdir()
    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_list_deltas_skips_non_dict_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    _write_json(pending / "list.json", ["not", "a", "dict"])
    _write_json(pending / "null.json", None)
    _write_json(pending / "num.json", 42)
    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_list_deltas_skips_incomplete_delta_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    for missing_key in (
        "delta_id",
        "lesson_id",
        "operations",
        "created",
        "source_insights",
    ):
        incomplete = _valid_delta(f"missing-{missing_key}")
        del incomplete[missing_key]
        _write_json(pending / f"missing_{missing_key}.json", incomplete)
    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_list_deltas_skips_null_or_non_list_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    null_ops = _valid_delta("delta-null-ops")
    null_ops["operations"] = None
    _write_json(pending / "null_ops.json", null_ops)

    str_ops = _valid_delta("delta-str-ops")
    str_ops["operations"] = "not-a-list"
    _write_json(pending / "str_ops.json", str_ops)

    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_list_deltas_skips_invalid_source_insights_and_metadata_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"

    null_insights = _valid_delta("delta-null-ins")
    null_insights["source_insights"] = None
    _write_json(pending / "null_ins.json", null_insights)

    bad_elem_insights = _valid_delta("delta-bad-ins")
    bad_elem_insights["source_insights"] = ["ok", 123]
    _write_json(pending / "bad_ins.json", bad_elem_insights)

    null_created = _valid_delta("delta-null-created")
    null_created["created"] = None
    _write_json(pending / "null_created.json", null_created)

    _write_json(pending / "good.json", _valid_delta("delta-good"))

    result = curator.list_deltas("pending")
    assert [d["delta_id"] for d in result] == ["delta-good"]


def test_cli_list_survives_corrupt_and_incomplete_delta_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    curator = _make_curator(tmp_path, monkeypatch)
    pending = curator.delta_dir / "pending"
    (pending / "corrupt.json").write_text("{broken", encoding="utf-8")
    null_ins = _valid_delta("delta-bad")
    null_ins["source_insights"] = None
    _write_json(pending / "bad.json", null_ins)
    _write_json(pending / "good.json", _valid_delta("delta-cli-ok"))

    runner = CliRunner()
    with patch("gptme_ace.curator.CuratorAgent", return_value=curator):
        res = runner.invoke(cli, ["list", "--status", "pending"])

    assert res.exit_code == 0, res.output
    assert "Delta: delta-cli-ok" in res.output
    assert "Source Insights: ins-1" in res.output
