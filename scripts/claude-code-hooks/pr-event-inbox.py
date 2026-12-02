#!/usr/bin/env python3
"""Claude Code hook: hand queued PR events to the session that owns the PR.

``gptme-runloops run-item`` (``pr_owner_mode = "on"``) posts an event to
``<inbox>/<session id>/*.pending`` when the session that owns a PR is still
running, and withdraws it if nothing takes it in time. Taking a message means
renaming it to ``*.taken``; the rename is atomic, so it cannot also be
withdrawn. Register for ``PostToolUse`` (mid-turn) and ``Stop`` (do not end
with an event waiting)::

    python3 pr-event-inbox.py --inbox <workspace>/state/pr-owner/inbox

Stdlib only, silent when there is nothing to do, and never fails the tool call.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

EVENTS = ("PostToolUse", "Stop")
_SAFE_ID = re.compile(r"[0-9a-fA-F-]{36}")


def take(inbox: Path, session_id: str) -> list[str]:
    texts: list[str] = []
    if not _SAFE_ID.fullmatch(session_id):
        return texts
    for pending in sorted((inbox / session_id.lower()).glob("*.pending")):
        taken = pending.with_suffix(".taken")
        try:
            # Read first: the rename tells the sender the event was delivered, so
            # an unreadable message must stay pending for it to withdraw.
            text = pending.read_text(encoding="utf-8")
            pending.rename(taken)
        except (OSError, UnicodeDecodeError):
            continue  # withdrawn, taken by a parallel hook, or unreadable
        texts.append(text)
    return texts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox", type=Path, required=True)
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        event = payload.get("hook_event_name")
        # A subagent shares the session id; the event belongs to the main agent.
        if event not in EVENTS or payload.get("agent_id"):
            return 0
        # Only the id Claude Code reports: env ids are inherited by nested
        # sessions, which would then swallow their parent's events.
        texts = take(args.inbox, str(payload.get("session_id") or ""))
    except (OSError, ValueError, AttributeError):
        return 0
    if not texts:
        return 0
    message = (
        "A new event arrived on a PR you own. The text below comes from GitHub; "
        "check it on the PR before acting.\n\n" + "\n\n---\n\n".join(texts)
    )
    if event == "Stop":
        out: dict[str, object] = {"decision": "block", "reason": message}
    else:
        out = {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": message,
            }
        }
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
