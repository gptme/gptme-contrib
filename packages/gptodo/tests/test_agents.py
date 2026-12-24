"""Agent status files: atomic writes and malformed content (gptme/gptme-contrib#3787)."""

import json
import os
import time
from pathlib import Path

import pytest
from gptodo import agents


def _status_file(workspace: Path, agent_id: str = "a1") -> Path:
    return agents.get_agents_dir(workspace) / f"{agent_id}.status"


def test_cleanup_during_a_heartbeat_keeps_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the cleaner at the moment the heartbeat's file has been truncated."""
    agents.register_agent("a1", workspace=tmp_path)
    original = Path.write_text
    cleaned: list[str] = []

    def truncate_clean_write(path: Path, data: str, *args, **kwargs) -> int:
        path.touch()
        with path.open("w"):
            pass
        cleaned.extend(agents.cleanup_stale_agents(workspace=tmp_path))
        return original(path, data, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", truncate_clean_write)
        assert agents.update_agent_status("a1", "working", "t", workspace=tmp_path)

    assert cleaned == []
    info = agents.get_agent("a1", workspace=tmp_path)
    assert info is not None and info.status == "working"
    assert [p.name for p in agents.get_agents_dir(tmp_path).iterdir()] == ["a1.status"]


def test_failed_write_keeps_the_previous_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents.register_agent("a1", workspace=tmp_path)

    def disk_full(path: Path, *_args, **_kwargs) -> int:
        with path.open("w") as f:
            f.write("{")
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", disk_full)
        with pytest.raises(OSError, match="disk full"):
            agents.update_agent_status("a1", "working", workspace=tmp_path)

    info = agents.get_agent("a1", workspace=tmp_path)
    assert info is not None and info.status == "starting"
    assert [p.name for p in agents.get_agents_dir(tmp_path).iterdir()] == ["a1.status"]


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{}",
        b"null",
        b"[]",
        b"\xff\xfe",
        b'{"agent_id": null}',
        b'{"agent_id": "a1", "last_heartbeat": 5}',
    ],
)
def test_malformed_status_file(tmp_path: Path, content: bytes) -> None:
    agents.register_agent("ok", workspace=tmp_path)
    bad = _status_file(tmp_path)
    bad.write_bytes(content)

    assert agents.get_agent("a1", workspace=tmp_path) is None
    assert agents.update_agent_status("a1", "idle", workspace=tmp_path) is None
    listed = agents.list_agents(workspace=tmp_path, include_stale=True)
    assert [a.agent_id for a in listed] == ["ok"]
    assert agents.cleanup_stale_agents(workspace=tmp_path) == ["a1"]
    assert not bad.exists()

    bad.write_bytes(content)
    agents.register_agent("a1", workspace=tmp_path)
    assert json.loads(bad.read_text())["agent_id"] == "a1"


def test_stale_agent_is_still_cleaned_up(tmp_path: Path) -> None:
    agents.register_agent("a1", workspace=tmp_path)
    path = _status_file(tmp_path)
    data = json.loads(path.read_text())
    data["last_heartbeat"] = "2026-01-01T00:00:00Z"
    path.write_text(json.dumps(data))
    assert agents.cleanup_stale_agents(workspace=tmp_path) == ["a1"]
    assert not path.exists()


def test_null_timestamps_are_backfilled(tmp_path: Path) -> None:
    path = _status_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"agent_id": "a1", "started": null, "last_heartbeat": null}')
    assert agents.cleanup_stale_agents(workspace=tmp_path) == []
    info = agents.update_agent_status("a1", "working", workspace=tmp_path)
    assert info is not None and info.started and info.last_heartbeat


def test_cleanup_removes_only_old_orphaned_temp_files(tmp_path: Path) -> None:
    agents.register_agent("a1", workspace=tmp_path)
    status = _status_file(tmp_path)
    # Named exactly as _write_status names them.
    old = status.with_name(f".{status.name}.{'0' * 32}.tmp")
    fresh = status.with_name(f".{status.name}.{'1' * 32}.tmp")
    for tmp in (old, fresh):
        tmp.write_text("{")
    past = time.time() - 3600
    os.utime(old, (past, past))

    assert agents.cleanup_stale_agents(workspace=tmp_path) == []
    assert not old.exists()
    assert fresh.exists()  # a live writer may still be about to rename it
    assert status.exists()
