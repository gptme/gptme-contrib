"""Offline controls for the ATIF parity experiment; no real transcripts."""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("atif", reason="optional ATIF comparison dependency")
pytest.importorskip(
    "gptme_session_records", reason="records package required by the comparison script"
)

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare-atif-parity.py"


@pytest.fixture
def parity():
    spec = importlib.util.spec_from_file_location("compare_atif_parity", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def manifest(tmp_path):
    source = tmp_path / "rollout.jsonl"
    rows = [
        {
            "type": "session_meta",
            "timestamp": "2026-01-01T00:00:00Z",
            "payload": {
                "id": "synthetic",
                "originator": "codex_cli_rs",
                "cwd": "/example",
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-01-01T00:00:01Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "pytest PRIVATE_SENTINEL"}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-01-01T00:00:02Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Visible reply."}],
            },
        },
    ]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            [
                {
                    "harness": "codex",
                    "path": str(source),
                    "expected_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                }
            ]
        )
    )
    return path, source


def test_real_adapters_and_fts_keep_report_content_free(parity, tmp_path):
    path, _ = manifest(tmp_path)
    report = parity.run(path)
    assert len(report["rows"]) == 1
    assert len(report["searches"]) == 16
    assert report["rows"][0]["atif_validate_exit"] == 0
    query = next(
        r
        for r in report["searches"]
        if r["harness"] == "all" and r["query"] == "pytest"
    )
    assert query["native_sessions"] == query["atif_sessions"] == 1
    serialized = json.dumps(report)
    assert "PRIVATE_SENTINEL" not in serialized
    assert str(tmp_path) not in serialized


def test_changed_snapshot_is_rejected_before_comparison(parity, tmp_path):
    path, source = manifest(tmp_path)
    source.write_text(source.read_text() + "\n")
    with pytest.raises(ValueError, match="Snapshot hash differs"):
        parity.run(path)


def test_parser_failure_does_not_quote_private_record(
    parity, tmp_path, monkeypatch, capsys
):
    def fail(_manifest):
        raise ValueError("PRIVATE_SENTINEL from a malformed transcript")

    monkeypatch.setattr(parity, "run", fail)
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--manifest", "unused", "--output", str(output)]
    )
    with pytest.raises(SystemExit) as exc:
        parity.main()
    assert "ValueError" in str(exc.value)
    assert "PRIVATE_SENTINEL" not in str(exc.value)
    captured = capsys.readouterr()
    assert "PRIVATE_SENTINEL" not in captured.out + captured.err
    assert not output.exists()


def test_source_fingerprint_works_without_git(parity, monkeypatch):
    def missing_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(parity.subprocess, "run", missing_git)
    provenance = parity.reader_provenance()
    assert provenance["checkout_commit"] is None
    assert len(provenance["source_sha256"]) == 64
    assert provenance["source_files"] > 0


def test_exact_and_partial_matches_are_not_compared_as_overlap(parity, monkeypatch):
    """Native exact vs ATIF partial fallback must not count as shared sessions."""
    from types import SimpleNamespace

    def result(session_id):
        return SimpleNamespace(session_id=session_id, snippets=[])

    def fake_search(query, path, harness=None, max_results=100):
        if path == "native":
            return SimpleNamespace(results=[result("a")], partial=False)
        return SimpleNamespace(results=[result("a"), result("b")], partial=True)

    monkeypatch.setattr(parity.index, "search_index", fake_search)
    rows = parity.compare_search("native", "atif", "atif", {}, {}, [])
    row = next(r for r in rows if r["query"] == "git-safe-commit")
    assert row["match_mode_comparable"] is False
    assert row["native_partial"] is False and row["atif_partial"] is True
    for key in (
        "shared_sessions",
        "native_only_sessions",
        "atif_only_sessions",
        "native_only_restored_by_reasoning",
        "same_top5_order",
    ):
        assert row[key] is None

    def same_mode(query, path, harness=None, max_results=100):
        return SimpleNamespace(results=[result("a")], partial=False)

    monkeypatch.setattr(parity.index, "search_index", same_mode)
    row = parity.compare_search("native", "atif", "atif", {}, {}, [])[0]
    assert row["match_mode_comparable"] is True and row["shared_sessions"] == 1


def test_reasoning_control_in_other_match_mode_is_not_counted(parity, monkeypatch):
    from types import SimpleNamespace

    def fake_search(query, path, harness=None, max_results=100):
        sessions = {"native": ["a", "b"], "atif": ["b"], "control": ["a"]}[path]
        return SimpleNamespace(
            results=[SimpleNamespace(session_id=s, snippets=[]) for s in sessions],
            partial=path != "control",
        )

    monkeypatch.setattr(parity.index, "search_index", fake_search)
    row = parity.compare_search("native", "atif", "control", {}, {}, [])[0]
    assert row["match_mode_comparable"] is True
    assert row["native_only_sessions"] == 1
    assert row["native_only_restored_by_reasoning"] is None
