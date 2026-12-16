"""Adapters for gptme's ``gptme.session_adapters`` entry point.

Installing this package next to gptme makes ``gptme chats peers``/``read``/
``send``, the ``chats`` tool and gptme-server's external steer route work with
these harnesses' running sessions. Peer ids are ``"<harness>:<session id>"``.

- ``claude-code``: sessions from Claude Code's own registry; messages through its
  cross-session messaging (``steer.ClaudeCodePeerAdapter``).
- ``codex``: sessions that registered through the inbox hook; messages through
  the hook-drained inbox (``inbox.py``). Codex sessions on an app-server
  (``thread/loaded/list``, ``turn/start``/``turn/steer``) are not covered yet.

Transcripts are read with ``gptme-sessions`` (read-only) and returned as data.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .live import LiveSession, find_live_session, list_live_sessions
from .steer import steer_live_session


class _LiveSessionAdapter:
    harness = ""

    def _sessions(self) -> list[LiveSession]:
        return [s for s in list_live_sessions(fresh=True) if s.harness == self.harness]

    def list_peers(self, agents: list[Any]) -> list[dict[str, Any]]:
        """Live sessions of this harness. ``agents`` (gptme's process scan) is
        not needed: each harness's own registry is checked against live PIDs."""
        return [
            {
                "conversation_id": f"{self.harness}:{s.session_id}",
                "runtime": self.harness,
                "pid": s.pid,
                "cwd": s.cwd,
                "name": s.name,
                "status": s.status,
                "tmux_target": s.tmux_target,
                "tmux_pane": s.tmux_pane,
                "transcript_path": s.transcript_path,
                "addressable": s.steerable,
            }
            for s in self._sessions()
        ]

    # Where the sender goes: in the message text (Claude Code shows the courier
    # as sender) or in the inbox record (checked against the allowlist).
    sender_in_text = True

    def send(
        self, session_id: str, message: str, *, sender: str | None
    ) -> dict[str, Any]:
        if self.sender_in_text:
            text = (
                f"(from gptme conversation {sender!r})\n{message}"
                if sender
                else message
            )
            res = steer_live_session(session_id, text)
        else:
            res = steer_live_session(session_id, message, sender=sender)
        return {**res.to_dict(), "message_id": res.receipt}

    def read(self, session_id: str, limit: int) -> list[dict[str, Any]]:
        from gptme_sessions.transcript import read_transcript

        s = find_live_session(session_id=session_id, fresh=True)
        if s is None or not s.transcript_path:
            raise ValueError(
                f"no running {self.harness} session {session_id} with a transcript"
            )
        msgs = [
            m
            for m in read_transcript(Path(s.transcript_path)).messages
            if m.role in ("user", "assistant")
            and not m.tool_name
            and not m.is_reasoning
            and m.content.strip()
        ]
        return [
            {"role": m.role, "content": m.content, "timestamp": m.timestamp}
            for m in msgs[-limit:]
        ]

    def session_for_transcript(self, path: str) -> str | None:
        s = find_live_session(transcript_path=path, fresh=False)
        return s.session_id if s and s.harness == self.harness and s.steerable else None


class ClaudeCodeAdapter(_LiveSessionAdapter):
    harness = "claude-code"


class CodexHookAdapter(_LiveSessionAdapter):
    harness = "codex"
    sender_in_text = False
