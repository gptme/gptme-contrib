"""The Codex rollout header cache must not change what a tree scan returns."""

import json
from pathlib import Path
from typing import Any

import pytest

from gptme_sessions import session_tree


def _rollout(root: Path, day: str, thread_id: str, parent: str | None = None) -> Path:
    directory = root / "2026" / "01" / day
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-{day}-{thread_id}.jsonl"
    path.write_text(_header(thread_id, parent), encoding="utf-8")
    return path


def _header(thread_id: str, parent: str | None, role: str = "explorer") -> str:
    payload: dict[str, Any] = {"id": thread_id}
    if parent:
        payload["source"] = {
            "subagent": {"thread_spawn": {"parent_thread_id": parent, "agent_role": role}}
        }
    return json.dumps({"type": "session_meta", "payload": payload}) + "\n"


@pytest.fixture(autouse=True)
def _empty_cache():
    session_tree._read_codex_rollout_linkage.cache_clear()


def _children(parent: Path) -> list[tuple[str, str]]:
    return [
        (thread_id, meta["agentType"])
        for _f, thread_id, _p, meta, _d in session_tree._codex_subagent_tree_entries(parent)
    ]


def test_each_header_is_read_once_across_sessions(tmp_path: Path) -> None:
    first = _rollout(tmp_path, "01", "a")
    second = _rollout(tmp_path, "02", "b")
    _rollout(tmp_path, "03", "child", parent="a")

    assert _children(first) == [("child", "explorer")]
    assert _children(second) == []
    assert _children(first) == [("child", "explorer")]

    assert session_tree._read_codex_rollout_linkage.cache_info().misses == 3


def test_changed_and_new_rollouts_are_seen(tmp_path: Path) -> None:
    parent = _rollout(tmp_path, "01", "a")
    child = _rollout(tmp_path, "02", "child")  # no parent link yet
    assert _children(parent) == []

    child.write_text(_header("child", "a"), encoding="utf-8")
    _rollout(tmp_path, "03", "late", parent="child")

    assert _children(parent) == [("child", "explorer"), ("late", "explorer")]


def test_callers_cannot_poison_the_cache(tmp_path: Path) -> None:
    child = _rollout(tmp_path, "01", "child", parent="a")
    session_tree._codex_rollout_linkage_detail(child)[3]["agentType"] = "changed"

    assert session_tree._codex_rollout_linkage_detail(child)[3] == {"agentType": "explorer"}


def test_failed_reads_are_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    child = _rollout(tmp_path, "01", "child", parent="a")
    real_open = Path.open

    def fail(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise OSError("too many open files")

    monkeypatch.setattr(Path, "open", fail)
    assert session_tree._codex_rollout_linkage_detail(child) == (None, None, 1, {})

    monkeypatch.setattr(Path, "open", real_open)
    assert session_tree._codex_rollout_linkage_detail(child)[:2] == ("child", "a")
    missing = tmp_path / "rollout-missing.jsonl"
    assert session_tree._codex_rollout_linkage_detail(missing) == (None, None, 1, {})


@pytest.mark.parametrize("source", [None, "cli", "exec", "vscode"])
def test_manual_forks_are_not_spawned_children(tmp_path: Path, source: str | None) -> None:
    parent = _rollout(tmp_path, "01", "root")
    fork = _rollout(tmp_path, "02", "manual")
    payload = {"id": "manual", "forked_from_id": "root"}
    if source is not None:
        payload["source"] = source
    fork.write_text(
        json.dumps({"type": "session_meta", "payload": payload}) + "\n", encoding="utf-8"
    )

    assert session_tree._codex_rollout_linkage_detail(fork)[1] is None
    assert session_tree._codex_subagent_tree_entries(parent) == []


@pytest.mark.parametrize(
    "evidence",
    [
        {"source": "subagent"},
        {"source": {"subagent": {"thread_spawn": {}}}},
        {"agent_path": "/root/explorer"},
        {"subagent_history_start_ordinal": 0},
    ],
)
def test_subagent_forks_keep_legacy_parent_fallback(tmp_path: Path, evidence: dict) -> None:
    parent = _rollout(tmp_path, "01", "root")
    child = _rollout(tmp_path, "02", "child")
    payload = {"id": "child", "forked_from_id": "root", **evidence}
    child.write_text(
        json.dumps({"type": "session_meta", "payload": payload}) + "\n", encoding="utf-8"
    )

    assert session_tree._codex_rollout_linkage_detail(child)[1] == "root"
    assert [entry[1] for entry in session_tree._codex_subagent_tree_entries(parent)] == ["child"]


def test_manual_source_does_not_inherit_subagent_role_markers(tmp_path: Path) -> None:
    fork = _rollout(tmp_path, "01", "manual")
    payload = {
        "id": "manual",
        "forked_from_id": "root",
        "source": "cli",
        "agent_path": "/root/old-child",
        "subagent_history_start_ordinal": 0,
    }
    fork.write_text(
        json.dumps({"type": "session_meta", "payload": payload}) + "\n", encoding="utf-8"
    )
    assert session_tree._codex_rollout_linkage_detail(fork)[1] is None
