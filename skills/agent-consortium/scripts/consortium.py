#!/usr/bin/env python3
"""Drive agent harnesses running in tmux panes: send prompts, wait for DONE.

Part of the agent-consortium skill. Usage:
  consortium.py panes                         list panes in the current tmux window
  consortium.py send PANE "prompt text"       type the prompt into PANE and press Enter
  consortium.py send PANE --file prompt.txt   same, prompt read from a file
  consortium.py wait PANE[=FILE] [PANE[=FILE] ...] [--timeout 3h] [--interval 30]

Each `send` appends a completion instruction with a fresh id and records it in
$XDG_STATE_HOME/agent-consortium/. The member must end its reply with a line
`DONE-<id>`. The instruction spells the marker out in words, so the exact string never
appears in the echoed prompt. `wait` returns once every pane shows that exact line
(wrapped lines joined) AND the optional output file exists, so a DONE left over from
an earlier round never counts.
Exit code 0 when all finished, 1 on timeout or when a member's pane disappears.
Panes are tmux pane ids (%50) or targets (main:7.1). `--marker` overrides the
recorded marker.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path


def tmux(*args: str) -> str:
    return subprocess.run(
        ["tmux", *args], check=True, capture_output=True, text=True
    ).stdout


def state_file(pane: str) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    d = base / "agent-consortium"
    d.mkdir(parents=True, exist_ok=True)
    # Resolve targets like main:7.1 to the stable pane id (%50).
    pane_id = tmux("display-message", "-p", "-t", pane, "#{pane_id}").strip()
    return d / f"pane-{pane_id.lstrip('%')}.json"


def parse_duration(s: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", s.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad duration: {s}")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def cmd_panes(_: argparse.Namespace) -> int:
    print(
        tmux(
            "list-panes",
            "-F",
            "#{pane_id}\t#{pane_current_command}\t#{pane_title}",
        ),
        end="",
    )
    return 0


def cmd_send(a: argparse.Namespace) -> int:
    text = Path(a.file).read_text(encoding="utf-8") if a.file else a.text
    if not text:
        print("nothing to send", file=sys.stderr)
        return 2
    # TUIs treat a newline as submit: collapse to one line so the prompt arrives whole.
    text = " ".join(text.split())
    nonce = secrets.token_hex(4)
    if not a.no_marker:
        text += (
            f" When you are completely finished, end your reply with a line that is"
            f" exactly the word DONE, a dash, and the id {nonce}, with no spaces."
        )
        state_file(a.pane).write_text(
            json.dumps({"marker": f"DONE-{nonce}"}), encoding="utf-8"
        )
        print(f"marker: DONE-{nonce}")
    else:
        # A stale marker from an earlier send must not satisfy a later wait.
        state_file(a.pane).unlink(missing_ok=True)
    # "--" ends options: a prompt starting with "-" (a markdown bullet) is text.
    tmux("send-keys", "-t", a.pane, "-l", "--", text)
    time.sleep(1)  # let the TUI ingest the paste before submitting
    tmux("send-keys", "-t", a.pane, "Enter")
    return 0


class PaneGone(Exception):
    pass


def pane_done(pane: str, marker: str) -> bool:
    # -J joins wrapped lines, so a long echoed prompt can't yield a bare marker line.
    try:
        out = tmux("capture-pane", "-p", "-J", "-S", "-200", "-t", pane)
    except subprocess.CalledProcessError as e:
        raise PaneGone(pane) from e
    pat = re.compile(rf"^\s*[•●]?\s*`?{re.escape(marker)}`?\.?\s*$")
    return any(pat.match(ln) for ln in out.splitlines())


def marker_for(pane: str, override: str | None) -> str:
    if override:
        return override
    f = state_file(pane)
    if not f.exists():
        raise SystemExit(
            f"no recorded marker for {pane}: send through this script or pass --marker"
        )
    marker: str = json.loads(f.read_text(encoding="utf-8"))["marker"]
    return marker


def cmd_wait(a: argparse.Namespace) -> int:
    targets = []
    for spec in a.targets:
        # '=' separates pane and file: tmux targets themselves contain ':' (main:7.1).
        pane, _, file = spec.partition("=")
        targets.append((pane, Path(file) if file else None, marker_for(pane, a.marker)))
    deadline = time.monotonic() + a.timeout
    pending = set(range(len(targets)))
    failed = False
    while pending:
        for i in sorted(pending):
            pane, file, marker = targets[i]
            try:
                # Check the pane first: a dead pane must fail now, even before
                # its output file exists, instead of waiting out the timeout.
                finished = pane_done(pane, marker) and (file is None or file.exists())
            except PaneGone:
                # The member's pane is gone (harness exited or window closed).
                print(f"failed: {pane} (pane no longer exists)", flush=True)
                pending.discard(i)
                failed = True
                continue
            if finished:
                print(f"done: {pane}" + (f" -> {file}" if file else ""), flush=True)
                pending.discard(i)
        if not pending:
            break
        if time.monotonic() > deadline:
            for i in sorted(pending):
                print(f"timeout: {targets[i][0]}", flush=True)
            return 1
        time.sleep(a.interval)
    return 1 if failed else 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("panes").set_defaults(fn=cmd_panes)
    s = sub.add_parser("send")
    s.add_argument("pane")
    s.add_argument("text", nargs="?")
    s.add_argument("--file")
    s.add_argument(
        "--no-marker",
        action="store_true",
        help="send the text as-is, without the DONE-<id> instruction",
    )
    s.set_defaults(fn=cmd_send)
    w = sub.add_parser("wait")
    w.add_argument("targets", nargs="+", help="PANE or PANE=OUTPUT_FILE")
    w.add_argument("--timeout", type=parse_duration, default=parse_duration("3h"))
    w.add_argument("--marker", help="override the marker recorded by send")
    w.add_argument("--interval", type=float, default=30)
    w.set_defaults(fn=cmd_wait)
    a = p.parse_args()
    rc: int = a.fn(a)
    return rc


if __name__ == "__main__":
    sys.exit(main())
