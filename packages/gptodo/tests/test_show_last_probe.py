"""``gptodo show`` surfaces the latest wait-sweep probe receipt for waiting tasks."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(repo: Path, name: str, state: str) -> None:
    (repo / "tasks" / f"{name}.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-01-01T00:00:00+00:00\n---\n# {name}\n"
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "tasks").mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


def _show_once(repo: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(cli, ["show", name])
    assert result.exit_code == 0, result.output
    return result.output


def _show(repo: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    """Run `gptodo show` cold (index built) and warm (index reused).

    The warm output is returned so every receipt-semantics test below also
    covers the incremental index; the cold run must agree on the row.
    """
    cold = _show_once(repo, monkeypatch, name)
    warm = _show_once(repo, monkeypatch, name)
    assert ("Last probe" in cold) == ("Last probe" in warm)
    return warm


def _receipt(task: str, minutes_ago: int, **fields: object) -> str:
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    return json.dumps({"task_id": task, "ts": ts, **fields}) + "\n"


def test_waiting_task_shows_latest_probe_receipt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    _task(repo, "busy", "active")
    now = datetime.now(timezone.utc)
    rows = [
        {"task_id": "gated", "exit_code": 1, "ts": (now - timedelta(hours=3)).isoformat()},
        {"task_id": "busy", "exit_code": 0, "ts": now.isoformat()},
        {
            "task_id": "gated",
            "exit_code": 1,
            "result": "fail",
            "source": "graphql-batch",
            "ts": (now - timedelta(minutes=7)).isoformat(),
        },
    ]
    (repo / "state").mkdir()
    (repo / "state" / "probe-history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows) + "not json\n"
    )

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "7m ago: fail (graphql-batch, exit 1)" in output
    # Only waiting tasks carry the row.
    assert "Last probe" not in _show(repo, monkeypatch, "busy")


def test_no_history_file_means_no_row(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _task(repo, "gated", "waiting")
    assert "Last probe" not in _show(repo, monkeypatch, "gated")


@pytest.mark.parametrize("name", ["café-launch", 'quoted-"task', "back\\slash-task"])
@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_show_matches_json_escaped_task_names(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, ensure_ascii: bool
) -> None:
    _task(repo, name, "waiting")
    (repo / "state").mkdir()
    receipt = {
        "task_id": name,
        "exit_code": 0,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    (repo / "state" / "probe-history.jsonl").write_text(
        json.dumps(receipt, ensure_ascii=ensure_ascii) + "\n", encoding="utf-8"
    )

    output = _show(repo, monkeypatch, name)
    assert "Last probe" in output
    assert "ago: pass (shell, exit 0)" in output


@pytest.mark.parametrize("corrupt_first", [True, False])
def test_invalid_utf8_bytes_do_not_break_show(
    repo: Path, monkeypatch: pytest.MonkeyPatch, corrupt_first: bool
) -> None:
    """A partially written multibyte sequence must not abort `gptodo show`.

    After ``errors="replace"`` the corrupted bytes are U+FFFD *inside a JSON
    string*, so the line still parses — only its timestamp is unusable. Both
    orders matter: with the corrupted record newest (the concurrent-writer
    case) the earlier readable receipt must still render.
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    good = json.dumps(
        {
            "task_id": "gated",
            "exit_code": 0,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
    ).encode()
    # Truncated UTF-8 sequence, as a concurrent writer can leave behind.
    corrupt = b'{"task_id": "gated", "exit_code": 1, "ts": "\xff\xfe"}\n'
    lines = corrupt + good + b"\n" if corrupt_first else good + b"\n" + corrupt
    (repo / "state" / "probe-history.jsonl").write_bytes(lines)

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "ago: pass (shell, exit 0)" in output


def test_receipt_without_result_or_exit_code_is_unknown(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    receipt = {
        "task_id": "gated",
        "source": "graphql-batch",
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    (repo / "state" / "probe-history.jsonl").write_text(json.dumps(receipt) + "\n")

    output = _show(repo, monkeypatch, "gated")
    assert "ago: unknown (graphql-batch)" in output
    assert "exit None" not in output


@pytest.mark.parametrize("field", ["result", "source"])
@pytest.mark.parametrize("value", ["fail [rate-limited]", "[/x]"])
def test_show_renders_receipt_fields_as_literal_text(
    repo: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    receipt = {
        "task_id": "gated",
        "exit_code": 1,
        "ts": datetime.now(timezone.utc).isoformat(),
        field: value,
    }
    (repo / "state" / "probe-history.jsonl").write_text(json.dumps(receipt) + "\n")

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert value in output


@pytest.mark.parametrize("bad_ts", [None, "", "not-a-timestamp"])
def test_unusable_ts_on_newest_receipt_keeps_earlier_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, bad_ts: object
) -> None:
    """An unreadable `ts` must not hide the previous readable receipt.

    Wait-sweep writers can append a row without a timestamp; the reader must
    fall back to the newest row it can actually render rather than reporting
    nothing (which reads as "the probe never ran").
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    rows = [
        {
            "task_id": "gated",
            "exit_code": 1,
            "result": "fail",
            "source": "graphql-batch",
            "ts": (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat(),
        },
        {"task_id": "gated", "exit_code": 0, "result": "pass", "ts": bad_ts},
    ]
    (repo / "state" / "probe-history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "7m ago: fail (graphql-batch, exit 1)" in output


def test_appended_receipts_are_picked_up_by_the_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    history.write_text(_receipt("gated", 30, exit_code=1, source="graphql-batch"))
    assert "30m ago: fail (graphql-batch, exit 1)" in _show(repo, monkeypatch, "gated")

    with history.open("a") as fh:
        fh.write(_receipt("other", 6, exit_code=1))
        fh.write(_receipt("gated", 5, exit_code=0, source="shell"))
    assert "5m ago: pass (shell, exit 0)" in _show(repo, monkeypatch, "gated")


def test_indexed_history_is_not_decoded_again(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A preview only decodes bytes appended since the last one.

    Rewriting an already-indexed record in place (same length, between the
    fingerprinted head and tail) must not change the answer: proof that
    `show` did not re-read the indexed prefix.
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    padding = "".join(_receipt(f"filler-{i:02d}", 8, exit_code=1) for i in range(60))
    assert len(padding) > 4096  # wider than each fingerprint window
    history.write_text(
        padding + _receipt("gated", 9, result="fail", source="graphql-batch") + padding
    )
    assert "9m ago: fail (graphql-batch)" in _show(repo, monkeypatch, "gated")

    data = history.read_bytes()
    history.write_bytes(data.replace(b'"result": "fail"', b'"result": "FAKE"', 1))
    assert "9m ago: fail (graphql-batch)" in _show(repo, monkeypatch, "gated")


@pytest.mark.parametrize("how", ["replace", "rewrite-in-place"])
def test_rotated_history_rebuilds_the_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A rotated or rewritten log must not serve rows from the old index.

    The new log is larger than the old indexed offset and carries the task's
    receipt only *before* that offset, so resuming from the stale offset
    would keep showing the old row.
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    history.write_text(
        _receipt("gated", 40, result="fail", source="old")
        + "".join(_receipt(f"filler-{i}", 39, exit_code=1) for i in range(20))
    )
    assert "40m ago: fail (old)" in _show(repo, monkeypatch, "gated")

    rotated = _receipt("gated", 2, result="pass", source="new") + "".join(
        _receipt(f"rotated-filler-{i}", 1, exit_code=1) for i in range(40)
    )
    if how == "replace":
        tmp = history.with_suffix(".tmp")
        tmp.write_text(rotated)
        tmp.replace(history)
    else:
        history.write_text(rotated)  # same inode, truncated and regrown
    output = _show(repo, monkeypatch, "gated")
    assert "2m ago: pass (new)" in output
    assert "(old)" not in output


def test_in_place_rewrite_with_identical_tail_rebuilds_the_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Truncate-and-regrow to the old size with a byte-identical tail.

    Receipts in one sweep often end in identical fields, so the bytes just
    before the indexed offset can match after a same-inode rewrite. Only the
    head differs here, and the stale index must still be rejected.
    """
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    filler = "".join(_receipt(f"filler-{i:02d}", 30, exit_code=1) for i in range(60))
    old_head = _receipt("gated", 40, result="fail", source="old")
    new_head = _receipt("gated", 2, result="pass", source="new")
    assert len(old_head) == len(new_head)
    history.write_text(old_head + filler)
    assert "40m ago: fail (old)" in _show(repo, monkeypatch, "gated")

    history.write_text(new_head + filler)  # same inode, same size, same tail
    output = _show(repo, monkeypatch, "gated")
    assert "2m ago: pass (new)" in output
    assert "(old)" not in output


def test_unterminated_last_line_is_reread_once_complete(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer mid-append must not have its record skipped forever."""
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    complete = _receipt("gated", 4, exit_code=0, source="shell")
    history.write_text(_receipt("gated", 50, exit_code=1) + complete[:20])
    assert "50m ago: fail (shell, exit 1)" in _show(repo, monkeypatch, "gated")

    with history.open("a") as fh:
        fh.write(complete[20:])
    assert "4m ago: pass (shell, exit 0)" in _show(repo, monkeypatch, "gated")


def test_complete_record_without_trailing_newline_is_shown(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    (repo / "state" / "probe-history.jsonl").write_text(
        _receipt("gated", 50, exit_code=1) + _receipt("gated", 4, exit_code=0).rstrip("\n")
    )
    assert "4m ago: pass (shell, exit 0)" in _show(repo, monkeypatch, "gated")


@pytest.mark.parametrize("cache_state", ["unwritable", "corrupt"])
def test_unusable_index_falls_back_to_full_scan(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    cache_state: str,
) -> None:
    _task(repo, "gated", "waiting")
    (repo / "state").mkdir()
    (repo / "state" / "probe-history.jsonl").write_text(
        _receipt("gated", 6, exit_code=1, source="graphql-batch")
    )
    cache = tmp_path_factory.mktemp("cache")
    if cache_state == "unwritable":
        # XDG_CACHE_HOME pointing at a regular file: the index dir can't exist.
        blocker = cache / "not-a-dir"
        blocker.write_text("")
        monkeypatch.setenv("XDG_CACHE_HOME", str(blocker))
    else:
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        _show_once(repo, monkeypatch, "gated")
        (index,) = (cache / "gptodo" / "probe-receipts").glob("*.json")
        index.write_text("{not json")
    assert "6m ago: fail (graphql-batch, exit 1)" in _show(repo, monkeypatch, "gated")


@pytest.mark.parametrize("spelling", ["symlink", "relative"])
def test_path_aliases_reuse_the_receipt_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """Direct and preview callers must share the index across root spellings."""
    from gptodo import probe_receipts

    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    history.write_text(_receipt("gated", 7, exit_code=0))
    if spelling == "symlink":
        alias = repo.parent / f"{repo.name}-link"
        alias.symlink_to(repo, target_is_directory=True)
    else:
        monkeypatch.chdir(repo.parent)
        alias = Path(repo.name)

    expected = probe_receipts.last_probe_check(repo, "gated")
    assert expected is not None
    parsed: list[bytes] = []
    original = probe_receipts._parse_receipt

    def track_parse(raw: bytes) -> tuple[str, dict[str, object]] | None:
        parsed.append(raw)
        return original(raw)

    monkeypatch.setattr(probe_receipts, "_parse_receipt", track_parse)
    for root in (alias, repo, alias):
        assert probe_receipts.last_probe_check(root, "gated") == expected
        assert not parsed, "Changing root spelling must not decode indexed receipts"

    appended = _receipt("gated", 2, exit_code=1)
    with history.open("a") as fh:
        fh.write(appended)
    assert "2m ago: fail" in (probe_receipts.last_probe_check(alias, "gated") or "")
    assert parsed == [appended.encode()]
    parsed.clear()
    assert "2m ago: fail" in (probe_receipts.last_probe_check(repo, "gated") or "")
    assert not parsed


@pytest.mark.parametrize("warm", [False, True])
def test_rotation_during_scan_does_not_publish_a_stale_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, warm: bool
) -> None:
    """A scan of A must not be cached with B's fingerprint after rotation."""
    from gptodo import probe_receipts

    (repo / "state").mkdir()
    history = repo / "state" / "probe-history.jsonl"
    old = _receipt("gated", 7, result="fail", source="old")
    new = _receipt("gated", 2, result="pass", source="new")
    assert len(old) == len(new)
    history.write_text(old)
    if warm:
        assert "fail (old)" in (probe_receipts.last_probe_check(repo, "gated") or "")
        with history.open("a") as fh:
            fh.write(_receipt("other", 1, exit_code=0))
    original = probe_receipts._fingerprint
    calls = 0

    def rotate_before_fingerprint(fh: object, offset: int) -> str:
        nonlocal calls
        calls += 1
        # Fingerprint before scanning, on warm load, then after scanning.
        if calls == (3 if warm else 2):
            history.write_text(new + history.read_text()[len(old) :])
        return original(fh, offset)

    with monkeypatch.context() as patch:
        patch.setattr(probe_receipts, "_fingerprint", rotate_before_fingerprint)
        probe_receipts.last_probe_check(repo, "gated")
    for _ in range(2):
        assert "pass (new)" in (probe_receipts.last_probe_check(repo, "gated") or "")


@pytest.mark.parametrize("entry", [None, [], {"ts": "invalid"}])
def test_invalid_cached_entry_rebuilds_from_history(
    repo: Path, monkeypatch: pytest.MonkeyPatch, entry: object
) -> None:
    import os

    from gptodo import probe_receipts

    (repo / "state").mkdir()
    (repo / "state" / "probe-history.jsonl").write_text(_receipt("gated", 7, exit_code=0))
    expected = probe_receipts.last_probe_check(repo, "gated")
    (index,) = (Path(os.environ["XDG_CACHE_HOME"]) / "gptodo" / "probe-receipts").glob("*.json")
    data = json.loads(index.read_text())
    data["latest"]["gated"] = entry
    index.write_text(json.dumps(data))
    assert expected is not None
    assert probe_receipts.last_probe_check(repo, "gated") == expected


def test_non_utf8_workspace_path_keeps_receipt_readable(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from gptodo import probe_receipts

    root = repo / os.fsdecode(b"repo-\xff")
    (root / "state").mkdir(parents=True)
    (root / "state" / "probe-history.jsonl").write_text(_receipt("gated", 7, exit_code=0))
    for _ in range(2):
        assert "7m ago: pass" in (probe_receipts.last_probe_check(root, "gated") or "")


def _write_receipt(repo: Path, **fields: object) -> None:
    (repo / "state").mkdir(exist_ok=True)
    receipt = {
        "task_id": "gated",
        "exit_code": 1,
        "source": "shell",
        "ts": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        **fields,
    }
    (repo / "state" / "probe-history.jsonl").write_text(json.dumps(receipt) + "\n")


def test_future_next_eligible_renders_utc_clock(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    # A non-UTC offset must still render as the UTC clock time.
    when = datetime.now(timezone.utc) + timedelta(minutes=20)
    _write_receipt(repo, next_eligible=when.astimezone(timezone(timedelta(hours=2))).isoformat())

    output = _show(repo, monkeypatch, "gated")
    assert f"5m ago: fail (shell, exit 1), next {when:%H:%MZ}" in output


def test_past_next_eligible_renders_next_tick(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _task(repo, "gated", "waiting")
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    _write_receipt(repo, next_eligible=past.isoformat().replace("+00:00", "Z"))

    assert "5m ago: fail (shell, exit 1), next tick" in _show(repo, monkeypatch, "gated")


@pytest.mark.parametrize("bad", [None, "", "soon", 1797253616])
def test_missing_or_unusable_next_eligible_keeps_old_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    """Receipts written before the field existed render exactly as before."""
    _task(repo, "gated", "waiting")
    if bad is None:
        _write_receipt(repo)
    else:
        _write_receipt(repo, next_eligible=bad)

    output = _show(repo, monkeypatch, "gated")
    assert "5m ago: fail (shell, exit 1)" in output
    assert ", next" not in output


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("bad", ["9999-12-31T23:30:00-05:00", "9999-12-31T23:59:59-00:01"])
def test_utc_overflow_in_next_eligible_keeps_probe_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, cached: bool, bad: str
) -> None:
    from gptodo import probe_receipts

    _task(repo, "gated", "waiting")
    _write_receipt(repo, next_eligible=bad)
    if cached:
        # Seed the same version-2 index an earlier preview could have written.
        probe_receipts._latest_receipt(repo / "state" / "probe-history.jsonl", "gated")

    for _ in range(2):
        output = _show_once(repo, monkeypatch, "gated")
        assert "5m ago: fail (shell, exit 1)" in output
        assert ", next" not in output


def test_index_without_next_eligible_is_rebuilt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache written before the field was indexed must not hide it."""
    _task(repo, "gated", "waiting")
    when = datetime.now(timezone.utc) + timedelta(minutes=20)
    _write_receipt(repo, next_eligible=when.isoformat())
    assert ", next " in _show_once(repo, monkeypatch, "gated")

    (index,) = (Path(os.environ["XDG_CACHE_HOME"]) / "gptodo" / "probe-receipts").glob("*.json")
    cached = json.loads(index.read_text())
    cached["version"] = 1
    for entry in cached["latest"].values():
        entry.pop("next_eligible", None)
    index.write_text(json.dumps(cached))

    assert f"next {when:%H:%MZ}" in _show_once(repo, monkeypatch, "gated")
