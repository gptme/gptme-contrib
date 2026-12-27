"""Hermetic collector tests for check-claude-usage.sh.

The collector samples a tmux /usage pane, accumulates frames, and stops
once it has seen enough window labels. These tests fake tmux (and sleep)
so they exercise that loop without launching Claude Code.

They pin three production failure modes on CC 2.1.318+ weekly-only panes:

1. ``echo "$ACCUM" | grep`` on a large capture SIGPIPEs under ``pipefail``
   (Alice's broken-pipe report).
2. Requiring two of {session, weekly-all, weekly-sonnet} never completes on
   a weekly-only pane, so the loop exhausts all 12 tab cycles.
3. Optional ``Current week (<model>)`` labels (Fable, Sonnet) must not be
   confused with the all-models weekly window, and must not force extra
   cycles once weekly-all is captured.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check-claude-usage.sh"
FIXTURE = REPO / "tests" / "fixtures" / "cc-usage" / "usage-pane-2.1.319.pane"

WEEKLY_ONLY_PANE = textwrap.dedent(
    """\
    shortcuts
    Esc to cancel
    d to day
    w to week

    Session

    Total cost:            $0.0000
    Total duration (API):  0s
    Usage:                 0 input, 0 output, 0 cache read, 0 cache write

    Current week (all models)
    ████▌                                              9% used
    Resets Nov 13, 8am (UTC)

    Current week (Fable)
                                                       0% used
    Resets Nov 13, 8am (UTC)
    """
)

LEGACY_SESSION_WEEKLY_PANE = textwrap.dedent(
    """\
    shortcuts
    Esc to cancel
    d to day
    w to week
    Current session
    ██  11% used
    Resets 2pm (UTC)
    Current week (all models)
    ████  33% used
    Resets Jun 12, 8am (UTC)
    Current week (Sonnet only)
    ██  19% used
    Resets Jun 12, 7:59am (UTC)
    """
)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_home(tmp_path: Path, payload: str, *, delayed_payload: str = "") -> Path:
    """Install no-op sleep + a tmux stub that serves ``payload`` after init."""
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    creds = home / ".claude" / ".credentials.json"
    if not creds.exists():  # keep inode:mtime stable across re-runs (cache fingerprint)
        creds.write_text("{}\n")

    payload_file = tmp_path / "payload.txt"
    payload_file.write_text(payload)
    delayed_file = tmp_path / "delayed-payload.txt"
    delayed_file.write_text(delayed_payload)
    counter_file = tmp_path / "capture-count.txt"
    right_file = tmp_path / "right-count.txt"
    first_right_file = tmp_path / "captures-before-first-right.txt"
    first_right_file.unlink(missing_ok=True)
    counter_file.write_text("0")
    right_file.write_text("0")

    _write_executable(
        bin_dir / "sleep",
        "#!/usr/bin/env bash\nexit 0\n",
    )
    _write_executable(
        bin_dir / "tmux",
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            counter_file={shlex.quote(str(counter_file))}
            payload_file={shlex.quote(str(payload_file))}
            right_file={shlex.quote(str(right_file))}
            cmd="${{1:-}}"
            shift || true
            case "$cmd" in
                list-sessions) exit 0 ;;
                new-session|kill-session) exit 0 ;;
                send-keys)
                    for arg in "$@"; do
                        if [ "$arg" = "Right" ]; then
                            [ -f {shlex.quote(str(first_right_file))} ] \\
                                || cp "$counter_file" {shlex.quote(str(first_right_file))}
                            n=0
                            [ -f "$right_file" ] && n=$(cat "$right_file")
                            printf '%s' "$((n + 1))" > "$right_file"
                        fi
                    done
                    exit 0
                    ;;
                capture-pane)
                    count=0
                    [ -f "$counter_file" ] && count=$(cat "$counter_file")
                    printf '%s' "$((count + 1))" > "$counter_file"
                    if [ "$count" -eq 0 ]; then
                        printf 'shortcuts\\n'
                    else
                        cat "$payload_file"
                        if [ "$(cat "$right_file")" -ge 2 ]; then
                            cat {shlex.quote(str(delayed_file))}
                        fi
                    fi
                    ;;
                *)
                    echo "unexpected tmux command: $cmd" >&2
                    exit 1
                    ;;
            esac
            """
        ),
    )
    return home


def _run_collector(
    tmp_path: Path,
    payload: str,
    *args: str,
    timeout: int = 20,
    delayed_payload: str = "",
) -> subprocess.CompletedProcess[str]:
    home = _fake_home(tmp_path, payload, delayed_payload=delayed_payload)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{home / '.local' / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}",
            "CLAUDE_USAGE_CACHE_FILE": str(tmp_path / "usage-cache.json"),
            "CLAUDE_USAGE_SCRAPE_LOCK": str(tmp_path / "scrape.lock"),
            "CLAUDE_USAGE_CREDS_FILE": str(home / ".claude" / ".credentials.json"),
        }
    )
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDECODE", None)
    return subprocess.run(
        [str(SCRIPT), *args],
        text=True,
        capture_output=True,
        cwd=str(REPO),
        env=env,
        timeout=timeout,
    )


def _captures_before_first_right(tmp_path: Path) -> int:
    return int((tmp_path / "captures-before-first-right.txt").read_text())


def _right_count(tmp_path: Path) -> int:
    path = tmp_path / "right-count.txt"
    return int(path.read_text()) if path.exists() else 0


def test_weekly_only_large_capture_avoids_epipe_and_exhausting_cycles(
    tmp_path: Path,
) -> None:
    """A large weekly-only pane must return weekly numbers without EPIPE.

    Repeating the sanitized CC 2.1.319 fixture inflates ACCUM past PIPE_BUF
    so ``echo "$ACCUM" | grep`` SIGPIPEs under pipefail. The collector must
    still stop once the all-models weekly bar is captured — optional Fable
    must not force all 12 tab cycles.
    """
    fixture = FIXTURE.read_text()
    # Keep the wait-loop tokens plus a bulky repeating body.
    bulky = (WEEKLY_ONLY_PANE + "\n" + fixture + "\n") * 40

    result = _run_collector(tmp_path, bulky, "--raw", "--no-cache")

    stderr = result.stderr.lower()
    assert result.returncode == 0, result.stderr
    assert "broken pipe" not in stderr
    assert "epipe" not in stderr
    assert "current week (all models)" in result.stdout.lower()
    assert "9% used" in result.stdout
    # Session cost summary may appear; the 5h quota *label* must not.
    assert "current session" not in result.stdout.lower()
    rights = _right_count(tmp_path)
    assert rights < 12, f"exhausted tab cycles: {rights} Right keys"
    assert rights >= 1, "never entered the capture loop"


def test_legacy_session_weekly_layout_retains_session_utilization(
    tmp_path: Path,
) -> None:
    """Old session+weekly panes must still parse five_hour and stop early."""
    result = _run_collector(
        tmp_path, LEGACY_SESSION_WEEKLY_PANE, "--json", "--no-cache"
    )
    assert result.returncode == 0, result.stderr
    parsed = json.loads(result.stdout)
    assert parsed["five_hour"]["utilization"] == 0.11
    assert parsed["seven_day"]["utilization"] == 0.33
    assert parsed["seven_day_sonnet"]["utilization"] == 0.19
    rights = _right_count(tmp_path)
    assert rights < 12, f"legacy layout exhausted cycles: {rights}"


def test_weekly_only_captures_sonnet_on_next_render(tmp_path: Path) -> None:
    """Weekly-all alone must allow a bounded follow-up for late model bars."""
    result = _run_collector(
        tmp_path,
        "shortcuts\nCurrent week (all models)\n33% used\n",
        "--raw",
        "--no-cache",
        delayed_payload="Current week (Sonnet only)\n95% used\n",
    )
    assert result.returncode == 0, result.stderr
    assert "Current week (Sonnet only)" in result.stdout
    assert "95% used" in result.stdout
    assert _right_count(tmp_path) == 2


@pytest.mark.parametrize("stale_locked", [False, True], ids=["fresh", "stale-locked"])
def test_cached_human_render_shows_fable_window(
    tmp_path: Path, stale_locked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both cached renders must list Fable without starting another scrape."""
    monkeypatch.setenv("CLAUDE_USAGE_CACHE_TTL", "600")
    if stale_locked and shutil.which("flock") is None:
        pytest.skip("stale-cache fallback requires flock")
    payload = (
        "shortcuts\nCurrent week (all models)\n33% used\n"
        "Current week (Fable)\n12% used\n"
    )
    first = _run_collector(tmp_path, payload, "--json")
    assert first.returncode == 0, first.stderr
    assert "seven_day_fable" in first.stdout, first.stdout
    with (tmp_path / "scrape.lock").open("w") as lock:
        if stale_locked:
            fcntl = pytest.importorskip("fcntl")
            os.utime(tmp_path / "usage-cache.json", (0, 0))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cached = _run_collector(tmp_path, payload)
    assert cached.returncode == 0, cached.stderr
    assert "Weekly (Fable)" in cached.stdout, cached.stdout
    assert "12% used" in cached.stdout, cached.stdout
    # _fake_home resets this counter before each invocation. A fresh scrape
    # prints Fable too, so the label alone cannot prove either cache path ran.
    assert (tmp_path / "capture-count.txt").read_text() == "0"


CC_2_1_330_PANE = textwrap.dedent(
    """\
    Session

    Current week (all models)
    █                                                  2% used
    Resets Nov 24, 3:59pm (UTC)

    Current week (Fable)
                                                       0% used
    Resets Nov 24, 4pm (UTC)

    Approximate · sessions on this computer only
    ←/→ to switch · d to show day · w to show week · Esc to close
    """
)


def test_load_wait_recognizes_cc_2_1_330_footer(tmp_path: Path) -> None:
    """The /usage load wait must not run out its TIMEOUT on the 2.1.330 footer.

    The pane says "d to show day · w to show week · Esc to close"; the old
    pattern only knew "d to day"/"Esc to cancel", so each live scrape spent
    ~25 s here (alice-vm, 2026-11-22: 37 s per scrape instead of ~13 s).
    Captures before the first Right key: init (1) + trust check (1) + load
    wait. An exhausted wait would be 2 + TIMEOUT (25).
    """
    result = _run_collector(tmp_path, CC_2_1_330_PANE, "--json", "--no-cache")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["seven_day"]["utilization"] == pytest.approx(0.02)
    assert _captures_before_first_right(tmp_path) <= 3


TRUST_PANE = """\
 Trust this folder?
 {no} No, exit
 {yes} Yes, I trust this folder
 enter to confirm
"""


def _trust_tmux(
    tmp_path: Path, home: Path, *, ignored_keys: int, late: int = 0
) -> Path:
    """A tmux stub that opens on the CC 2.1.357 trust prompt.

    The cursor starts on "No, exit" and the first ``ignored_keys`` presses are
    dropped, as the real prompt does. Enter on "No" ends CC. Calls are logged.
    A change is drawn only after ``late`` more captures.
    """
    log = tmp_path / "tmux-calls.txt"
    state = tmp_path / "trust-state.txt"
    state.write_text(f"no {ignored_keys}")
    (tmp_path / "drawn.txt").write_text("no\n" * late)
    (tmp_path / "no.txt").write_text(TRUST_PANE.format(no="❯", yes=" "))
    (tmp_path / "yes.txt").write_text(TRUST_PANE.format(no=" ", yes="❯"))
    (tmp_path / "exited.txt").write_text("Claude Code didn't start\n")
    (tmp_path / "ready.txt").write_text("shortcuts\n" + WEEKLY_ONLY_PANE)
    _write_executable(
        home / ".local" / "bin" / "tmux",
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            dir={shlex.quote(str(tmp_path))}
            printf '%s\\n' "$*" >> {shlex.quote(str(log))}
            read -r at ignored < "$dir/trust-state.txt"
            case "$1" in
                capture-pane)
                    echo "$at" >> "$dir/drawn.txt"
                    cat "$dir/$(head -n 1 "$dir/drawn.txt").txt"
                    sed -i 1d "$dir/drawn.txt"
                    ;;
                send-keys)
                    key="${{@: -1}}"
                    if [ "$ignored" -gt 0 ]; then
                        ignored=$((ignored - 1))
                    else
                        case "$at:$key" in
                            no:Down) at=yes ;;
                            yes:Down) at=no ;;
                            no:End) at=yes ;;
                            no:Enter) at=exited ;;
                            yes:Enter) at=ready ;;
                        esac
                    fi
                    echo "$at $ignored" > "$dir/trust-state.txt"
                    ;;
            esac
            """
        ),
    )
    return log


def _run_script(
    tmp_path: Path, home: Path, **extra: str
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "PATH": f"{home / '.local' / 'bin'}:{os.environ.get('PATH', os.defpath)}",
        "CLAUDE_USAGE_CACHE_FILE": str(tmp_path / "usage-cache.json"),
        "CLAUDE_USAGE_SCRAPE_LOCK": str(tmp_path / "scrape.lock"),
        **extra,
    }
    return subprocess.run(
        [str(SCRIPT), "--json"],
        text=True,
        capture_output=True,
        cwd=str(REPO),
        env=env,
        timeout=20,
    )


def test_trust_prompt_is_answered_yes_even_when_first_keys_are_ignored(
    tmp_path: Path,
) -> None:
    home = _fake_home(tmp_path, "")
    _trust_tmux(tmp_path, home, ignored_keys=3)
    result = _run_script(tmp_path, home)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["seven_day"]["utilization"] == 0.09


@pytest.mark.parametrize("late", [1, 2, 3, 6])
def test_a_cursor_drawn_late_is_not_moved_back_to_no(tmp_path: Path, late: int) -> None:
    """Captures are 0.5 s apart, so 6 is a redraw that takes three seconds."""
    home = _fake_home(tmp_path, "")
    _trust_tmux(tmp_path, home, ignored_keys=0, late=late)
    result = _run_script(tmp_path, home)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["seven_day"]["utilization"] == 0.09


def test_unanswerable_trust_prompt_fails_with_the_reason(tmp_path: Path) -> None:
    home = _fake_home(tmp_path, "")
    log = _trust_tmux(tmp_path, home, ignored_keys=1000)
    result = _run_script(tmp_path, home)
    assert result.returncode == 1
    assert "trust" in result.stderr
    assert "/usage" not in log.read_text()


def test_second_account_reaches_claude_and_its_own_credentials(tmp_path: Path) -> None:
    """tmux drops our environment when its server already runs, so it must be passed."""
    home = _fake_home(tmp_path, "")
    log = _trust_tmux(tmp_path, home, ignored_keys=0)
    config = home / ".claude-second"
    config.mkdir()
    creds = config / ".credentials.json"
    creds.write_text("{}\n")
    result = _run_script(tmp_path, home, CLAUDE_CONFIG_DIR=str(config))
    assert result.returncode == 0, result.stderr
    new_session = next(
        line for line in log.read_text().splitlines() if line.startswith("new-session")
    )
    # `new-session -e` needs tmux 3.2, so the variable goes into the command.
    assert " -e " not in new_session
    assert f"CLAUDE_CONFIG_DIR={config} claude" in new_session
    cached = json.loads((tmp_path / "usage-cache.json").read_text())
    assert cached["_cred_fingerprint"].split(":")[0] == str(creds.stat().st_ino)


def test_default_account_does_not_inherit_the_tmux_servers_account(
    tmp_path: Path,
) -> None:
    home = _fake_home(tmp_path, "")
    log = _trust_tmux(tmp_path, home, ignored_keys=0)
    result = _run_script(tmp_path, home)
    assert result.returncode == 0, result.stderr
    new_session = next(
        line for line in log.read_text().splitlines() if line.startswith("new-session")
    )
    assert "-u CLAUDE_CONFIG_DIR claude" in new_session


def test_each_account_has_its_own_cache_and_lock() -> None:
    """The default account keeps the names that other tools read."""
    script = SCRIPT.read_text()
    start = script.index('ACCOUNT_SUFFIX=""')
    lock = next(line for line in script.splitlines() if line.startswith("SCRAPE_LOCK="))
    names = script[start : script.index("CACHE_TTL=", start)] + lock

    def files(**env: str) -> list[str]:
        return subprocess.run(
            ["bash", "-c", names + '\necho "$CACHE_FILE $SCRAPE_LOCK"'],
            text=True,
            capture_output=True,
            check=True,
            env={"PATH": os.environ.get("PATH", os.defpath), "HOME": "/home/u", **env},
        ).stdout.split()

    default = ["/tmp/claude-usage-cache.json", "/tmp/claude-usage-scrape.lock"]
    assert files() == default
    assert files(CLAUDE_CONFIG_DIR="/home/u/.claude/") == default
    second = files(CLAUDE_CONFIG_DIR="/home/u/.claude-second")
    third = files(CLAUDE_CONFIG_DIR="/home/u/.claude-third")
    assert len({*default, *second, *third}) == 6
