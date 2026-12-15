"""Receipt recovery must not trust a replaceable directory or linked files."""

import asyncio
import json
from pathlib import Path

import pytest
from gptme_voice.realtime.call_scoped_lookup import (
    CallScopedLookup,
    CompanionIdentity,
)
from gptme_voice.realtime.tool_bridge import ToolResult


def adapter(path: Path) -> CallScopedLookup:
    async def inner(*args, **kwargs):
        return ToolResult(success=True, output="real answer")

    return CallScopedLookup(
        identity=CompanionIdentity("/ws", "group-1", "conv-1"),
        inner=inner,
        receipt_dir=path,
    )


def forged_receipt() -> str:
    return json.dumps(
        {
            "workspace": "/ws",
            "call_group_id": "group-1",
            "conversation_id": "conv-1",
            "request_id": "req-0001",
            "query": "q",
            "state": "completed",
            "result": "forged answer",
        }
    )


def test_writable_existing_ancestor_is_rejected(tmp_path: Path) -> None:
    parent = tmp_path / "replaceable"
    parent.mkdir(mode=0o777)
    parent.chmod(0o777)
    with pytest.raises(PermissionError):
        adapter(parent / "state" / "receipts")
    assert parent.stat().st_mode & 0o777 == 0o777


def test_symlink_ancestor_is_rejected(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    actual.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    with pytest.raises(OSError):
        adapter(alias / "receipts")


def test_receipt_io_stays_in_opened_directory(tmp_path: Path) -> None:
    path = tmp_path / "receipts"
    lookup = adapter(path)
    original = tmp_path / "original"
    path.rename(original)
    path.mkdir(mode=0o700)
    (path / "req-0001.json").write_text(forged_receipt())
    assert lookup.inspect() == []
    result = asyncio.run(lookup.submit("q", request_id="req-0001"))
    assert result.output == "real answer"
    assert (
        json.loads((original / "req-0001.json").read_text())["result"] == "real answer"
    )
    assert json.loads((path / "req-0001.json").read_text())["result"] == "forged answer"
    lookup.close()


def test_symlink_receipt_is_not_replayed(tmp_path: Path) -> None:
    path = tmp_path / "receipts"
    path.mkdir(mode=0o700)
    forged = tmp_path / "forged.json"
    forged.write_text(forged_receipt())
    (path / "req-0001.json").symlink_to(forged)
    lookup = adapter(path)
    assert lookup.inspect() == []
    result = asyncio.run(lookup.submit("q", request_id="req-0001"))
    assert result.output == "real answer"
    assert json.loads(forged.read_text())["result"] == "forged answer"
    lookup.close()


def test_group_writable_receipt_is_not_replayed(tmp_path: Path) -> None:
    path = tmp_path / "receipts"
    path.mkdir(mode=0o700)
    receipt = path / "req-0001.json"
    receipt.write_text(forged_receipt())
    receipt.chmod(0o666)
    lookup = adapter(path)
    assert lookup.inspect() == []
    lookup.close()


def test_fifo_receipt_is_not_opened_as_blocking_input(tmp_path: Path) -> None:
    import os

    path = tmp_path / "receipts"
    path.mkdir(mode=0o700)
    os.mkfifo(path / "req-0001.json")
    lookup = adapter(path)
    assert lookup.inspect() == []
    lookup.close()


def test_hardlinked_receipt_is_not_replayed(tmp_path: Path) -> None:
    import os

    path = tmp_path / "receipts"
    path.mkdir(mode=0o700)
    source = tmp_path / "other.json"
    source.write_text(forged_receipt())
    os.link(source, path / "req-0001.json")
    lookup = adapter(path)
    assert lookup.inspect() == []
    lookup.close()


def test_directory_descriptor_is_released(tmp_path: Path) -> None:
    import os

    lookup = adapter(tmp_path / "receipts")
    fd = lookup._receipt_fd
    lookup.close()
    lookup.close()
    with pytest.raises(OSError):
        os.fstat(fd)


def test_failed_recovery_releases_directory_descriptor(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    from gptme_voice.realtime import call_scoped_lookup

    path = tmp_path / "receipts"
    path.mkdir(mode=0o700)
    (path / "req-0001.json").write_text("[]")
    opened = []
    original = call_scoped_lookup.open_receipt_directory

    def record(directory):
        fd = original(directory)
        opened.append(fd)
        return fd

    monkeypatch.setattr(call_scoped_lookup, "open_receipt_directory", record)
    with pytest.raises(ValueError):
        adapter(path)
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_automatic_id_reservation_stays_in_opened_directory(tmp_path: Path) -> None:
    path = tmp_path / "receipts"
    first = adapter(path)
    original = tmp_path / "original"
    path.rename(original)
    path.mkdir(mode=0o700)
    second = adapter(original)
    first_id = first._allocate_request_id()
    second_id = second._allocate_request_id()
    assert first_id != second_id
    assert (original / f"{first_id}.json").exists()
    assert list(path.iterdir()) == []
    first.close()
    second.close()


@pytest.mark.parametrize("request_id", ["req/bad", "..", "", "bad\x00id"])
def test_invalid_explicit_id_is_rejected_before_admission(
    tmp_path: Path, request_id
) -> None:
    lookup = adapter(tmp_path / "receipts")
    with pytest.raises(ValueError):
        asyncio.run(lookup.submit("q", request_id=request_id))
    assert lookup._active is None
    assert lookup._by_id == {}
    result = asyncio.run(lookup.submit("q"))
    assert result.output == "real answer"
    lookup.close()


def test_close_keeps_fd_until_active_receipt_finishes(tmp_path: Path) -> None:
    import os

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def inner(*args, **kwargs):
            started.set()
            await release.wait()
            return ToolResult(success=True, output="real answer")

        lookup = CallScopedLookup(
            identity=CompanionIdentity("/ws", "group-1", "conv-1"),
            inner=inner,
            receipt_dir=tmp_path / "receipts",
        )
        task = asyncio.create_task(lookup.submit("q"))
        await started.wait()
        fd = lookup._receipt_fd
        lookup.close()
        try:
            os.fstat(fd)
        finally:
            release.set()
            await task
        with pytest.raises(OSError):
            os.fstat(fd)

    asyncio.run(scenario())


def test_renamed_directory_preserves_live_recovery_ownership(tmp_path: Path) -> None:
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def inner(*args, **kwargs):
            started.set()
            await release.wait()
            return ToolResult(success=True, output="real answer")

        path = tmp_path / "receipts"
        lookup = CallScopedLookup(
            identity=CompanionIdentity("/ws", "group-1", "conv-1"),
            inner=inner,
            receipt_dir=path,
        )
        task = asyncio.create_task(lookup.submit("q"))
        await started.wait()
        original = tmp_path / "original"
        path.rename(original)
        other = adapter(original)
        try:
            assert (
                json.loads((original / "req-0001.json").read_text())["state"]
                == "running"
            )
        finally:
            release.set()
            await task
            lookup.close()
            other.close()

    asyncio.run(scenario())


def test_closed_inspector_retains_rejected_and_sibling_receipts(tmp_path: Path) -> None:
    """Use submit/hangup/close, as call teardown and post-call reporting do."""

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def inner(*args, **kwargs):
            started.set()
            await release.wait()
            return ToolResult(success=True, output="real answer")

        path = tmp_path / "receipts"
        lookup = CallScopedLookup(
            identity=CompanionIdentity("/ws", "group-1", "conv-1"),
            inner=inner,
            receipt_dir=path,
            max_waiting=0,
        )
        active = asyncio.create_task(lookup.submit("active"))
        await started.wait()
        try:
            busy = await lookup.submit("overflow")
            assert not busy.success
            assert "busy" in busy.error
        finally:
            release.set()
            await active
        await lookup.hangup()
        deferred = await lookup.submit("after hangup")
        assert not deferred.success
        assert "deferred" in deferred.error
        sibling = adapter(path)
        await sibling.submit("sibling")
        sibling.close()
        before = [row.to_dict() for row in lookup.inspect()]
        assert [row["state"] for row in before] == [
            "completed",
            "busy",
            "deferred",
            "completed",
        ]
        lookup.close()
        assert [row.to_dict() for row in lookup.inspect()] == before
        # Closing freezes the anchored view; never reopen a replacement path.
        path.rename(tmp_path / "original")
        path.mkdir(mode=0o700)
        (path / "req-0001.json").write_text(forged_receipt())
        assert [row.to_dict() for row in lookup.inspect()] == before

    asyncio.run(scenario())


def test_directory_receipt_scan_closes_descriptors(tmp_path: Path, monkeypatch) -> None:
    import os

    from gptme_voice.realtime import receipt_directory

    path = tmp_path / "receipts"
    lookup = adapter(path)
    (path / "req-0001.json").mkdir()
    opened = []
    real_open = os.open

    def track_open(name, flags, *args, **kwargs):
        fd = real_open(name, flags, *args, **kwargs)
        if name == "req-0001.json":
            opened.append(fd)
        return fd

    monkeypatch.setattr(receipt_directory.os, "open", track_open)
    try:
        for _ in range(3):
            assert lookup.inspect() == []
            assert opened
            with pytest.raises(OSError):
                os.fstat(opened[-1])
    finally:
        lookup.close()
        # Clean leaked fds even when testing the pre-fix implementation.
        for fd in set(opened):
            try:
                os.close(fd)
            except OSError:
                pass


@pytest.mark.parametrize("invalid", [{"invalid": True}, float("inf"), []])
def test_close_ignores_late_malformed_receipt(tmp_path: Path, invalid) -> None:
    path = tmp_path / "receipts"
    lookup = adapter(path)
    asyncio.run(lookup.submit("valid"))
    sibling = adapter(path)
    asyncio.run(sibling.submit("sibling"))
    sibling.close()
    data = json.loads(forged_receipt())
    data["request_id"] = "req-0003"
    data["turn_boundary"] = invalid
    (path / "req-0003.json").write_text(json.dumps([] if invalid == [] else data))
    lookup.close()
    assert [row.query for row in lookup.inspect()] == ["valid", "sibling"]


@pytest.mark.parametrize("when_closed", ["running", "queued", "completed"])
def test_explicit_retry_after_close_reuses_admitted_request(
    tmp_path: Path, when_closed: str
) -> None:
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def inner(task, **kwargs):
            calls.append(task)
            started.set()
            await release.wait()
            return ToolResult(success=True, output=f"answer:{task}")

        lookup = CallScopedLookup(
            identity=CompanionIdentity("/ws", "group-1", "conv-1"),
            inner=inner,
            receipt_dir=tmp_path / "receipts",
        )
        active = asyncio.create_task(lookup.submit("active", request_id="req-0001"))
        await started.wait()
        tasks = [active]
        request_id = "req-0001"
        query = "active"
        if when_closed == "queued":
            request_id, query = "req-0002", "queued"
            tasks.append(
                asyncio.create_task(lookup.submit(query, request_id=request_id))
            )
            await asyncio.sleep(0)
            assert lookup.status_snapshot()["waiting_count"] == 1
        elif when_closed == "completed":
            release.set()
            await active
        lookup.close()
        retry = asyncio.create_task(lookup.submit(query, request_id=request_id))
        tasks.append(retry)
        try:
            await asyncio.sleep(0)
            if when_closed != "completed":
                assert not retry.done()
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
            assert results[-1] is results[-2]
            assert results[-1].output == f"answer:{query}"
            assert calls == (
                ["active", "queued"] if when_closed == "queued" else ["active"]
            )
            assert not lookup._finalizer.alive
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            lookup.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("request_id", [None, "req-9999"])
def test_closed_submit_rejects_new_work_with_error(tmp_path: Path, request_id) -> None:
    lookup = adapter(tmp_path / "receipts")
    lookup.close()
    result = asyncio.run(lookup.submit("new work", request_id=request_id))
    assert not result.success
    assert result.error == "companion closed"
    assert lookup.inspect() == []
    assert list(lookup.receipt_dir.iterdir()) == []
