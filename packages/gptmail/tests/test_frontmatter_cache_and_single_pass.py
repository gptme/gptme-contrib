"""Tests for single-pass pending partitioning and per-file frontmatter caching."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.transport import agent as agent_transport
from gptmail.transport.agent import (
    flush_frontmatter_cache,
    meta_of,
    write_inbox_metadata,
)


def _write_msg(path: Path, frontmatter: str, body: str = "hello\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}")
    return path


def test_meta_of_cache_roundtrips_types_and_invalidates_on_change(
    tmp_path: Path, monkeypatch
) -> None:
    cache_file = tmp_path / "cache.sqlite"
    monkeypatch.setenv("GPTMAIL_FRONTMATTER_CACHE", str(cache_file))
    agent_transport._CACHE_DIR_ROWS.clear()
    agent_transport._CACHE_PENDING_WRITES.clear()
    agent_transport._CACHE_LOADED_PATH = None

    msg = _write_msg(
        tmp_path / "inbox" / "20261224-000001-alice-hi.md",
        "from: alice\n"
        "to: bob\n"
        "subject: Hello\n"
        "timestamp: 2026-12-24T00:00:01Z\n"
        "day: 2026-12-24\n"
        "read: false\n",
    )

    first = meta_of(msg)
    assert first is not None
    assert isinstance(first["timestamp"], datetime)
    assert isinstance(first["day"], date) and not isinstance(first["day"], datetime)
    first["mutated"] = True  # must not leak into cache
    flush_frontmatter_cache()
    assert cache_file.exists()

    # Clear in-process cache to force SQLite reload and verify split_frontmatter is not called.
    agent_transport._CACHE_DIR_ROWS.clear()
    agent_transport._CACHE_LOADED_PATH = None
    with patch.object(
        agent_transport, "split_frontmatter", side_effect=AssertionError("should hit cache")
    ):
        second = meta_of(msg)
    assert second is not None
    assert "mutated" not in second
    assert second["timestamp"] == first["timestamp"]
    assert second["day"] == first["day"]

    # Atomic metadata update preserves mtime but changes inode -> must invalidate cache.
    updated = msg.read_text().replace("read: false", "read: true")
    write_inbox_metadata(msg, updated)
    third = meta_of(msg)
    assert third is not None
    assert third["read"] is True


def test_meta_of_caches_malformed_files_as_none(tmp_path: Path, monkeypatch) -> None:
    cache_file = tmp_path / "cache.sqlite"
    monkeypatch.setenv("GPTMAIL_FRONTMATTER_CACHE", str(cache_file))
    agent_transport._CACHE_DIR_ROWS.clear()
    agent_transport._CACHE_PENDING_WRITES.clear()
    agent_transport._CACHE_LOADED_PATH = None

    bad = tmp_path / "inbox" / "bad.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("---\nfrom: [unterminated\n---\nbody\n")

    assert meta_of(bad) is None
    flush_frontmatter_cache()

    agent_transport._CACHE_DIR_ROWS.clear()
    agent_transport._CACHE_LOADED_PATH = None
    with patch.object(
        agent_transport, "split_frontmatter", side_effect=AssertionError("should hit cache")
    ):
        assert meta_of(bad) is None


def test_pending_and_answers_byte_identical_and_single_pass(tmp_path: Path, monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_ts = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    inbox = tmp_path / "messages" / "inbox"
    outbox = tmp_path / "messages" / "outbox"
    inbox.mkdir(parents=True)
    outbox.mkdir(parents=True)

    # 1. Fresh unreplied
    _write_msg(
        inbox / "20261224-000001-alice-fresh.md",
        f"from: alice\nto: bob\nsubject: Fresh ask\ntimestamp: {recent_ts}\n",
    )
    # 2. Replied
    _write_msg(
        inbox / "20261224-000002-alice-replied.md",
        f"from: alice\nto: bob\nsubject: Replied ask\ntimestamp: {recent_ts}\nreplied: true\n",
    )
    # 3. Stale unreplied
    _write_msg(
        inbox / "20261101-000003-alice-stale.md",
        f"from: alice\nto: bob\nsubject: Stale ask\ntimestamp: {stale_ts}\n",
    )
    # 4. reply_expected: false
    _write_msg(
        inbox / "20261224-000004-alice-fyi.md",
        f"from: alice\nto: bob\nsubject: FYI\ntimestamp: {recent_ts}\nreply_expected: false\n",
    )
    # 5. Malformed
    (inbox / "20261224-000005-alice-bad.md").write_text("---\nfrom: [broken\n---\n")
    # 6. Outbound + unread answer
    _write_msg(
        outbox / "20261224-000000-bob-ping.md",
        f"from: bob\nto: alice\nsubject: Ping\nmessage_id: msg-ping-1\ntimestamp: {recent_ts}\n",
    )
    _write_msg(
        inbox / "20261224-000006-alice-answer.md",
        f'from: alice\nto: bob\nsubject: "Re: Ping"\nin_reply_to: msg-ping-1\ntimestamp: {recent_ts}\nreply_expected: false\n',
    )

    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(agent_cli, "_self_name", lambda: "bob")
    monkeypatch.setattr(agent_cli, "_load_agents", lambda warn_missing=False: {})
    monkeypatch.setattr(agent_cli, "_reply_window_days", lambda: 7)

    runner = CliRunner()

    # Uncached baseline + single-pass call count check (7 files total -> 7 meta_of calls, not 21)
    monkeypatch.setenv("GPTMAIL_FRONTMATTER_CACHE", "0")
    calls = 0
    real_meta_of = agent_cli.meta_of

    def counting_meta_of(path: Path) -> dict | None:
        nonlocal calls
        calls += 1
        return real_meta_of(path)

    with patch.object(agent_cli, "meta_of", side_effect=counting_meta_of):
        uncached_pending = runner.invoke(agent_cli.agent, ["pending"])
    assert uncached_pending.exit_code == 0
    assert calls == 7, f"expected 1 pass (7 files), got {calls} meta_of calls"

    uncached_answers = runner.invoke(agent_cli.agent, ["answers", "--json"])
    assert uncached_answers.exit_code == 0

    # Cached run (cold then warm) must be byte-identical to uncached
    cache_file = tmp_path / "fm-cache.sqlite"
    monkeypatch.setenv("GPTMAIL_FRONTMATTER_CACHE", str(cache_file))
    agent_transport._CACHE_DIR_ROWS.clear()
    agent_transport._CACHE_PENDING_WRITES.clear()
    agent_transport._CACHE_LOADED_PATH = None

    cold_pending = runner.invoke(agent_cli.agent, ["pending"])
    cold_answers = runner.invoke(agent_cli.agent, ["answers", "--json"])
    flush_frontmatter_cache()

    agent_transport._CACHE_DIR_ROWS.clear()
    agent_transport._CACHE_LOADED_PATH = None
    warm_pending = runner.invoke(agent_cli.agent, ["pending"])
    warm_answers = runner.invoke(agent_cli.agent, ["answers", "--json"])

    assert cold_pending.output == uncached_pending.output
    assert warm_pending.output == uncached_pending.output
    assert cold_answers.output == uncached_answers.output
    assert warm_answers.output == uncached_answers.output
    assert "Fresh ask" in warm_pending.output
    assert "1 unreplied message(s) older than the reply window" in warm_pending.output
    assert "Re: Ping" in warm_answers.output
