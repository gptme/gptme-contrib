"""workspace_read: open a file workspace_search surfaced, without a subagent."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from gptme_voice.rag import VoiceRag
from gptme_voice.realtime.tool_bridge import GptmeToolBridge

BRIEF = "state/standup-brief.json"


def _bridge(tmp_path: Path, sources: list[str]) -> GptmeToolBridge:
    rag = VoiceRag(
        workspace=str(tmp_path),
        enabled=True,
        search_impl=lambda query, n: [
            {"source": s, "mtime": None, "snippet": "…"} for s in sources
        ],
    )
    return GptmeToolBridge(workspace=str(tmp_path), rag=rag)


@pytest.mark.asyncio
async def test_search_then_read_opens_the_brief_without_a_subagent(
    tmp_path: Path,
) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / BRIEF).write_text('{"goals": ["ship v0.14.4b3"]}\n')
    bridge = _bridge(tmp_path, [BRIEF])

    await bridge.handle_function_call("workspace_search", {"query": "standup brief"})
    result = await bridge.handle_function_call("workspace_read", {"path": BRIEF})

    assert result["status"] == "ok"
    assert result["content"] == '{"goals": ["ship v0.14.4b3"]}\n'
    assert "next_offset" not in result
    assert not bridge._pending_tasks
    receipt = bridge._tool_calls[-1]
    assert receipt["name"] == "workspace_read"
    assert BRIEF not in str(receipt["arguments"]) + str(receipt["result"])


@pytest.mark.asyncio
async def test_read_requires_a_prior_search_hit(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / BRIEF).write_text("secret-ish\n")
    (tmp_path / "other.md").write_text("x\n")
    bridge = _bridge(tmp_path, ["other.md"])

    before = await bridge.handle_function_call("workspace_read", {"path": "other.md"})
    await bridge.handle_function_call("workspace_search", {"query": "anything"})
    unsearched = await bridge.handle_function_call("workspace_read", {"path": BRIEF})

    assert "search for the file first" in before["error"]
    assert "search for the file first" in unsearched["error"]


@pytest.mark.asyncio
async def test_long_file_reads_in_pages(tmp_path: Path) -> None:
    text = "".join(f"line {i}\n" for i in range(2000))
    (tmp_path / "long.md").write_text(text)
    bridge = _bridge(tmp_path, ["long.md"])
    await bridge.handle_function_call("workspace_search", {"query": "long"})

    first = await bridge.handle_function_call("workspace_read", {"path": "long.md"})
    second = await bridge.handle_function_call(
        "workspace_read", {"path": "long.md", "offset": first["next_offset"]}
    )

    assert len(first["content"]) == 4000
    assert first["content"] + second["content"] == text[:8000]
    assert first["total_chars"] == len(text)


@pytest.mark.asyncio
async def test_read_does_not_follow_a_symlink_out_of_the_workspace(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("private\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link.md").symlink_to(outside)
    bridge = _bridge(workspace, ["link.md"])
    await bridge.handle_function_call("workspace_search", {"query": "link"})

    result = await bridge.handle_function_call("workspace_read", {"path": "link.md"})

    assert "content" not in result
    assert "private" not in str(result)


@pytest.mark.asyncio
async def test_read_rejects_traversal_even_if_surfaced(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, ["../etc/passwd"])
    await bridge.handle_function_call("workspace_search", {"query": "x"})

    result = await bridge.handle_function_call(
        "workspace_read", {"path": "../etc/passwd"}
    )

    assert "content" not in result
    assert "traversal" in result["error"]


@pytest.mark.asyncio
async def test_recent_journal_behind_a_symlinked_journal_dir_is_readable(
    tmp_path: Path,
) -> None:
    """The recap search follows a symlinked journal/; a hit it returned reads too."""
    pytest.importorskip("gptme_rag")
    day = datetime.now(timezone.utc).date().isoformat()
    real = tmp_path / "journal-repo"
    (real / day).mkdir(parents=True)
    (real / day / "session.md").write_text("did the thing\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "journal").symlink_to(real, target_is_directory=True)
    source = f"journal/{day}/session.md"
    rag = VoiceRag(workspace=str(workspace), enabled=True)
    bridge = GptmeToolBridge(workspace=str(workspace), rag=rag)
    search = await bridge.handle_function_call("workspace_search", {"query": "today"})
    assert search["results"][0]["source"] == source

    result = await bridge.handle_function_call("workspace_read", {"path": source})

    assert result["status"] == "ok"
    assert result["content"] == "did the thing\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("advance_seconds", [180, 2 * 86400])
async def test_recap_hit_remains_readable_after_recency_window_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_seconds: int
) -> None:
    """Use the real recap search, then read/page after its cutoff has moved."""
    pytest.importorskip("gptme_rag")
    import gptme_voice.rag as rag_module

    clock = datetime(2026, 12, 15, 23, 59, tzinfo=timezone.utc).timestamp()
    day = datetime.fromtimestamp(clock, tz=timezone.utc).date().isoformat()
    real = tmp_path / "journal-repo" / day
    real.mkdir(parents=True)
    text = "did the thing\n" * 400
    journal = real / "session.md"
    journal.write_text(text)
    os.utime(journal, (clock - 58 * 60, clock - 58 * 60))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "journal").symlink_to(real.parent, target_is_directory=True)
    monkeypatch.setattr(rag_module.time, "time", lambda: clock)
    rag = VoiceRag(workspace=str(workspace), enabled=True, recency_hours=1)
    bridge = GptmeToolBridge(workspace=str(workspace), rag=rag)

    search = await bridge.handle_function_call("workspace_search", {"query": "today"})
    source = search["results"][0]["source"]
    assert source == f"journal/{day}/session.md"

    clock += advance_seconds
    assert rag.collect_recent_files() == []
    first = await bridge.handle_function_call("workspace_read", {"path": source})
    assert first["status"] == "ok"
    second = await bridge.handle_function_call(
        "workspace_read", {"path": source, "offset": first["next_offset"]}
    )
    assert first["content"] + second["content"] == text
    assert not bridge._pending_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [0, 4000])
async def test_recap_read_bounds_io_when_surfaced_journal_grows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    """Search a small journal, then bound the actual read after it grows."""
    import io

    from gptme_voice.rag import _MAX_FILE_BYTES

    pytest.importorskip("gptme_rag")
    day = datetime.now(timezone.utc).date().isoformat()
    journal = tmp_path / "journal" / day / "session.md"
    journal.parent.mkdir(parents=True)
    journal.write_text("work done\n" * 500)
    bridge = GptmeToolBridge(
        workspace=str(tmp_path),
        rag=VoiceRag(workspace=str(tmp_path), enabled=True),
    )
    search = await bridge.handle_function_call("workspace_search", {"query": "today"})
    source = search["results"][0]["source"]
    journal.write_bytes(b"x" * (_MAX_FILE_BYTES + 100))
    data = journal.read_bytes()
    reads = []
    original_open = Path.open

    class TrackedRead(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return super().read(size)

    def tracked_open(path: Path, *args, **kwargs):
        if path == journal:
            return TrackedRead(data)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked_open)
    result = await bridge.handle_function_call(
        "workspace_read", {"path": source, "offset": offset}
    )

    assert "too large" in result["error"]
    assert reads == [_MAX_FILE_BYTES + 1]
    assert "content" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["[draft].md", "why?.md", "star*.md"])
async def test_read_literal_metacharacters_from_configured_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    """Use a real glob search, then pass its exact source to the read tool."""
    pytest.importorskip("gptme_rag")
    monkeypatch.setenv("GPTME_VOICE_RAG_SOURCE_PATHS", "notes/*.md")
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / filename).write_text("release checklist\n")
    bridge = GptmeToolBridge(
        workspace=str(tmp_path),
        rag=VoiceRag(workspace=str(tmp_path), enabled=True),
    )
    search = await bridge.handle_function_call(
        "workspace_search", {"query": "release checklist", "include_paths": ["notes"]}
    )
    source = search["results"][0]["source"]
    assert source == f"notes/{filename}"

    result = await bridge.handle_function_call("workspace_read", {"path": source})

    assert result.get("status") == "ok", result
    assert result["content"] == "release checklist\n"
