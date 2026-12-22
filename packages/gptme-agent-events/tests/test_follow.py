"""The follower discovers trajectories, tails them, and survives rewrites."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest
from gptme_agent_events import Follower
from gptme_agent_events.event import normalize_ts
from gptme_agent_events.follow import _iso, claude_code_source, codex_source, gptme_source


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def cc_line(call_id: str, name: str = "Read", ts: str = "2026-11-12T10:00:00.000Z") -> str:
    rec = {
        "type": "assistant",
        "sessionId": "sess-1",
        "timestamp": ts,
        "message": {"id": call_id, "content": [{"type": "tool_use", "id": call_id, "name": name}]},
    }
    return json.dumps(rec) + "\n"


def touch(path: Path, clock: Clock) -> None:
    os.utime(path, (clock.t, clock.t))


def make(tmp_path: Path, clock: Clock, **kw) -> Follower:
    return Follower(
        [claude_code_source(tmp_path / "projects")],
        agent="bob",
        rescan_interval=0,
        full_scan_interval=60,
        clock=clock,
        **kw,
    )


def test_sources_expand_tilde_in_env_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~/.claude-work")
    monkeypatch.setenv("GPTME_LOGS_HOME", "~/logs/gptme")
    monkeypatch.setenv("CODEX_HOME", "~/.codex-work")
    assert claude_code_source().root == tmp_path / ".claude-work" / "projects"
    assert gptme_source().root == tmp_path / "logs" / "gptme"
    assert codex_source().root == tmp_path / ".codex-work" / "sessions"


def test_sources_unresolvable_tilde_falls_back(tmp_path, monkeypatch):
    from gptme_agent_events.follow import default_sources

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~/.claude-work")
    monkeypatch.setenv("GPTME_LOGS_HOME", "~/logs/gptme")
    monkeypatch.setenv("CODEX_HOME", "~nosuchuser_gptme_test/.codex")

    sources = {s.harness: s for s in default_sources()}
    assert sources["claude-code"].root == tmp_path / ".claude-work" / "projects"
    assert sources["gptme"].root == tmp_path / "logs" / "gptme"
    assert sources["codex"].root == Path("~nosuchuser_gptme_test/.codex/sessions")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~nosuchuser_gptme_test/.claude")
    monkeypatch.setenv("GPTME_LOGS_HOME", "~nosuchuser_gptme_test/logs")
    assert claude_code_source().root == Path("~nosuchuser_gptme_test/.claude/projects")
    assert gptme_source().root == Path("~nosuchuser_gptme_test/logs")


def test_existing_files_followed_from_end(tmp_path):
    clock = Clock()
    proj = tmp_path / "projects" / "-home-bob"
    proj.mkdir(parents=True)
    t = proj / "sess-1.jsonl"
    t.write_text(cc_line("old"))
    touch(t, clock)
    f = make(tmp_path, clock)
    assert f.poll() == []  # history is not replayed
    with t.open("a") as fh:
        fh.write(cc_line("new"))
    touch(t, clock)
    events = f.poll()
    assert [(e.kind, e.agent, e.session) for e in events] == [("tool", "bob", "sess-1")]


def test_from_start_replays_recent_files(tmp_path):
    clock = Clock()
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    t = proj / "s.jsonl"
    t.write_text(cc_line("a") + cc_line("b"))
    touch(t, clock)
    assert len(make(tmp_path, clock, from_start=True).poll()) == 2


def test_new_file_announces_session_start(tmp_path):
    clock = Clock()
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    f = make(tmp_path, clock)
    assert f.poll() == []
    t = proj / "sess-1.jsonl"
    t.write_text(cc_line("a"))
    touch(t, clock)
    assert [e.kind for e in f.poll()] == ["session_start", "tool"]
    assert f.poll() == []


def test_subagent_files_do_not_start_sessions(tmp_path):
    clock = Clock()
    sub = tmp_path / "projects" / "p" / "sess-1" / "subagents"
    sub.mkdir(parents=True)
    f = make(tmp_path, clock)
    f.poll()
    t = sub / "agent-1.jsonl"
    t.write_text(cc_line("a"))
    touch(t, clock)
    events = f.poll()
    assert [e.kind for e in events] == ["tool"]
    assert events[0].subagent


def test_partial_lines_wait_for_newline(tmp_path):
    clock = Clock()
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    t = proj / "s.jsonl"
    t.write_text("")
    touch(t, clock)
    f = make(tmp_path, clock)
    f.poll()
    line = cc_line("a")
    with t.open("a") as fh:
        fh.write(line[:20])
    assert f.poll() == []
    with t.open("a") as fh:
        fh.write(line[20:])
    assert [e.kind for e in f.poll()] == ["tool"]


def test_rewritten_file_reports_only_newer_events(tmp_path):
    clock = Clock()
    root = tmp_path / "logs"
    convo = root / "2026-11-12-convo"
    convo.mkdir(parents=True)
    log = convo / "conversation.jsonl"

    def msg(text: str, ts: str) -> str:
        return json.dumps({"role": "assistant", "content": text, "timestamp": ts}) + "\n"

    log.write_text("")
    touch(log, clock)
    f = Follower([gptme_source(root)], rescan_interval=0, clock=clock)
    f.poll()
    with log.open("a") as fh:
        fh.write(msg("one", "2026-11-12T11:00:01"))
    assert [e.ts for e in f.poll()] == [normalize_ts("2026-11-12T11:00:01")]
    # gptme replaces the file through a temp file: new inode, same prefix.
    tmp = convo / "tmp"
    tmp.write_text(msg("one", "2026-11-12T11:00:01") + msg("two", "2026-11-12T11:00:02"))
    tmp.replace(log)
    touch(log, clock)
    assert [e.ts for e in f.poll()] == [normalize_ts("2026-11-12T11:00:02")]


def test_rewrite_before_first_event_does_not_replay_tailed_history(tmp_path):
    """#2742: a file tailed from its end has reported nothing, so a rewrite
    before its first new event used to replay the whole history."""
    clock = Clock()
    root = tmp_path / "logs"
    convo = root / "2026-11-12-convo"
    convo.mkdir(parents=True)
    log = convo / "conversation.jsonl"

    def msg(text: str, ts: str) -> str:
        return json.dumps({"role": "assistant", "content": text, "timestamp": ts}) + "\n"

    history = msg("old one", _iso(clock.t - 600)) + msg("old two", _iso(clock.t - 300))
    log.write_text(history)
    touch(log, clock)
    f = Follower([gptme_source(root)], rescan_interval=0, clock=clock)
    assert f.poll() == []  # history is not replayed at startup
    clock.t += 60
    new_ts = _iso(clock.t - 30)  # written after the follower started
    tmp = convo / "tmp"
    tmp.write_text(history + msg("new", new_ts))
    tmp.replace(log)
    touch(log, clock)
    assert [e.ts for e in f.poll()] == [normalize_ts(new_ts)]


def test_idle_files_skipped_until_active_again(tmp_path):
    clock = Clock()
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    t = proj / "s.jsonl"
    t.write_text("")
    os.utime(t, (clock.t - 10_000, clock.t - 10_000))
    f = make(tmp_path, clock, active_window=600)
    f.poll()
    with t.open("a") as fh:
        fh.write(cc_line("resumed"))
    touch(t, clock)  # a resumed session: mtime is fresh again
    assert f.poll() == []  # idle files are only re-checked by the full sweep
    clock.t += 61
    touch(t, clock)
    assert [e.kind for e in f.poll()] == ["tool"]


def test_missing_roots_are_fine(tmp_path):
    f = Follower([claude_code_source(tmp_path / "nope")], rescan_interval=0, clock=Clock())
    assert f.poll() == []


NOW = 1_794_484_800.0  # 2026-11-12T12:00:00Z


def test_history_moved_into_place_is_not_replayed(tmp_path):
    """A conversation copied in after startup must not chime for old commits."""
    clock = Clock()
    clock.t = NOW
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    f = make(tmp_path, clock)
    f.poll()
    t = proj / "copied.jsonl"
    t.write_text(cc_line("old", ts="2026-11-10T09:00:00.000Z"))
    touch(t, clock)
    assert f.poll() == []  # old history: no events, no session_start
    with t.open("a") as fh:
        fh.write(cc_line("new", ts="2026-11-12T12:00:01.000Z"))
    touch(t, clock)
    assert [e.kind for e in f.poll()] == ["session_start", "tool"]


def test_quick_scan_skips_cold_dirs_but_finds_new_ones(tmp_path):
    clock = Clock()
    clock.t = NOW
    root = tmp_path / "projects"
    cold, warm = root / "cold", root / "warm"
    cold.mkdir(parents=True)
    warm.mkdir()
    (cold / "old.jsonl").write_text("")
    os.utime(cold, (NOW - 3 * 86400, NOW - 3 * 86400))
    f = make(tmp_path, clock)
    f.poll()
    assert os.fspath(cold) not in f._warm_str and os.fspath(warm) in f._warm_str
    # A new file in a cold dir waits for the full sweep...
    (cold / "s1.jsonl").write_text(cc_line("a", ts="2026-11-12T12:00:01.000Z"))
    os.utime(cold, (NOW - 3 * 86400, NOW - 3 * 86400))
    assert f.poll() == []
    # ...but a brand-new project dir is seen by the next quick scan.
    fresh = root / "fresh"
    fresh.mkdir()
    (fresh / "s2.jsonl").write_text(cc_line("b", ts="2026-11-12T12:00:02.000Z"))
    assert [e.kind for e in f.poll()] == ["session_start", "tool"]
    clock.t += 61
    assert [e.session for e in f.poll() if e.kind == "tool"] == ["sess-1"]


def listed_dirs(f: Follower) -> set[Path]:
    return {Path(directory) for directory, _ in f._listed_mtime_str}


def child_dirs(f: Follower) -> set[Path]:
    return {Path(directory) for directory, _ in f._children}


def children(f: Follower, directory: Path) -> set[str]:
    """Union of matching subdirectory names over every trie node that listed it."""
    d = os.fspath(directory)
    return set().union(*(names for (dir_str, _), names in f._children.items() if dir_str == d))


def test_quick_scan_finds_new_session_subagent(tmp_path):
    """#2847: the project dir is listed as a leaf for transcripts and as a
    parent for session dirs; the leaf listing must not hide a new session dir
    from the subagent pattern until the next full sweep."""
    clock = Clock()
    clock.t = NOW
    proj = tmp_path / "projects" / "-home-bob"
    proj.mkdir(parents=True)
    touch(proj, clock)  # explicit dir mtimes: real ones can share a coarse timer tick
    f = Follower(
        [claude_code_source(tmp_path / "projects")],
        rescan_interval=5,
        full_scan_interval=300,
        clock=clock,
    )
    assert f.poll() == []

    clock.t = NOW + 10
    (proj / "parent.jsonl").write_text(cc_line("m1", ts=_iso(clock.t)))
    sub = proj / "parent" / "subagents"
    sub.mkdir(parents=True)
    agent = sub / "agent-a.jsonl"
    agent.write_text(cc_line("s1", ts=_iso(clock.t)))
    touch(proj, clock)
    events = f.poll()  # quick scan
    assert [(e.kind, e.subagent) for e in events] == [
        ("session_start", False),
        ("tool", False),
        ("tool", True),
    ]

    clock.t = NOW + 20
    with agent.open("a") as fh:
        fh.write(cc_line("s2", ts=_iso(clock.t)))
    assert [(e.kind, e.subagent) for e in f.poll()] == [("tool", True)]


def test_quick_scan_finds_new_nested_gptme_log_home(tmp_path):
    """#2847, gptme flavour: ``*/conversation.jsonl`` lists a log dir as a leaf,
    ``*/*/conversation.jsonl`` needs the nested conversation dirs inside it."""
    clock = Clock()
    clock.t = NOW
    root = tmp_path / "logs"
    home = root / "agent-home"
    home.mkdir(parents=True)
    touch(home, clock)  # explicit dir mtimes: real ones can share a coarse timer tick
    f = Follower([gptme_source(root)], rescan_interval=5, full_scan_interval=300, clock=clock)
    assert f.poll() == []

    clock.t = NOW + 10
    convo = home / "2026-11-12-convo"
    convo.mkdir()
    msg = {"role": "assistant", "content": "hi", "timestamp": _iso(clock.t)}
    (convo / "conversation.jsonl").write_text(json.dumps(msg) + "\n")
    touch(home, clock)
    assert [e.kind for e in f.poll()] == ["session_start", "turn_end"]


def test_directory_state_is_bounded(tmp_path):
    """Only matching subdirectory names are kept, and deleted directories are forgotten."""
    clock = Clock()
    clock.t = NOW
    root = tmp_path / "projects"
    proj, gone = root / "proj", root / "gone"
    (proj / "sess" / "subagents").mkdir(parents=True)
    gone.mkdir()
    for i in range(50):
        (proj / f"s{i}.jsonl").write_text("")
    (gone / "old.jsonl").write_text("")
    f = make(tmp_path, clock)
    f.poll()
    # filenames in a leaf listing are never compared against, so aren't stored
    assert children(f, root) == {"proj", "gone"}
    assert children(f, proj) == {"sess"}
    assert all(len(names) <= 2 for names in f._children.values())
    assert gone in listed_dirs(f)
    shutil.rmtree(gone)
    clock.t += 61  # next poll runs a full scan
    f.poll()
    assert children(f, root) == {"proj"}
    assert (
        gone not in listed_dirs(f)
        and gone not in child_dirs(f)
        and os.fspath(gone) not in f._warm_str
    )
    assert proj in listed_dirs(f)


def test_full_scan_keeps_first_events_in_a_cold_project(tmp_path):
    clock = Clock()
    clock.t = NOW
    cold = tmp_path / "projects" / "cold"
    cold.mkdir(parents=True)
    os.utime(cold, (NOW - 3 * 86400, NOW - 3 * 86400))
    follower = Follower([claude_code_source(cold.parent)], clock=clock)
    assert follower.poll() == []

    clock.t = NOW + 10
    trajectory = cold / "new.jsonl"
    trajectory.write_text(
        cc_line("stale", ts="2026-11-12T11:59:59.000Z")
        + cc_line("early", ts="2026-11-12T12:00:10.000Z")
    )
    touch(trajectory, clock)
    assert follower.poll() == []  # cold directory is pruned

    clock.t = NOW + 250
    with trajectory.open("a") as stream:
        stream.write(cc_line("late", ts="2026-11-12T12:04:10.000Z"))
    touch(trajectory, clock)
    assert follower.poll() == []

    clock.t = NOW + 300
    events = follower.poll()
    assert [event.kind for event in events] == ["session_start", "tool", "tool"]
    assert [event.ts for event in events] == [
        normalize_ts("2026-11-12T12:00:10.000Z"),
        normalize_ts("2026-11-12T12:00:10.000Z"),
        normalize_ts("2026-11-12T12:04:10.000Z"),
    ]
    assert follower.poll() == []


def test_idle_files_are_retired_and_vanished_ones_forgotten(tmp_path):
    clock = Clock()
    clock.t = NOW
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    t = proj / "s.jsonl"
    t.write_text("")
    touch(t, clock)
    f = make(tmp_path, clock)
    f.poll()
    assert t in f._files
    clock.t += 601
    f.poll()
    assert t not in f._files and t in f._cold
    t.unlink()
    clock.t += 61
    f.poll()
    assert t not in f._cold


PR_URL = "https://github.com/o/r/pull/7"


def cc_call(call_id: str, command: str, ts: float) -> str:
    rec = json.loads(cc_line(call_id, name="Bash", ts=_iso(ts)))
    rec["message"]["content"][0]["input"] = {"command": command}
    return json.dumps(rec) + "\n"


def cc_result(call_id: str, text: str, ts: float) -> str:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": text}
    rec = {
        "type": "user",
        "sessionId": "sess-1",
        "timestamp": _iso(ts),
        "message": {"content": [block]},
    }
    return json.dumps(rec) + "\n"


def retired_with_open_call(tmp_path, clock):
    """A followed session that goes idle while `gh pr create` is still running."""
    t = tmp_path / "projects" / "p" / "sess-1.jsonl"
    t.parent.mkdir(parents=True)
    t.write_text("")
    touch(t, clock)
    f = make(tmp_path, clock)
    f.poll()
    with t.open("a") as fh:
        fh.write(cc_call("c1", "make test && gh pr create --fill", clock.t))
    touch(t, clock)
    assert [e.kind for e in f.poll()] == ["tool"]
    clock.t += f.active_window + 1
    assert f.poll() == []
    assert t not in f._files
    return f, t


def poll_after_result(f, t, clock, text=None):
    with t.open("a") as fh:
        fh.write(text or cc_result("c1", PR_URL, clock.t))
    touch(t, clock)
    events = []
    for _ in range(3):
        clock.t += 61
        events += f.poll()
    return [e.kind for e in events]


def test_result_of_call_longer_than_active_window_is_paired(tmp_path):
    clock = Clock()
    f, t = retired_with_open_call(tmp_path, clock)
    assert poll_after_result(f, t, clock) == ["pr_open"]
    assert f._cold_extractors == {}


def test_open_call_survives_a_second_retirement(tmp_path):
    clock = Clock()
    f, t = retired_with_open_call(tmp_path, clock)
    other = cc_call("c2", "ls", clock.t) + cc_result("c2", "x", clock.t)
    assert poll_after_result(f, t, clock, other) == ["tool"]
    clock.t += f.active_window + 1
    assert f.poll() == []
    assert poll_after_result(f, t, clock) == ["pr_open"]


def test_replaced_idle_file_does_not_reuse_the_old_extractor(tmp_path):
    clock = Clock()
    f, t = retired_with_open_call(tmp_path, clock)
    tmp = t.with_suffix(".tmp")
    tmp.write_text(cc_result("c1", PR_URL, clock.t))
    tmp.replace(t)
    touch(t, clock)
    clock.t += 61
    assert f.poll() == []  # the rewritten log no longer holds the call


def test_open_call_is_forgotten_after_the_warm_horizon(tmp_path):
    clock = Clock()
    f, t = retired_with_open_call(tmp_path, clock)
    assert t in f._cold_extractors
    clock.t += f.warm_horizon
    f.poll()
    assert t not in f._cold_extractors


def test_deleted_idle_file_drops_its_extractor(tmp_path):
    clock = Clock()
    f, t = retired_with_open_call(tmp_path, clock)
    t.unlink()
    clock.t += 61
    f.poll()
    assert f._cold_extractors == {}


def test_idle_file_without_open_calls_keeps_no_extractor(tmp_path):
    clock = Clock()
    f, t = retired_with_open_call(tmp_path, clock)
    assert poll_after_result(f, t, clock) == ["pr_open"]
    clock.t += f.active_window + 1
    f.poll()
    assert t in f._cold and f._cold_extractors == {}


def codex_call(call_id: str, ts: float) -> dict:
    payload = {"type": "function_call", "name": "exec_command", "call_id": call_id}
    payload["arguments"] = json.dumps({"cmd": "ls"})
    return {"type": "response_item", "timestamp": _iso(ts), "payload": payload}


def codex_rollout_gone_idle(tmp_path, clock):
    """A Codex rollout that states its id and cwd, then idles with no call open."""
    day = tmp_path / "sessions" / "2026" / "12" / "07"
    day.mkdir(parents=True)
    t = day / "rollout-2026-12-07T10-00-00-0199aaaa-bbbb.jsonl"
    t.write_text("")
    touch(t, clock)
    f = Follower(
        [codex_source(tmp_path / "sessions")], rescan_interval=0, full_scan_interval=60, clock=clock
    )
    f.poll()
    recs = [
        {"type": "session_meta", "timestamp": _iso(clock.t), "payload": {"id": "real-id"}},
        {"type": "turn_context", "timestamp": _iso(clock.t), "payload": {"cwd": str(tmp_path)}},
        codex_call("c1", clock.t),
        {
            "type": "response_item",
            "timestamp": _iso(clock.t),
            "payload": {"type": "function_call_output", "call_id": "c1", "output": "{}"},
        },
    ]
    t.write_text("".join(json.dumps(r) + "\n" for r in recs))
    touch(t, clock)
    events = f.poll()
    assert [(e.kind, e.session, e.detail.get("cwd")) for e in events] == [
        ("tool", "real-id", str(tmp_path))
    ]
    clock.t += f.active_window + 1
    assert f.poll() == []
    assert t in f._cold and f._cold_extractors == {}
    return f, t


def test_resumed_idle_codex_rollout_keeps_session_and_cwd(tmp_path):
    clock = Clock()
    f, t = codex_rollout_gone_idle(tmp_path, clock)
    clock.t += 300
    with t.open("a") as fh:
        fh.write(json.dumps(codex_call("c2", clock.t)) + "\n")
    touch(t, clock)
    events = []
    for _ in range(3):
        clock.t += 61
        events += f.poll()
    # Codex writes session_meta only at the top: a fresh extractor would report
    # the filename stem and no cwd until the next turn_context.
    assert [(e.kind, e.session, e.detail.get("cwd")) for e in events] == [
        ("tool", "real-id", str(tmp_path))
    ]


@pytest.mark.parametrize("read_fails_once", [False, True])
@pytest.mark.parametrize("age", [0, 1000], ids=["active-at-startup", "idle-at-startup"])
def test_codex_rollout_from_before_startup_keeps_session_and_cwd(
    tmp_path, monkeypatch, age, read_fails_once
):
    """The follower starts at the end of the file, past the only session_meta."""
    clock = Clock()
    day = tmp_path / "sessions" / "2026" / "12" / "07"
    day.mkdir(parents=True)
    t = day / "rollout-2026-12-07T10-00-00-0199aaaa-bbbb.jsonl"
    old = clock.t - age
    recs = [
        {"type": "session_meta", "timestamp": _iso(old), "payload": {"id": "real-id"}},
        {"type": "turn_context", "timestamp": _iso(old), "payload": {"cwd": "/first"}},
        codex_call("old", old),
        {"type": "turn_context", "timestamp": _iso(old), "payload": {"cwd": str(tmp_path)}},
    ]
    t.write_text("".join(json.dumps(r) + "\n" for r in recs) + '"session_meta" not json\n')
    os.utime(t, (old, old))
    f = Follower(
        [codex_source(tmp_path / "sessions")], rescan_interval=0, full_scan_interval=60, clock=clock
    )
    assert f.poll() == []
    clock.t += 61
    with t.open("a") as fh:
        fh.write(json.dumps(codex_call("new", clock.t)) + "\n")
    touch(t, clock)
    if read_fails_once:
        with monkeypatch.context() as m:
            m.setattr("builtins.open", Mock(side_effect=OSError("too many open files")))
            assert f.poll() == []
    # Only the new call is reported, under the identity from the skipped part.
    assert [(e.kind, e.session, e.detail.get("cwd")) for e in f.poll()] == [
        ("tool", "real-id", str(tmp_path))
    ]


def test_deleted_idle_file_drops_its_identity(tmp_path):
    clock = Clock()
    f, t = codex_rollout_gone_idle(tmp_path, clock)
    assert t in f._cold_identity
    t.unlink()
    clock.t += 61
    f.poll()
    assert f._cold_identity == {}


def test_warm_by_parent_index_stays_in_sync_and_cold_dirs_pruned_from_caches(tmp_path):
    """Cold directories are not retained in _listed_mtime_str or _children, and
    _warm_by_parent mirrors _warm_str across add, cool-down, and deletion."""
    clock = Clock()
    clock.t = NOW
    root = tmp_path / "projects"
    warm_dir = root / "warm"
    cold_dir = root / "cold"
    warm_dir.mkdir(parents=True)
    cold_dir.mkdir(parents=True)
    (warm_dir / "w.jsonl").write_text("")
    (cold_dir / "c.jsonl").write_text("")
    touch(warm_dir, clock)
    os.utime(cold_dir, (NOW - 3 * 86400, NOW - 3 * 86400))
    os.utime(cold_dir / "c.jsonl", (NOW - 3 * 86400, NOW - 3 * 86400))

    f = make(tmp_path, clock)
    f.poll()
    assert os.fspath(warm_dir) in f._warm_str and os.fspath(cold_dir) not in f._warm_str
    assert f._warm_by_parent[os.fspath(root)] == {os.fspath(warm_dir)}
    assert cold_dir not in listed_dirs(f)
    assert cold_dir not in child_dirs(f)
    assert (cold_dir / "c.jsonl") in f._cold

    shutil.rmtree(warm_dir)
    clock.t += 61
    f.poll()
    assert os.fspath(warm_dir) not in f._warm_str
    assert os.fspath(root) not in f._warm_by_parent


def test_cli_tail_accepts_full_scan_interval(tmp_path):
    from click.testing import CliRunner
    from gptme_agent_events.cli import main

    proj = tmp_path / "projects"
    proj.mkdir()
    res = CliRunner().invoke(
        main,
        [
            "tail",
            "--once",
            "--no-git",
            "--harness",
            "claude-code",
            "--root",
            f"claude-code={proj}",
            "--full-scan-interval",
            "1800",
        ],
    )
    assert res.exit_code == 0, res.output


def test_relative_root_retire_and_resume(tmp_path, monkeypatch):
    """Relative roots like ``Path('.')`` must normalize consistently across
    ``_files_by_str``, retirement, and full-sweep resumption."""
    clock = Clock()
    clock.t = NOW
    convo = tmp_path / "2026-12-10-convo"
    convo.mkdir()
    log = convo / "conversation.jsonl"
    log.write_text("")
    touch(log, clock)

    monkeypatch.chdir(tmp_path)
    f = Follower(
        [gptme_source(Path("."))],
        active_window=600,
        rescan_interval=5,
        full_scan_interval=60,
        clock=clock,
    )
    assert f.poll() == []
    assert len(f._files) == 1

    # Retire the conversation after active_window elapses.
    clock.t += 601
    assert f.poll() == []
    assert not f._files
    assert not f._files_by_str

    # Append a new assistant message and run a full sweep.
    clock.t += 61
    msg = {"role": "assistant", "content": "resumed", "timestamp": _iso(clock.t)}
    with log.open("a") as fh:
        fh.write(json.dumps(msg) + "\n")
    touch(log, clock)
    assert [e.kind for e in f.poll()] == ["turn_end"]


def test_two_patterns_reaching_one_dir_do_not_rewarm_unchanged_subdirs(tmp_path):
    """gptme/gptme-contrib#2972 (#2842): a literal and a wildcard pattern both
    reach ``proj``, and each filters its listing to different subdirectories.
    The cached child names must be kept per pattern, or the second listing
    overwrites the first and a later quick re-list of ``proj`` re-warms a cold
    subdirectory that never changed."""
    from gptme_agent_events.follow import Source

    clock = Clock()
    clock.t = NOW
    root = tmp_path / "root"
    proj = root / "proj"
    old = NOW - 3 * 86400
    for sub in ("a", "b"):
        (proj / sub).mkdir(parents=True)
        (proj / sub / "x.jsonl").write_text("")
        os.utime(proj / sub / "x.jsonl", (old, old))
        os.utime(proj / sub, (old, old))
    touch(proj, clock)
    f = Follower(
        [Source("gptme", root, ("proj/a/*.jsonl", "*/b/*.jsonl"))],
        rescan_interval=0,
        full_scan_interval=60,
        clock=clock,
    )
    f.poll()
    assert os.fspath(proj) in f._warm_str
    assert os.fspath(proj / "a") not in f._warm_str and os.fspath(proj / "b") not in f._warm_str

    # proj changes for an unrelated reason; the quick scan re-lists it under
    # both patterns, but neither cold subdirectory appeared or changed.
    (proj / "unrelated.txt").write_text("")
    clock.t += 10
    touch(proj, clock)
    f.poll()
    assert os.fspath(proj / "a") not in f._warm_str and os.fspath(proj / "b") not in f._warm_str


@pytest.mark.parametrize(
    "link",
    [
        "p/loop",  # where subdirectories are expected: is_dir() raises
        "p/sess/subagents/loop.jsonl",  # a files-only directory: is_file() raises
    ],
)
def test_symlink_loop_is_skipped(tmp_path, link):
    clock = Clock()
    loop = tmp_path / "projects" / link
    loop.parent.mkdir(parents=True)
    loop.symlink_to(loop.name)
    healthy = loop.parent / "s.jsonl"
    healthy.write_text(cc_line("a"))
    touch(healthy, clock)

    events = make(tmp_path, clock, from_start=True).poll()

    assert [e.kind for e in events] == ["tool"]
