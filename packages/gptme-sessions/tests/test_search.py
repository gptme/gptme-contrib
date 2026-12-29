"""Tests for full-text session search."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.search import (
    SUMMARY_MAX_LEN,
    SearchResult,
    _extract_summary,
    _make_snippet,
    _search_path,
    search_sessions,
)
from gptme_sessions.transcript import NormalizedMessage, SessionTranscript


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _gptme_session(
    tmp_path: Path, messages: list[tuple[str, str]], ts_base: str = "2026-03-01T10:00:00+00:00"
) -> Path:
    """Create a gptme session directory with a conversation.jsonl."""
    session_dir = tmp_path / "2026-03-01_10-00-00_test-session"
    session_dir.mkdir(parents=True)
    records = [
        {"role": role, "content": content, "timestamp": ts_base} for role, content in messages
    ]
    _write_jsonl(session_dir / "conversation.jsonl", records)
    return session_dir


def _cc_session(tmp_path: Path, text: str, ts: str = "2026-03-01T10:00:00.000Z") -> Path:
    """Create a Claude Code session JSONL file."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    jsonl = tmp_path / "abc123.jsonl"
    records = [
        {
            "type": "assistant",
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": text}],
            },
        }
    ]
    _write_jsonl(jsonl, records)
    return jsonl


def _cc_tool_use_session(
    tmp_path: Path,
    user_text: str,
    tool_input: dict,
    ts: str = "2026-03-01T10:00:00.000Z",
) -> Path:
    """Create a Claude Code session where the file path exists only in tool input."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    jsonl = tmp_path / "tool-use.jsonl"
    records = [
        {
            "type": "user",
            "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "text", "text": user_text}]},
        },
        {
            "type": "assistant",
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "tool_use", "name": "Read", "input": tool_input}],
            },
        },
    ]
    _write_jsonl(jsonl, records)
    return jsonl


# ---------------------------------------------------------------------------
# Unit tests: SearchResult
# ---------------------------------------------------------------------------


class TestSearchResult:
    def test_display_date_with_timestamp(self):
        dt = datetime(2026, 3, 1, 10, 30, tzinfo=timezone.utc)
        r = SearchResult(session_id="abc", harness="gptme", path="/x", hit_count=1, started_at=dt)
        assert r.display_date == "2026-03-01 10:30"

    def test_display_date_without_timestamp(self):
        r = SearchResult(session_id="abc", harness="gptme", path="/x", hit_count=1, started_at=None)
        assert r.display_date == "unknown"


# ---------------------------------------------------------------------------
# Unit tests: _extract_summary
# ---------------------------------------------------------------------------


class TestExtractSummary:
    def _msg(self, role: str, content: str) -> NormalizedMessage:
        return NormalizedMessage(role=role, content=content)

    def test_returns_first_user_message(self):
        msgs = [self._msg("user", "Fix the broken auth middleware in gptme")]
        assert _extract_summary(msgs) == "Fix the broken auth middleware in gptme"

    def test_skips_messages_shorter_than_min_len(self):
        msgs = [
            self._msg("user", "ok"),  # too short
            self._msg("assistant", "Here is a detailed response that is long enough"),
        ]
        result = _extract_summary(msgs)
        assert result is not None
        assert "Here is a detailed response" in result

    def test_truncates_long_first_line(self):
        long_line = "X" * (SUMMARY_MAX_LEN + 50)
        msgs = [self._msg("user", long_line)]
        result = _extract_summary(msgs)
        assert result is not None
        assert len(result) <= SUMMARY_MAX_LEN + 1  # +1 for the ellipsis char
        assert result.endswith("…")

    def test_returns_none_for_empty_messages(self):
        assert _extract_summary([]) is None

    def test_returns_none_when_all_too_short(self):
        msgs = [
            self._msg("user", "hi"),
            self._msg("assistant", "ok"),
        ]
        assert _extract_summary(msgs) is None

    def test_uses_first_line_of_multiline(self):
        msgs = [self._msg("user", "First meaningful line here with enough chars\nSecond line")]
        result = _extract_summary(msgs)
        assert result == "First meaningful line here with enough chars"

    def test_skips_short_first_line_falls_back_to_substantial_line(self):
        # "Hi" is shorter than SUMMARY_MIN_LEN; the summary should come from the
        # next substantial line rather than returning the terse opener.
        long_body = "Implement the session search feature with full-text indexing"
        msgs = [self._msg("user", f"Hi\n{long_body}")]
        result = _extract_summary(msgs)
        assert result is not None
        assert result == long_body

    def test_returns_none_when_all_lines_too_short(self):
        # Total content >= SUMMARY_MIN_LEN but every individual line is short.
        msgs = [self._msg("user", "ok\nyes\nno\nhi\nok")]
        assert _extract_summary(msgs) is None

    def test_prefers_user_over_assistant(self):
        msgs = [
            self._msg("assistant", "Here is a detailed assistant response that is long"),
            self._msg("user", "Fix the auth middleware so it validates tokens correctly"),
        ]
        # user is checked first regardless of message order
        result = _extract_summary(msgs)
        assert result is not None
        assert "Fix the auth" in result

    def test_search_result_summary_populated(self, tmp_path: Path):
        import re

        session = _gptme_session(
            tmp_path,
            [
                ("user", "Implement session search with full-text indexing"),
                ("assistant", "I will implement that now."),
                ("user", "target keyword appears here"),
            ],
        )
        result = _search_path(session, re.compile("target keyword"))
        assert result is not None
        assert result.summary == "Implement session search with full-text indexing"


# ---------------------------------------------------------------------------
# Unit tests: _make_snippet
# ---------------------------------------------------------------------------


class TestMakeSnippet:
    def test_returns_none_for_no_match(self):
        import re

        assert _make_snippet("hello world", re.compile("xyz")) is None

    def test_returns_snippet_for_match(self):
        import re

        result = _make_snippet("hello world", re.compile("world"))
        assert result is not None
        assert "world" in result

    def test_adds_ellipsis_for_truncated_context(self):
        import re

        long_text = "A" * 200 + " TARGET " + "B" * 200
        result = _make_snippet(long_text, re.compile("TARGET"))
        assert result is not None
        assert "…" in result
        assert "TARGET" in result

    def test_no_ellipsis_for_short_content(self):
        import re

        result = _make_snippet("TARGET", re.compile("TARGET"))
        assert result is not None
        assert "…" not in result


# ---------------------------------------------------------------------------
# Unit tests: _search_path
# ---------------------------------------------------------------------------


class TestSearchPath:
    def test_query_matches_structured_tool_input(self, tmp_path: Path):
        """A token only in tool_input is found, like the indexed search (#3403)."""
        import re

        token = "UNIQUE_TOKEN_xyz_2d5d"
        transcript = SessionTranscript(
            schema_version=1,
            session_id="tool-only",
            harness="claude-code",
            trajectory_path=str(tmp_path / "tool-only.jsonl"),
            started_at="2026-03-01T10:00:00+00:00",
            messages=[
                NormalizedMessage(role="user", content="please inspect the helper"),
                NormalizedMessage(
                    role="assistant",
                    content="",
                    tool_name="Read",
                    tool_input={"path": f"/src/{token}.py", "limit": 40},
                ),
            ],
        )
        with patch("gptme_sessions.search.read_transcript", return_value=transcript):
            result = _search_path(tmp_path / "tool-only.jsonl", re.compile(token))
        assert result is not None
        assert result.hit_count == 1
        assert token in result.snippets[0].text
        assert result.snippets[0].citation.endswith(":1")

    def _scan(self, tmp_path: Path, tool_input: dict, query: str, content: str = ""):
        import re

        transcript = SessionTranscript(
            schema_version=1,
            session_id="nested",
            harness="claude-code",
            trajectory_path=str(tmp_path / "nested.jsonl"),
            started_at="2026-03-01T10:00:00+00:00",
            messages=[
                NormalizedMessage(
                    role="assistant", content=content, tool_name="Edit", tool_input=tool_input
                ),
            ],
        )
        with patch("gptme_sessions.search.read_transcript", return_value=transcript):
            return _search_path(tmp_path / "nested.jsonl", re.compile(re.escape(query)))

    def test_nested_tool_input_strings_match_verbatim(self, tmp_path: Path):
        """Quotes and backslashes inside nested args are not JSON-escaped."""
        edit = {"edits": [{"old_string": 'print("hi")', "path": "C:\\dir\\f.py"}]}
        for query in ('print("hi")', "C:\\dir\\f.py"):
            result = self._scan(tmp_path, edit, query)
            assert result is not None and result.hit_count == 1, query

    def test_base64_blob_in_tool_input_is_not_searched(self, tmp_path: Path):
        """A short query must not match inside an embedded base64 payload."""
        blob = "AuthAuth" * 400
        result = self._scan(tmp_path, {"image": blob, "note": "x"}, "Auth")
        assert result is None

    def test_returns_none_for_no_match(self, tmp_path: Path):
        import re

        session = _gptme_session(tmp_path, [("user", "hello world")])
        result = _search_path(session, re.compile("xyz"))
        assert result is None

    def test_returns_result_for_match(self, tmp_path: Path):
        import re

        session = _gptme_session(tmp_path, [("assistant", "module not found error")])
        result = _search_path(session, re.compile("module not found", re.IGNORECASE))
        assert result is not None
        assert result.hit_count == 1
        assert result.harness == "gptme"

    def test_counts_multiple_hits_in_same_session(self, tmp_path: Path):
        import re

        session = _gptme_session(
            tmp_path,
            [
                ("user", "error: module not found"),
                (
                    "assistant",
                    "I see the module not found issue. The module not found is because...",
                ),
            ],
        )
        result = _search_path(session, re.compile("module not found", re.IGNORECASE))
        assert result is not None
        assert result.hit_count == 3

    def test_returns_none_for_unreadable_file(self, tmp_path: Path):
        import re

        bad_path = tmp_path / "nonexistent"
        result = _search_path(bad_path, re.compile("test"))
        assert result is None

    def test_extracts_snippets(self, tmp_path: Path):
        import re

        session = _gptme_session(tmp_path, [("assistant", "The CORS bug was fixed")])
        result = _search_path(session, re.compile("cors bug", re.IGNORECASE))
        assert result is not None
        assert len(result.snippets) == 1
        assert "CORS bug" in result.snippets[0].text

    def test_limits_snippets_to_max(self, tmp_path: Path):
        import re

        messages = [("user", f"hit number {i}: target word here") for i in range(10)]
        session = _gptme_session(tmp_path, messages)
        result = _search_path(session, re.compile("target word", re.IGNORECASE))
        assert result is not None
        assert len(result.snippets) <= 3  # MAX_SNIPPETS_PER_SESSION


# ---------------------------------------------------------------------------
# Integration tests: search_sessions
# ---------------------------------------------------------------------------


class TestSearchSessions:
    def test_returns_empty_when_no_sessions(self, tmp_path: Path):
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("anything")
        assert results == []

    def test_finds_gptme_session(self, tmp_path: Path):
        session = _gptme_session(tmp_path, [("assistant", "module not found error")])
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("module not found")
        assert len(results) == 1
        assert results[0].harness == "gptme"

    def test_finds_cc_session(self, tmp_path: Path):
        cc = _cc_session(tmp_path, "The CORS bug was fixed")
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[cc]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("CORS bug")
        assert len(results) == 1
        assert results[0].harness == "claude-code"

    def test_case_insensitive_by_default(self, tmp_path: Path):
        session = _gptme_session(tmp_path, [("assistant", "Module Not Found")])
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("module not found")
        assert len(results) == 1

    def test_case_sensitive_misses_different_case(self, tmp_path: Path):
        session = _gptme_session(tmp_path, [("assistant", "Module Not Found")])
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("module not found", case_sensitive=True)
        assert len(results) == 0

    def test_case_sensitive_finds_exact_match(self, tmp_path: Path):
        session = _gptme_session(tmp_path, [("assistant", "module not found")])
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("module not found", case_sensitive=True)
        assert len(results) == 1

    def test_respects_max_results(self, tmp_path: Path):
        sessions = [
            _gptme_session(tmp_path / f"s{i}", [("user", "target query")]) for i in range(5)
        ]
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=sessions),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("target query", max_results=3)
        assert len(results) <= 3

    def test_harness_filter_gptme_only(self, tmp_path: Path):
        gptme = _gptme_session(tmp_path / "gptme", [("user", "target")])
        cc = _cc_session(tmp_path / "cc", "target")
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[gptme]) as mock_g,
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[cc]) as mock_c,
        ):
            results = search_sessions("target", harness="gptme")
        mock_g.assert_called_once()
        mock_c.assert_not_called()
        assert all(r.harness == "gptme" for r in results)

    def test_harness_filter_cc_only(self, tmp_path: Path):
        gptme = _gptme_session(tmp_path / "gptme", [("user", "target")])
        cc = _cc_session(tmp_path / "cc", "target")
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[gptme]) as mock_g,
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[cc]) as mock_c,
        ):
            search_sessions("target", harness="claude-code")
        mock_g.assert_not_called()
        mock_c.assert_called_once()

    def test_sorts_by_recency(self, tmp_path: Path):
        old_session = _gptme_session(
            tmp_path / "old", [("user", "target")], ts_base="2026-01-01T10:00:00+00:00"
        )
        new_session = _gptme_session(
            tmp_path / "new", [("user", "target")], ts_base="2026-06-01T10:00:00+00:00"
        )
        with (
            patch(
                "gptme_sessions.search.discover_gptme_sessions",
                return_value=[old_session, new_session],
            ),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("target")
        assert len(results) == 2
        assert results[0].started_at > results[1].started_at  # type: ignore[operator]

    def test_skips_nonexistent_paths(self, tmp_path: Path):
        bad = tmp_path / "does_not_exist"
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[bad]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("anything")
        assert results == []


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestSearchCLI:
    def test_search_command_exists(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["search", "--help"])
        assert result.exit_code == 0
        assert "query" in result.output.lower() or "QUERY" in result.output

    def test_search_returns_no_sessions_message(self, tmp_path: Path):
        runner = CliRunner()
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "nonexistent-xyz-query"])
        assert result.exit_code == 0
        assert "No sessions found" in result.output

    def test_search_outputs_json(self, tmp_path: Path):
        session = _gptme_session(tmp_path, [("assistant", "target found here")])
        runner = CliRunner()
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "target", "--json"])
        assert result.exit_code == 0
        # Strip any progress/status lines before the JSON array
        json_start = result.output.index("[")
        data = json.loads(result.output[json_start:])
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["hit_count"] == 1
        assert "snippets" in data[0]
        assert "summary" in data[0]

    def test_search_shows_summary_in_text_output(self, tmp_path: Path):
        """Summary line should appear in text output when the session has one."""
        session = _gptme_session(
            tmp_path,
            [("user", "Fix the broken auth middleware so tokens are validated correctly")],
        )
        runner = CliRunner()
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "auth"])
        assert result.exit_code == 0
        assert "Fix the broken auth middleware" in result.output

    def test_search_no_snippets_flag(self, tmp_path: Path):
        session = _gptme_session(tmp_path, [("assistant", "target found here")])
        runner = CliRunner()
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "target", "--no-snippets"])
        assert result.exit_code == 0
        assert "target found here" not in result.output

    def test_search_no_snippets_still_shows_summary(self, tmp_path: Path):
        """Summary is a session description, not a snippet; --no-snippets must not hide it."""
        user_msg = "Please fix the broken authentication middleware in the login flow."
        session = _gptme_session(
            tmp_path,
            [("user", user_msg), ("assistant", "target match is here in the response")],
        )
        runner = CliRunner()
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[session]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "target", "--no-snippets"])
        assert result.exit_code == 0
        # The snippet text must be hidden
        assert "target match is here in the response" not in result.output
        # But the summary (first user message) must still appear
        assert "Please fix the broken authentication middleware" in result.output

    def test_search_harness_choice(self, tmp_path: Path):
        runner = CliRunner()
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "test", "--harness", "gptme"])
        assert result.exit_code == 0

    def test_search_invalid_harness_rejected(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["search", "test", "--harness", "invalid-harness"])
        assert result.exit_code != 0

    def test_search_file_filter_in_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["search", "--help"])
        assert result.exit_code == 0
        assert "--file" in result.output

    def test_search_file_filter_narrows_results(self, tmp_path: Path):
        session_with_file = _gptme_session(
            tmp_path / "with",
            [("assistant", "target found, editing /src/mymodule.py now")],
        )
        session_without_file = _gptme_session(
            tmp_path / "without",
            [("assistant", "target found, but no file reference")],
        )
        runner = CliRunner()
        with (
            patch(
                "gptme_sessions.search.discover_gptme_sessions",
                return_value=[session_with_file, session_without_file],
            ),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            result = runner.invoke(cli, ["search", "target", "--file", "/src/mymodule.py"])
        assert result.exit_code == 0
        assert "1 session(s)" in result.output


# ---------------------------------------------------------------------------
# Unit tests: _search_path with file_pattern
# ---------------------------------------------------------------------------


class TestSearchPathFileFilter:
    def test_returns_none_when_file_not_mentioned(self, tmp_path: Path):
        import re

        session = _gptme_session(tmp_path, [("assistant", "some content without the file")])
        file_pattern = re.compile(re.escape("/src/mymodule.py"), re.IGNORECASE)
        result = _search_path(session, re.compile("content"), file_pattern)
        assert result is None

    def test_returns_result_when_file_mentioned(self, tmp_path: Path):
        import re

        session = _gptme_session(
            tmp_path, [("assistant", "editing /src/mymodule.py to fix the bug")]
        )
        file_pattern = re.compile(re.escape("/src/mymodule.py"), re.IGNORECASE)
        result = _search_path(session, re.compile("fix", re.IGNORECASE), file_pattern)
        assert result is not None
        assert result.hit_count == 1

    def test_requires_both_query_and_file_to_match(self, tmp_path: Path):
        import re

        session = _gptme_session(
            tmp_path,
            [
                ("assistant", "the file /src/mymodule.py exists but no query word here"),
            ],
        )
        file_pattern = re.compile(re.escape("/src/mymodule.py"), re.IGNORECASE)
        result = _search_path(session, re.compile("notfound"), file_pattern)
        assert result is None

    def test_matches_file_path_from_tool_input(self, tmp_path: Path):
        import re

        transcript = SessionTranscript(
            schema_version=1,
            session_id="abc123",
            harness="claude-code",
            trajectory_path=str(tmp_path / "abc123.jsonl"),
            started_at="2026-03-01T10:00:00+00:00",
            messages=[
                NormalizedMessage(role="user", content="please fix the auth bug"),
                NormalizedMessage(
                    role="assistant",
                    content="",
                    tool_name="Read",
                    tool_input={"path": "/src/auth.py"},
                ),
            ],
        )
        file_pattern = re.compile(re.escape("/src/auth.py"), re.IGNORECASE)
        with patch("gptme_sessions.search.read_transcript", return_value=transcript):
            result = _search_path(tmp_path / "abc123.jsonl", re.compile("auth bug"), file_pattern)
        assert result is not None
        assert result.hit_count == 1


# ---------------------------------------------------------------------------
# Integration tests: search_sessions with file_path
# ---------------------------------------------------------------------------


class TestSearchSessionsFileFilter:
    def test_file_filter_excludes_sessions_without_file(self, tmp_path: Path):
        session_with = _gptme_session(
            tmp_path / "with",
            [("assistant", "worked on /src/auth.py")],
        )
        session_without = _gptme_session(
            tmp_path / "without",
            [("assistant", "worked on unrelated things")],
        )
        with (
            patch(
                "gptme_sessions.search.discover_gptme_sessions",
                return_value=[session_with, session_without],
            ),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("worked", file_path="/src/auth.py")
        assert len(results) == 1
        assert results[0].path == str(session_with)

    def test_file_filter_none_returns_all_matches(self, tmp_path: Path):
        session_a = _gptme_session(tmp_path / "a", [("assistant", "fix the bug")])
        session_b = _gptme_session(tmp_path / "b", [("assistant", "fix the config")])
        with (
            patch(
                "gptme_sessions.search.discover_gptme_sessions",
                return_value=[session_a, session_b],
            ),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("fix", file_path=None)
        assert len(results) == 2

    def test_file_filter_matches_cc_tool_input(self, tmp_path: Path):
        cc = _cc_tool_use_session(
            tmp_path,
            user_text="fix the auth bug",
            tool_input={"path": "/src/auth.py"},
        )
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[cc]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
        ):
            results = search_sessions("auth bug", file_path="/src/auth.py")
        assert len(results) == 1
        assert results[0].harness == "claude-code"


# ---------------------------------------------------------------------------
# Scan without an index: agy (gptme/gptme-contrib#4167)
# ---------------------------------------------------------------------------

AGY_SID = "11111111-2222-4333-8444-555555555555"


def _agy_transcript(brain: Path, content: str, sid: str = AGY_SID) -> Path:
    logs = brain / sid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    path = logs / "transcript.jsonl"
    path.write_text(
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": created,
                "content": content,
            }
        )
        + "\n"
    )
    return path


class TestSearchSessionsAgy:
    def test_scan_finds_agy_session(self, tmp_path: Path, monkeypatch):
        brain = tmp_path / "brain"
        path = _agy_transcript(brain, "fix the walrus parser")
        monkeypatch.setenv("AGY_BRAIN_DIR", str(brain))
        results = search_sessions("walrus", harness="agy")
        assert [r.path for r in results] == [str(path)]
        assert results[0].harness == "agy"
        assert results[0].session_id == AGY_SID

    def test_scan_without_harness_includes_agy(self, tmp_path: Path, monkeypatch):
        brain = tmp_path / "brain"
        _agy_transcript(brain, "fix the walrus parser")
        monkeypatch.setenv("AGY_BRAIN_DIR", str(brain))
        with (
            patch("gptme_sessions.search.discover_gptme_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_cc_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_codex_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_copilot_sessions", return_value=[]),
            patch("gptme_sessions.search.discover_pi_sessions", return_value=[]),
        ):
            results = search_sessions("walrus")
        assert [r.harness for r in results] == ["agy"]

    def test_cli_search_without_index_finds_agy(self, tmp_path: Path, monkeypatch):
        brain = tmp_path / "brain"
        _agy_transcript(brain, "fix the walrus parser")
        monkeypatch.setenv("AGY_BRAIN_DIR", str(brain))
        monkeypatch.setenv("GPTME_SESSIONS_INDEX", str(tmp_path / "no-index.sqlite"))
        out = CliRunner().invoke(cli, ["search", "walrus", "--harness", "agy"])
        assert out.exit_code == 0, out.output
        assert AGY_SID in out.output
