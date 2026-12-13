#!/usr/bin/env python3
"""Drive agent harnesses running in tmux panes: send prompts, wait for DONE.

Part of the agent-consortium skill. Usage:
  consortium.py panes                         list panes in the current tmux window
  consortium.py send PANE "prompt text"       type the prompt into PANE and press Enter
  consortium.py send PANE --file prompt.txt   same, prompt read from a file
  consortium.py wait PANE:FILE [PANE:FILE ...] [--timeout 3h] [--marker DONE] [--interval 30]

`wait` returns once every pane shows a line that is exactly the marker in its last
--tail lines (default 15) AND the given output file exists. Exit code 0 when all
finished, 1 on timeout. Panes are tmux pane ids (%50) or targets (main:7.1).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path


def tmux(*args: str) -> str:
    return subprocess.run(
        ["tmux", *args], check=True, capture_output=True, text=True
    ).stdout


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
    text = Path(a.file).read_text() if a.file else a.text
    if not text:
        print("nothing to send", file=sys.stderr)
        return 2
    # TUIs treat a newline as submit: collapse to one line so the prompt arrives whole.
    text = " ".join(text.split())
    tmux("send-keys", "-t", a.pane, "-l", text)
    time.sleep(1)  # let the TUI ingest the paste before submitting
    tmux("send-keys", "-t", a.pane, "Enter")
    return 0


def pane_done(pane: str, marker: str, tail: int) -> bool:
    lines = [
        ln for ln in tmux("capture-pane", "-p", "-t", pane).splitlines() if ln.strip()
    ]
    pat = re.compile(rf"^\s*[•●>]?\s*{re.escape(marker)}\.?\s*$")
    return any(pat.match(ln) for ln in lines[-tail:])


def cmd_wait(a: argparse.Namespace) -> int:
    targets = []
    for spec in a.targets:
        pane, _, file = spec.partition(":")
        targets.append((pane, Path(file) if file else None))
    deadline = time.monotonic() + a.timeout
    pending = set(range(len(targets)))
    while pending:
        for i in sorted(pending):
            pane, file = targets[i]
            if (file is None or file.exists()) and pane_done(pane, a.marker, a.tail):
                print(f"done: {pane}" + (f" -> {file}" if file else ""), flush=True)
                pending.discard(i)
        if not pending:
            break
        if time.monotonic() > deadline:
            for i in sorted(pending):
                print(f"timeout: {targets[i][0]}", flush=True)
            return 1
        time.sleep(a.interval)
    return 0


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
    s.set_defaults(fn=cmd_send)
    w = sub.add_parser("wait")
    w.add_argument("targets", nargs="+", help="PANE or PANE:OUTPUT_FILE")
    w.add_argument("--timeout", type=parse_duration, default=parse_duration("3h"))
    w.add_argument("--marker", default="DONE")
    w.add_argument("--tail", type=int, default=15)
    w.add_argument("--interval", type=float, default=30)
    w.set_defaults(fn=cmd_wait)
    a = p.parse_args()
    rc: int = a.fn(a)
    return rc


if __name__ == "__main__":
    sys.exit(main())
