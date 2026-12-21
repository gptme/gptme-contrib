"""Direct web_search tool: bounded, honest about backend and failure."""

import time
from pathlib import Path

import pytest
from gptme_voice.realtime.tool_bridge import GptmeToolBridge
from gptme_voice.realtime.web_search import (
    TOOL_NAME,
    run_web_search,
    web_search_enabled,
    web_search_tool_schema,
)

QUERY = "comma.ai openpilot 1.0 release"


@pytest.mark.asyncio
async def test_first_backend_answer_is_returned_with_its_name() -> None:
    calls: list[tuple[str, str]] = []

    def search(query: str, backend: str) -> str:
        calls.append((query, backend))
        return "openpilot 1.0 ships end-to-end driving.[1]"

    result = await run_web_search(f"  {QUERY} ", search=search)
    assert calls == [(QUERY, "perplexity")]
    assert result["status"] == "ok"
    assert result["backend"] == "perplexity"
    assert result["results"] == "openpilot 1.0 ships end-to-end driving.[1]"
    assert "no source links" in result["sources"]


@pytest.mark.asyncio
async def test_error_text_falls_through_to_the_next_backend() -> None:
    def search(query: str, backend: str) -> str:
        if backend == "perplexity":
            return "Error: Perplexity search failed: boom"
        return "snippets"

    result = await run_web_search(QUERY, search=search)
    assert result["backend"] == "duckduckgo"
    assert result["results"] == "snippets"


@pytest.mark.asyncio
async def test_every_backend_failing_reports_each_attempt() -> None:
    def search(query: str, backend: str) -> str:
        if backend == "perplexity":
            raise RuntimeError("no key")
        return "Error: Google detected automated access"

    result = await run_web_search(QUERY, search=search)
    assert result["status"] == "failed"
    assert "results" not in result
    assert [(a["backend"], a["status"]) for a in result["attempts"]] == [
        ("perplexity", "error"),
        ("duckduckgo", "error"),
    ]
    assert "RuntimeError: no key" in result["attempts"][0]["detail"]
    assert "Google detected" in result["attempts"][1]["detail"]


@pytest.mark.asyncio
async def test_a_hung_backend_times_out_and_the_next_one_answers() -> None:
    def search(query: str, backend: str) -> str:
        if backend == "perplexity":
            time.sleep(0.5)
            return "late"
        return "fallback answer"

    started = time.monotonic()
    result = await run_web_search(QUERY, search=search, backend_timeout=0.05)
    assert time.monotonic() - started < 0.4
    assert result["backend"] == "duckduckgo"


@pytest.mark.asyncio
async def test_total_budget_stops_further_backends() -> None:
    def search(query: str, backend: str) -> str:
        time.sleep(0.3)
        return "late"

    result = await run_web_search(
        QUERY, search=search, backend_timeout=0.05, total_timeout=0.04
    )
    assert result["status"] == "failed"
    assert [a["status"] for a in result["attempts"]] == ["timeout"]


@pytest.mark.asyncio
async def test_answer_is_bounded() -> None:
    result = await run_web_search(QUERY, search=lambda q, b: "x" * 10_000)
    assert len(result["results"]) <= 2500


def test_schema_requires_a_query() -> None:
    schema = web_search_tool_schema()
    assert schema["name"] == TOOL_NAME == "web_search"
    assert schema["parameters"]["required"] == ["query"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, True), ("1", True), ("0", False), ("off", False), ("false", False)],
)
def test_operator_switch(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool
) -> None:
    if value is None:
        monkeypatch.delenv("GPTME_VOICE_WEB_SEARCH", raising=False)
    else:
        monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", value)
    assert web_search_enabled() is expected


@pytest.mark.asyncio
async def test_bridge_dispatches_and_archives_without_the_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def fake(query: str) -> dict:
        seen.append(query)
        return {"status": "ok", "backend": "perplexity", "results": "secret answer"}

    monkeypatch.setattr("gptme_voice.realtime.tool_bridge.run_web_search", fake)
    bridge = GptmeToolBridge(workspace="/fake")
    result = await bridge.handle_function_call("web_search", {"query": QUERY})
    assert result["results"] == "secret answer"
    assert seen == [QUERY]
    receipt = bridge.get_tool_calls()[-1]
    assert receipt["name"] == "web_search"
    assert receipt["status"] == "ok"
    assert QUERY not in str(receipt)
    assert "secret answer" not in str(receipt)


@pytest.mark.asyncio
async def test_bridge_rejects_a_blank_query() -> None:
    bridge = GptmeToolBridge(workspace="/fake")
    assert await bridge.handle_function_call("web_search", {"query": "  "}) == {
        "error": "No query provided"
    }


def test_session_config_advertises_web_search_for_trusted_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    monkeypatch.delenv("GPTME_VOICE_WEB_SEARCH", raising=False)
    from gptme_voice.realtime.server import VoiceServer

    server = VoiceServer(workspace=str(tmp_path))
    cfg = server._build_session_config("You are Bob.", include_body_tools=False)
    assert TOOL_NAME in [tool["name"] for tool in cfg.extra_tools]
    assert "WEB SEARCH" in cfg.instructions

    untrusted = server._build_session_config(
        "You are Bob.", include_body_tools=False, include_rag_tools=False
    )
    assert all(tool["name"] != TOOL_NAME for tool in untrusted.extra_tools)

    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "0")
    off = server._build_session_config("You are Bob.", include_body_tools=False)
    assert all(tool["name"] != TOOL_NAME for tool in off.extra_tools)
