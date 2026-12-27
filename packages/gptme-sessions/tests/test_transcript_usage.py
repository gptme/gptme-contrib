"""Tests for per-reply token usage in read_transcript (Claude Code, Codex, Grok)."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from gptme_sessions.reader_cli import cli
from gptme_sessions.transcript import (
    TRANSCRIPT_SCHEMA_VERSION,
    _normalize_cc,
    _normalize_codex,
    _normalize_grok,
    read_transcript,
)


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


class TestClaudeCodeUsage:
    def test_split_reply_deduplicates_usage_by_message_id(self):
        """A CC reply split across multiple records only attaches usage once."""
        usage_1 = {
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_creation_input_tokens": 200,
            "cache_read_input_tokens": 500,
        }
        usage_2 = {
            "input_tokens": 120,
            "output_tokens": 60,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 700,
        }
        records = [
            {
                "type": "user",
                "timestamp": "2026-12-26T10:00:00Z",
                "message": {"role": "user", "content": "Check status"},
            },
            # Reply 1 split across thinking (hidden when include_reasoning=False),
            # text, and tool_use records sharing message.id and usage.
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "Let me check"}],
                    "usage": usage_1,
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Running git status."}],
                    "usage": usage_1,
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:03Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Bash",
                            "input": {"command": "git status"},
                        }
                    ],
                    "usage": usage_1,
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-26T10:00:04Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "clean"}],
                },
            },
            # Reply 2: distinct message.id
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:05Z",
                "message": {
                    "id": "msg_02",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "All clean."}],
                    "usage": usage_2,
                },
            },
        ]

        norm = _normalize_cc(records, include_reasoning=False)
        with_usage = [m for m in norm if m.usage is not None]
        assert len(with_usage) == 2
        assert with_usage[0].usage == {
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_creation_tokens": 200,
            "cache_read_tokens": 500,
        }
        assert with_usage[1].usage == {
            "input_tokens": 120,
            "output_tokens": 60,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 700,
        }
        # Summing over messages gives the session total (not multiplied by blocks)
        assert sum(m.usage["output_tokens"] for m in with_usage) == 100
        assert sum(m.usage["input_tokens"] for m in with_usage) == 220

    def test_single_record_with_text_and_tool_use_attaches_usage_once(self):
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Checking"},
                        {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"path": "a"}},
                    ],
                    "usage": {"input_tokens": 50, "output_tokens": 25},
                },
            }
        ]
        norm = _normalize_cc(records)
        assert len(norm) == 2
        assert norm[0].usage == {"input_tokens": 50, "output_tokens": 25}
        assert norm[1].usage is None

    def test_interleaved_tool_result_does_not_duplicate_usage(self):
        """A user tool_result between records of the same message.id must not re-attach usage."""
        usage = {
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_creation_input_tokens": 200,
            "cache_read_input_tokens": 500,
        }
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "id": "msg_A",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Bash",
                            "input": {"command": "echo 1"},
                        }
                    ],
                    "usage": usage,
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "1"}],
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:03Z",
                "message": {
                    "id": "msg_A",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_2",
                            "name": "Bash",
                            "input": {"command": "echo 2"},
                        }
                    ],
                    "usage": usage,
                },
            },
        ]

        norm = _normalize_cc(records)
        with_usage = [m for m in norm if m.usage is not None]
        assert len(with_usage) == 1
        assert with_usage[0].tool_call_id == "tu_1"
        assert with_usage[0].usage == {
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_creation_tokens": 200,
            "cache_read_tokens": 500,
        }

    def test_missing_message_id_attaches_usage_to_each_reply(self):
        """Without message.id, identical usage dicts on separate replies are not deduplicated."""
        usage = {"input_tokens": 50, "output_tokens": 25}
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "First"}],
                    "usage": usage,
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Second"}],
                    "usage": usage,
                },
            },
        ]
        norm = _normalize_cc(records)
        with_usage = [m for m in norm if m.usage is not None]
        assert len(with_usage) == 2

    def test_updated_usage_counters_for_same_message_id_replaces_target(self):
        """Updated usage snapshots for the same message.id replace counters instead of duplicating."""
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "id": "msg_upd",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Part 1"}],
                    "usage": {"input_tokens": 100, "output_tokens": 1},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {
                    "id": "msg_upd",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Bash",
                            "input": {"command": "echo ok"},
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 40},
                },
            },
        ]
        norm = _normalize_cc(records)
        with_usage = [m for m in norm if m.usage is not None]
        assert len(with_usage) == 1
        assert with_usage[0].content == "Part 1"
        assert with_usage[0].usage == {"input_tokens": 100, "output_tokens": 40}

    def test_split_thinking_then_text_moves_usage_to_non_reasoning_in_both_modes(self):
        """With include_reasoning=True, usage moves from the thinking message to the first non-reasoning message."""
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "id": "msg_split",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "Let me think"}],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {
                    "id": "msg_split",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Here is the answer."}],
                    "usage": {"input_tokens": 100, "output_tokens": 40},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:03Z",
                "message": {
                    "id": "msg_split",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Bash",
                            "input": {"command": "echo hi"},
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 55},
                },
            },
        ]

        expected_usage = {"input_tokens": 100, "output_tokens": 55}
        for include_reasoning in (False, True):
            norm = _normalize_cc(records, include_reasoning=include_reasoning)
            with_usage = [m for m in norm if m.usage is not None]
            assert len(with_usage) == 1
            assert not with_usage[0].is_reasoning
            assert with_usage[0].content == "Here is the answer."
            assert with_usage[0].usage == expected_usage
            non_reasoning_tokens = sum(
                m.usage["output_tokens"] for m in norm if not m.is_reasoning and m.usage is not None
            )
            assert non_reasoning_tokens == 55
            assert all(m.usage is None for m in norm if m.is_reasoning)

    def test_usage_only_on_hidden_thinking_preserved_for_following_text(self):
        """Usage on a hidden thinking record must survive to a later text record with the same message.id."""
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "message": {
                    "id": "msg_hidden",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "Secret thought"}],
                    "usage": {"input_tokens": 100, "output_tokens": 25},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {
                    "id": "msg_hidden",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Visible reply"}],
                },
            },
        ]

        for include_reasoning in (False, True):
            norm = _normalize_cc(records, include_reasoning=include_reasoning)
            with_usage = [m for m in norm if m.usage is not None]
            assert len(with_usage) == 1
            assert not with_usage[0].is_reasoning
            assert with_usage[0].content == "Visible reply"
            assert with_usage[0].usage == {"input_tokens": 100, "output_tokens": 25}
            assert all(m.usage is None for m in norm if m.is_reasoning)

    def test_reasoning_only_reply_preserves_usage_when_reasoning_hidden(self):
        """A thinking-only CC reply (with or without message.id) emits a placeholder carrying usage."""
        records_with_id = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "cwd": "/repo",
                "message": {
                    "id": "msg_only_think",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "Interrupted thought"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-26T10:00:02Z",
                "message": {"role": "user", "content": "Continue"},
            },
        ]
        records_without_id = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "cwd": "/repo",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "No id thought"}],
                    "usage": {"input_tokens": 20, "output_tokens": 8},
                },
            },
        ]

        for include_reasoning in (False, True):
            norm = _normalize_cc(records_with_id, include_reasoning=include_reasoning)
            assert len(norm) == 2
            assert norm[0].role == "assistant"
            assert norm[0].is_reasoning is True
            assert norm[0].content == ("Interrupted thought" if include_reasoning else "")
            assert norm[0].usage == {"input_tokens": 10, "output_tokens": 5}
            assert norm[0].cwd == "/repo"
            assert norm[1].role == "user"

            norm_no_id = _normalize_cc(records_without_id, include_reasoning=include_reasoning)
            assert len(norm_no_id) == 1
            assert norm_no_id[0].is_reasoning is True
            assert norm_no_id[0].content == ("No id thought" if include_reasoning else "")
            assert norm_no_id[0].usage == {"input_tokens": 20, "output_tokens": 8}

    def test_consecutive_reasoning_only_replies_preserve_order_and_metadata(self):
        """Consecutive thinking-only replies keep chronological order, first ts/cwd, and accurate is_reasoning."""
        records = [
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01Z",
                "cwd": "/repo-a",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "First thought"}],
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:01.500Z",
                "cwd": "/repo-b",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "content": [],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:02Z",
                "cwd": "/repo-c",
                "message": {
                    "id": "m2",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "Second thought"}],
                    "usage": {"input_tokens": 20, "output_tokens": 8},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T10:00:03Z",
                "cwd": "/repo-d",
                "message": {
                    "id": "m3",
                    "role": "assistant",
                    "content": [],
                    "usage": {"input_tokens": 30, "output_tokens": 1},
                },
            },
        ]

        norm = _normalize_cc(records, include_reasoning=False)
        assert [m.timestamp for m in norm] == [
            "2026-12-26T10:00:01+00:00",
            "2026-12-26T10:00:02+00:00",
            "2026-12-26T10:00:03+00:00",
        ]
        assert norm[0].cwd == "/repo-a"
        assert norm[0].usage == {"input_tokens": 10, "output_tokens": 5}
        assert norm[0].is_reasoning is True
        assert norm[1].usage == {"input_tokens": 20, "output_tokens": 8}
        assert norm[1].is_reasoning is True
        assert norm[2].usage == {"input_tokens": 30, "output_tokens": 1}
        assert norm[2].is_reasoning is False


class TestCodexUsage:
    def test_per_reply_usage_from_token_count_events(self):
        records = [
            {"type": "session_meta", "payload": {"id": "sess-1", "cwd": "/repo"}},
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:00Z",
                "payload": {"type": "message", "role": "user", "content": "Run tests"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {"type": "message", "role": "assistant", "content": "Running pytest."},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": '{"cmd": "pytest"}',
                    "call_id": "call_1",
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 600,
                            "output_tokens": 80,
                            "reasoning_output_tokens": 20,
                        },
                        "total_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 600,
                            "output_tokens": 80,
                        },
                    },
                },
            },
            # Duplicate token_count with same total_token_usage should be ignored
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 600,
                            "output_tokens": 80,
                            "reasoning_output_tokens": 20,
                        },
                        "total_token_usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 600,
                            "output_tokens": 80,
                        },
                    },
                },
            },
            # Rate-limit-only event with info=None should be ignored
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:03Z",
                "payload": {"type": "token_count", "info": None},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:04Z",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "1 passed",
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:05Z",
                "payload": {"type": "message", "role": "assistant", "content": "Tests passed."},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:05Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 1200,
                            "cached_input_tokens": 900,
                            "output_tokens": 30,
                        },
                        "total_token_usage": {
                            "input_tokens": 2200,
                            "cached_input_tokens": 1500,
                            "output_tokens": 110,
                        },
                    },
                },
            },
        ]

        norm = _normalize_codex(records)
        with_usage = [m for m in norm if m.usage is not None]
        assert len(with_usage) == 2
        assert with_usage[0].usage == {
            "input_tokens": 400,  # 1000 minus the cached part, as in gptme's own usage
            "cache_read_tokens": 600,
            "output_tokens": 80,
            "reasoning_tokens": 20,
        }
        assert with_usage[1].usage == {
            "input_tokens": 300,
            "cache_read_tokens": 900,
            "output_tokens": 30,
        }
        assert sum(m.usage["output_tokens"] for m in with_usage) == 110

    def test_duplicate_token_count_after_unemitted_turn_does_not_steal_next_turn(self):
        """Updating last_total_usage even with no pending assistant avoids stale reuse."""
        records = [
            # Reasoning-only turn hidden when include_reasoning=False
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:00Z",
                "payload": {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Thinking"}],
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 500, "output_tokens": 10},
                        "total_token_usage": {"input_tokens": 500, "output_tokens": 10},
                    },
                },
            },
            # Next turn emits an assistant message, then a duplicate of the old token_count
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {"type": "message", "role": "assistant", "content": "Done."},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 500, "output_tokens": 10},
                        "total_token_usage": {"input_tokens": 500, "output_tokens": 10},
                    },
                },
            },
            # Real token_count for the second turn
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:03Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 800, "output_tokens": 25},
                        "total_token_usage": {"input_tokens": 1300, "output_tokens": 35},
                    },
                },
            },
        ]

        for include_reasoning in (False, True):
            norm = _normalize_codex(records, include_reasoning=include_reasoning)
            assert len(norm) == 2
            assert norm[0].is_reasoning is True
            assert norm[0].content == ("Thinking" if include_reasoning else "")
            assert norm[0].usage == {"input_tokens": 500, "output_tokens": 10}
            assert norm[1].content == "Done."
            assert norm[1].usage == {"input_tokens": 800, "output_tokens": 25}

    def test_encrypted_only_reasoning_preserves_usage_regardless_of_include_reasoning(self):
        """A Codex reasoning item with empty summary (encrypted only) preserves usage for both include_reasoning values."""
        records = [
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:00Z",
                "payload": {
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": "gAAAAAB...",
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 300, "output_tokens": 12},
                        "total_token_usage": {"input_tokens": 300, "output_tokens": 12},
                    },
                },
            },
        ]

        for include_reasoning in (False, True):
            norm = _normalize_codex(records, include_reasoning=include_reasoning)
            assert len(norm) == 1
            assert norm[0].is_reasoning is True
            assert norm[0].content == ""
            assert norm[0].usage == {"input_tokens": 300, "output_tokens": 12}

    def test_user_message_clears_pending_assistant_when_token_count_missing(self):
        records = [
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:00Z",
                "payload": {"type": "message", "role": "assistant", "content": "First reply"},
            },
            # No token_count before the next user message
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {"type": "message", "role": "user", "content": "Follow up"},
            },
            # Orphan token_count after user message must not attach to First reply
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 200, "output_tokens": 15},
                        "total_token_usage": {"input_tokens": 200, "output_tokens": 15},
                    },
                },
            },
        ]

        norm = _normalize_codex(records)
        assert norm[0].content == "First reply"
        assert norm[0].usage is None

    def test_prefers_non_reasoning_message_over_reasoning_in_same_turn(self):
        records = [
            # Turn 1: reasoning + assistant text -> usage goes to text
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:00Z",
                "payload": {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Plan"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {"type": "message", "role": "assistant", "content": "Answer"},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 100, "output_tokens": 20},
                        "total_token_usage": {"input_tokens": 100, "output_tokens": 20},
                    },
                },
            },
            # Turn 2: reasoning + tool_call -> usage goes to tool_call
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:03Z",
                "payload": {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Run tool"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:04Z",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": '{"cmd": "ls"}',
                    "call_id": "call_2",
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:05Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 150, "output_tokens": 30},
                        "total_token_usage": {"input_tokens": 250, "output_tokens": 50},
                    },
                },
            },
        ]

        norm = _normalize_codex(records, include_reasoning=True)
        assert len(norm) == 4
        assert norm[0].is_reasoning and norm[0].usage is None
        assert norm[1].content == "Answer"
        assert norm[1].usage == {"input_tokens": 100, "output_tokens": 20}
        assert norm[2].is_reasoning and norm[2].usage is None
        assert norm[3].tool_name == "shell"
        assert norm[3].usage == {"input_tokens": 150, "output_tokens": 30}

    def test_missing_token_count_inside_tool_loop_attaches_to_next_reply(self):
        """A missing token_count before function_call_output must not steal the next reply's usage."""
        records = [
            {"type": "session_meta", "payload": {"id": "sess-1", "cwd": "/repo"}},
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": '{"cmd": "ls"}',
                    "call_id": "call_1",
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:02Z",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "file.py",
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:03Z",
                "payload": {"type": "message", "role": "assistant", "content": "Done"},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T10:00:04Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 200, "output_tokens": 15},
                        "total_token_usage": {"input_tokens": 200, "output_tokens": 15},
                    },
                },
            },
        ]

        norm = _normalize_codex(records)
        tool_call = next(m for m in norm if m.tool_name == "shell")
        done_msg = next(m for m in norm if m.content == "Done")
        assert tool_call.usage is None
        assert done_msg.usage == {"input_tokens": 200, "output_tokens": 15}


class TestGrokUsage:
    def test_per_reply_usage_ignores_cumulative_end_record(self):
        records = [
            {"type": "available_commands", "commands": ["read"]},
            {"type": "thought", "content": "Inspecting"},
            {
                "type": "tool_call",
                "toolName": "read",
                "toolCallId": "tc1",
                "rawInput": {"path": "a.py"},
            },
            {
                "type": "usage",
                "usage": {
                    "input_tokens": 300,
                    "output_tokens": 40,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 50,
                },
            },
            {
                "type": "tool_call_update",
                "toolCallId": "tc1",
                "status": "completed",
                "rawOutput": {"exit_code": 0, "output_for_prompt": "ok"},
            },
            {"type": "text", "content": "All done."},
            {
                "type": "usage",
                "usage": {
                    "input_tokens": 400,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 250,
                },
            },
            {
                "type": "end",
                "usage": {
                    "input_tokens": 700,
                    "output_tokens": 60,
                    "cache_read_input_tokens": 350,
                    "cache_creation_input_tokens": 50,
                },
            },
        ]

        norm = _normalize_grok(records)
        with_usage = [m for m in norm if m.usage is not None]
        assert len(with_usage) == 2
        assert not with_usage[0].is_reasoning
        assert with_usage[0].tool_name == "read"
        assert with_usage[0].usage == {
            "input_tokens": 300,
            "output_tokens": 40,
            "cache_read_tokens": 100,
            "cache_creation_tokens": 50,
        }
        assert with_usage[1].content == "All done."
        assert with_usage[1].usage == {
            "input_tokens": 400,
            "output_tokens": 20,
            "cache_read_tokens": 250,
        }
        assert sum(m.usage["input_tokens"] for m in with_usage) == 700
        assert sum(m.usage["output_tokens"] for m in with_usage) == 60

    def test_prefers_text_over_thought_and_falls_back_to_thought(self):
        records = [
            # Turn 1: thought + text -> usage goes to text
            {"type": "thought", "content": "Thinking"},
            {"type": "text", "content": "Reply"},
            {"type": "usage", "usage": {"input_tokens": 100, "output_tokens": 20}},
            # Turn 2: thought only -> usage falls back to thought
            {"type": "thought", "content": "Only thought"},
            {"type": "usage", "usage": {"input_tokens": 50, "output_tokens": 10}},
        ]

        norm = _normalize_grok(records)
        assert len(norm) == 3
        assert norm[0].is_reasoning and norm[0].usage is None
        assert norm[1].content == "Reply"
        assert norm[1].usage == {"input_tokens": 100, "output_tokens": 20}
        assert norm[2].is_reasoning
        assert norm[2].usage == {"input_tokens": 50, "output_tokens": 10}

    def test_missing_usage_inside_tool_loop_attaches_to_next_reply(self):
        """A missing usage event before tool_call_update must not steal the next reply's usage."""
        records = [
            {
                "type": "tool_call",
                "toolName": "read",
                "toolCallId": "tc1",
                "rawInput": {"path": "a.py"},
            },
            {
                "type": "tool_call_update",
                "toolCallId": "tc1",
                "status": "completed",
                "rawOutput": {"exit_code": 0, "output_for_prompt": "ok"},
            },
            {"type": "text", "content": "Done"},
            {"type": "usage", "usage": {"input_tokens": 200, "output_tokens": 15}},
        ]

        norm = _normalize_grok(records)
        tool_call = next(m for m in norm if m.tool_name == "read")
        done_msg = next(m for m in norm if m.content == "Done")
        assert tool_call.usage is None
        assert done_msg.usage == {"input_tokens": 200, "output_tokens": 15}

    def test_late_background_progress_update_does_not_shift_usage_to_thought(self):
        """A late in_progress update for an earlier background call must not reset the current reply target."""
        records = [
            {
                "type": "tool_call",
                "toolName": "bash",
                "toolCallId": "bg1",
                "rawInput": {"command": "sleep 10"},
            },
            {
                "type": "tool_call_update",
                "toolCallId": "bg1",
                "status": "in_progress",
                "rawOutput": {"type": "BackgroundTaskStarted", "task_id": "t1"},
                "content": [{"content": {"text": "started"}}],
            },
            {"type": "text", "content": "Visible reply"},
            {
                "type": "tool_call_update",
                "toolCallId": "bg1",
                "status": "in_progress",
                "content": [{"content": {"text": "started\nmore output"}}],
            },
            {"type": "thought", "content": "Follow-up thought"},
            {"type": "usage", "usage": {"input_tokens": 300, "output_tokens": 45}},
        ]

        norm = _normalize_grok(records)
        visible = next(m for m in norm if m.content == "Visible reply")
        thought = next(m for m in norm if m.is_reasoning)
        assert visible.usage == {"input_tokens": 300, "output_tokens": 45}
        assert thought.usage is None


class TestTranscriptCliUsage:
    def test_transcript_json_exposes_usage_with_schema_v1(self, tmp_path: Path):
        cc_file = _write_jsonl(
            tmp_path / "cc.jsonl",
            [
                {
                    "type": "user",
                    "timestamp": "2026-12-26T10:00:00Z",
                    "message": {"role": "user", "content": "Hi"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-26T10:00:01Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Hello"}],
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 5,
                            "cache_read_input_tokens": 20,
                        },
                    },
                },
            ],
        )

        transcript = read_transcript(cc_file)
        assert transcript.schema_version == TRANSCRIPT_SCHEMA_VERSION == 1
        assert transcript.messages[1].usage == {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_tokens": 20,
        }

        runner = CliRunner()
        result = runner.invoke(cli, ["transcript", str(cc_file), "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["schema_version"] == 1
        assert payload["messages"][1]["usage"] == {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_tokens": 20,
        }
