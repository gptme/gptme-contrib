"""Check the standalone job-output script with real files and pipes."""

import hashlib
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "scripts" / "job-output.py"
PAYLOAD = b"binary\x00\xff\r\n" * 8000


def receipt(root: Path, payload: bytes = PAYLOAD, /, **fields: object) -> None:
    data = {
        "id": "export",
        "status": "succeeded",
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        **fields,
    }
    (root / "job.json").write_text(json.dumps(data))


def run(root: Path, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    args = [sys.executable, str(TOOL), "job.json", "result", "--id", "export"]
    if data is not None:
        args.append("--save")
    return subprocess.run(
        args, cwd=root, input=data or b"", capture_output=True, timeout=10
    )


@pytest.mark.parametrize("data", [PAYLOAD, b""], ids=["payload", "empty"])
def test_save_resume_and_replay(tmp_path: Path, data: bytes) -> None:
    receipt(tmp_path, data)
    target = tmp_path / "result"
    missing = run(tmp_path)
    assert missing.returncode == 1
    assert b"same job" in missing.stderr
    assert not target.exists()
    first = run(tmp_path, data)
    assert first.returncode == 0
    assert json.loads(first.stdout) == {"result": "saved", "bytes": len(data)}
    before = target.stat()
    assert not stat.S_IMODE(before.st_mode) & 0o077
    assert target.read_bytes() == data
    for source in (None, data):
        replay = run(tmp_path, source)
        assert replay.returncode == 0
        assert json.loads(replay.stdout)["result"] == "verified"
        assert target.stat().st_ino == before.st_ino


@pytest.mark.parametrize(
    "bad",
    [PAYLOAD[:-1], PAYLOAD + b"!", b"?" + PAYLOAD[1:]],
    ids=["short", "long", "flipped"],
)
def test_bad_stream_leaves_no_file(tmp_path: Path, bad: bytes) -> None:
    receipt(tmp_path)
    result = run(tmp_path, bad)
    assert result.returncode == 1
    assert not result.stdout
    assert b"binary" not in result.stderr
    assert list(tmp_path.iterdir()) == [tmp_path / "job.json"]


@pytest.mark.parametrize(
    "fields",
    [
        {"id": "wrong"},
        {"status": "pending"},
        {"status": "failed"},
        {"bytes": True},
        {"bytes": -1},
        {"sha256": None},
    ],
)
def test_unusable_receipt(tmp_path: Path, fields: dict[str, object]) -> None:
    receipt(tmp_path, **fields)
    assert run(tmp_path, PAYLOAD).returncode == 1
    assert list(tmp_path.iterdir()) == [tmp_path / "job.json"]


@pytest.mark.parametrize("bad", [b"{", b" " * 65_537], ids=["invalid", "oversize"])
def test_bad_receipt(tmp_path: Path, bad: bytes) -> None:
    (tmp_path / "job.json").write_bytes(bad)
    result = run(tmp_path, PAYLOAD)
    assert result.returncode == 1
    assert b"Traceback" not in result.stderr
    assert not (tmp_path / "result").exists()


def test_conflict_preserves_existing_output(tmp_path: Path) -> None:
    receipt(tmp_path)
    target = tmp_path / "result"
    target.write_bytes(b"older export")
    assert run(tmp_path, PAYLOAD).returncode == 1
    assert run(tmp_path).returncode == 1
    assert target.read_bytes() == b"older export"
    assert len(list(tmp_path.iterdir())) == 2
