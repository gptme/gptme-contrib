"""`sound` and `tail` survive bad volume factors, player failures and closed pipes (gptme/gptme-contrib#2546)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

from gptme_agent_events.cli import main
from gptme_agent_events.sound import DEFAULT_SOUNDS


def _sounds_dir(tmp_path: Path) -> Path:
    d = tmp_path / "media"
    d.mkdir()
    for name in set(DEFAULT_SOUNDS.values()):
        (d / f"{name}.wav").write_bytes(b"RIFF")
    return d


def _event_line(kind: str = "turn_end", agent: str = "bob") -> str:
    return (
        json.dumps(
            {
                "kind": kind,
                "ts": "2026-11-24T10:00:00.000+00:00",
                "agent": agent,
                "harness": "claude-code",
                "session": "sess1234",
            }
        )
        + "\n"
    )


class _FakeProc:
    def poll(self):
        return 0


# --------------------------------------------------------------------------
# R3-2: --agent-volume accepts nan/inf/negative/>1, nan/inf crash the sink
# --------------------------------------------------------------------------


def test_r3_2_non_finite_agent_volume_does_not_crash_sound_loop(tmp_path, monkeypatch):
    media = _sounds_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/ffplay" if cmd == "ffplay" else None)
    monkeypatch.setattr(
        "gptme_agent_events.sound.SoundPlayer._popen", staticmethod(lambda cmd: _FakeProc())
    )
    result = CliRunner().invoke(
        main,
        ["sound", "--sounds-dir", str(media), "--agent-volume", "bob=nan", "-q"],
        input=_event_line(agent="bob") + _event_line(agent="alice"),
    )
    # Either reject the option up front (usage error, exit 2) or process the
    # stream successfully. An unrelated captured exception is also a failure.
    assert result.exit_code in (0, 2), repr(result.exception)


def test_r3_2b_agent_volume_cannot_exceed_volume_ceiling(tmp_path, monkeypatch):
    media = _sounds_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/afplay" if cmd == "afplay" else None)
    spawned: list[list[str]] = []

    def fake_popen(cmd):
        spawned.append(cmd)
        return _FakeProc()

    monkeypatch.setattr("gptme_agent_events.sound.SoundPlayer._popen", staticmethod(fake_popen))
    result = CliRunner().invoke(
        main,
        ["sound", "--sounds-dir", str(media), "--volume", "0.5", "--agent-volume", "bob=-3", "-q"],
        input=_event_line(agent="bob"),
    )
    if result.exit_code == 2:  # rejected as a usage error: fixed
        return
    # A crash before the sink runs also leaves `spawned` empty, so an
    # `all()` over it would pass vacuously. Require a successful run first.
    assert result.exit_code == 0, f"sound run failed: {result.output!r}"
    assert spawned, "no player invocation: cannot verify the volume ceiling"
    played = [float(cmd[2]) for cmd in spawned]
    assert all(0.0 <= v <= 1.0 for v in played), f"player volumes out of [0,1]: {spawned}"


# --------------------------------------------------------------------------
# R3-3: a player spawn failure (OSError) kills the whole sound loop
# --------------------------------------------------------------------------


def test_r3_3_player_spawn_oserror_does_not_kill_sound_loop(tmp_path, monkeypatch):
    media = _sounds_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/paplay" if cmd == "paplay" else None)

    def failing_popen(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr("gptme_agent_events.sound.subprocess.Popen", failing_popen)
    result = CliRunner().invoke(
        main,
        ["sound", "--sounds-dir", str(media)],
        input=_event_line("turn_end") + _event_line("commit"),
    )
    assert result.exception is None, f"sound loop died: {result.exception!r}"
    assert len(result.output.splitlines()) == 2, result.output


# --------------------------------------------------------------------------
# R3-4: tail exits 120 with a BrokenPipeError message when the consumer leaves
# --------------------------------------------------------------------------


def test_r3_4_tail_exits_cleanly_when_consumer_closes_pipe(tmp_path):
    claude_dir = tmp_path / "claude"
    proj = claude_dir / "projects" / "p"
    proj.mkdir(parents=True)
    rows = [
        {
            "type": "assistant",
            "sessionId": "s",
            "timestamp": "2026-11-24T10:00:00.000Z",
            "message": {
                "id": f"m{i}",
                "content": [{"type": "tool_use", "id": f"c{i}", "name": "Read", "input": {}}],
            },
        }
        for i in range(2000)
    ]
    (proj / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(claude_dir)}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gptme_agent_events.cli",
            "tail",
            "--harness",
            "claude-code",
            "--from-start",
            "--once",
            "--no-git",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdout is not None and proc.stderr is not None
    proc.stdout.read(10)
    proc.stdout.close()  # the consumer (e.g. `sound` over ssh, or `head`) goes away
    err = proc.stderr.read().decode()
    code = proc.wait(timeout=60)
    # The code explicitly catches BrokenPipeError to exit quietly, but the
    # interpreter's final stdout flush still raises.
    assert (code, "BrokenPipeError" in err) == (0, False), (code, err)
