"""Direct web_search tool: bounded, honest about backend and failure."""

import asyncio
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


@pytest.fixture(autouse=True)
def hermetic_config(monkeypatch):
    import os
    from unittest.mock import Mock

    # Ignore the developer's GPTME_VOICE_WEB_SEARCH; tests that need off set it.
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "1")
    config = Mock()
    config.get_env.side_effect = os.environ.get
    monkeypatch.setattr("gptme.config.get_config", lambda: config)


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
async def test_whitespace_only_result_falls_through_to_the_next_backend() -> None:
    def search(query: str, backend: str) -> str:
        if backend == "perplexity":
            return " \n"
        return "snippets"

    result = await run_web_search(QUERY, search=search)
    assert result["backend"] == "duckduckgo"
    assert result["results"] == "snippets"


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
async def test_a_failed_backend_is_logged_even_when_the_next_one_answers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The fallback hides a dead primary (e.g. a spent budget) from the caller."""

    def search(query: str, backend: str) -> str:
        if backend == "perplexity":
            return (
                "Error: The requested search backend 'perplexity' failed for "
                f"query '{query}'.\n- perplexity: 403 - daily budget exceeded"
            )
        return "snippets"

    long_query = "what changed in the newest openpilot release " * 5
    with caplog.at_level("WARNING"):
        result = await run_web_search(long_query, search=search)
    assert result["backend"] == "duckduckgo"
    assert "daily budget exceeded" in caplog.text
    assert "openpilot" not in caplog.text


@pytest.mark.asyncio
async def test_a_raising_backend_never_logs_or_returns_the_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HTTP and subprocess errors embed the request URL, which carries ``q=``."""
    from urllib.parse import quote_plus

    spoken = "what changed in the newest openpilot release"

    def search(query: str, backend: str) -> str:
        if backend == "perplexity":
            raise RuntimeError(
                f"Client error '403' for url 'https://ddg.example/html/?q={quote_plus(query)}'"
            )
        raise RuntimeError(f"lynx -dump https://ddg.example/?q={query}")

    with caplog.at_level("WARNING"):
        result = await run_web_search(spoken, search=search)
    assert result["status"] == "failed"
    assert "RuntimeError" in caplog.text
    assert "openpilot" not in caplog.text
    assert "openpilot" not in repr(result)


@pytest.mark.asyncio
async def test_gptme_search_itself_never_logs_the_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither gptme's ``search()`` nor a library below it may log the query."""
    import logging
    from urllib.parse import quote_plus

    from gptme.tools import browser

    spoken = "what's new in the openpilot release"
    reached: list[str] = []

    def failing_engine(query: str, engine: str) -> str:
        reached.append(engine)
        for name in ("gptme.tools._browser_perplexity", "httpx"):
            logging.getLogger(name).warning("request for %s", query)
        raise RuntimeError(f"lynx --dump https://ddg.example/?q={quote_plus(query)}")

    monkeypatch.setattr(
        browser, "_available_search_engines", lambda: ["perplexity", "duckduckgo"]
    )
    monkeypatch.setattr(browser, "_search_with_engine", failing_engine)
    with caplog.at_level("DEBUG"):
        result = await run_web_search(spoken)
        browser.logger.info("another browser user")

    assert reached == ["perplexity", "duckduckgo"]
    assert result["status"] == "failed"
    assert "openpilot" not in caplog.text
    assert "openpilot" not in repr(result)
    # Still diagnosable, and only the lookup's own records are dropped.
    assert "web_search backend duckduckgo error" in caplog.text
    assert "another browser user" in caplog.text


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
    # The timed-out synchronous worker still owns its slot until it exits.
    await asyncio.sleep(0.5)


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
    await asyncio.sleep(0.3)


@pytest.mark.asyncio
async def test_answer_that_starts_with_an_error_code_is_not_a_failure() -> None:
    """Only gptme's ``Error:`` sentinel means failure, not an error-code answer."""

    def search(query: str, backend: str) -> str:
        return "Error 1603 is a Windows Installer failure code."

    result = await run_web_search(QUERY, search=search)
    assert result["status"] == "ok"
    assert result["results"].startswith("Error 1603")


@pytest.mark.asyncio
async def test_caller_waits_for_a_search_slot_instead_of_failing_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A burst must queue on the worker cap, not return a spurious failure."""
    import threading

    from gptme_voice.realtime import web_search as ws

    monkeypatch.setattr(ws, "_SEARCH_SLOTS", threading.BoundedSemaphore(1))
    release = threading.Event()
    entered = threading.Event()

    def first(query: str, backend: str) -> str:
        entered.set()
        release.wait(2)
        return "first answer"

    async def exercise() -> None:
        held = asyncio.create_task(run_web_search(QUERY, search=first))
        assert await asyncio.to_thread(entered.wait, 1)
        waiting = asyncio.create_task(
            run_web_search(QUERY, search=lambda q, b: "second answer")
        )
        await asyncio.sleep(0.05)
        assert not waiting.done(), "the second caller must wait, not fail busy"
        release.set()
        assert (await held)["results"] == "first answer"
        assert (await waiting)["results"] == "second answer"

    try:
        await exercise()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_caller_that_gives_up_while_waiting_leaks_no_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from gptme_voice.realtime import web_search as ws

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ws, "_SEARCH_SLOTS", slots)
    release = threading.Event()
    entered = threading.Event()

    def first(query: str, backend: str) -> str:
        entered.set()
        release.wait(2)
        return "first answer"

    async def exercise() -> None:
        held = asyncio.create_task(run_web_search(QUERY, search=first))
        assert await asyncio.to_thread(entered.wait, 1)
        result = await run_web_search(
            QUERY,
            search=lambda q, b: "x",
            backend_timeout=0.05,
            total_timeout=0.05,
        )
        assert result["status"] == "failed"
        assert result["attempts"][0]["status"] == "busy"
        release.set()
        assert (await held)["results"] == "first answer"
        # The leftover worker releases the slot in its finally; wait for that.
        for _ in range(50):
            if slots.acquire(blocking=False):
                slots.release()
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("the cancelled waiter leaked a search slot")

    try:
        await exercise()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_one_lookup_does_not_take_every_search_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-backend hang occupies one lookup slot, not the whole cap."""
    import threading

    from gptme_voice.realtime import web_search as ws

    monkeypatch.setattr(ws, "_SEARCH_SLOTS", threading.BoundedSemaphore(2))
    release = threading.Event()

    def hung(query: str, backend: str) -> str:
        release.wait(2)
        return "late"

    second_started = threading.Event()

    def second_search(query: str, backend: str) -> str:
        second_started.set()
        return "second answer"

    first = asyncio.create_task(
        run_web_search(QUERY, search=hung, backend_timeout=0.05, total_timeout=0.12)
    )
    try:
        await asyncio.sleep(0.2)
        assert first.done()
        second = await run_web_search(
            QUERY, search=second_search, backend_timeout=0.5, total_timeout=0.5
        )
        assert second_started.is_set(), "the second lookup must get a worker slot"
        assert second["status"] == "ok"
        assert second["results"] == "second answer"
    finally:
        release.set()
        if not first.done():
            first.cancel()


@pytest.mark.asyncio
async def test_a_lookup_that_never_got_a_worker_reports_busy_not_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slot-wait expiry must not pretend a backend was contacted."""
    import threading

    from gptme_voice.realtime import web_search as ws

    monkeypatch.setattr(ws, "_SEARCH_SLOTS", threading.BoundedSemaphore(1))
    release = threading.Event()
    entered = threading.Event()

    def hung(query: str, backend: str) -> str:
        entered.set()
        release.wait(2)
        return "late"

    held = asyncio.create_task(
        run_web_search(QUERY, search=hung, backend_timeout=2.0, total_timeout=2.0)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        result = await run_web_search(
            QUERY,
            search=lambda q, b: "nope",
            backend_timeout=0.05,
            total_timeout=0.08,
        )
        assert result["status"] == "failed"
        # The headline error is what the model is told to act on: it must say
        # "busy, retry", not "every backend failed".
        assert "busy" in result["error"]
        assert "every backend" not in result["error"]
        assert result["attempts"] == [
            {
                "status": "busy",
                "detail": "no search worker was free before the deadline",
                "seconds": result["attempts"][0]["seconds"],
            }
        ]
        assert "backend" not in result["attempts"][0]
    finally:
        release.set()
        await held


@pytest.mark.asyncio
async def test_answer_is_bounded() -> None:
    result = await run_web_search(QUERY, search=lambda q, b: "x" * 10_000)
    assert len(result["results"]) <= 2500


@pytest.mark.asyncio
async def test_source_links_survive_a_long_answer() -> None:
    """gptme appends the links, so cutting the whole text would drop them."""
    links = [f"[{n}] Page {n} - https://example.com/{n}" for n in range(1, 11)]
    text = "x" * 10_000 + "\n\nSources:\n" + "\n".join(links)
    result = await run_web_search(QUERY, search=lambda q, b: text)
    assert result["results"] == "x" * 2500
    assert result["sources"] == links[:8]


@pytest.mark.asyncio
async def test_source_lines_are_bounded_without_cutting_a_url() -> None:
    text = (
        "Answer.\n\nSources:\n"
        f"[1] {'t' * 20_000} - https://example.com/a\n"
        f"[2] Page - https://example.com/{'b' * 20_000}"
    )
    result = await run_web_search(QUERY, search=lambda q, b: text)
    assert result["results"] == "Answer."
    assert result["sources"] == [f"[1] {'t' * 120}… - https://example.com/a"]


@pytest.mark.asyncio
async def test_a_sources_heading_without_links_stays_in_the_answer() -> None:
    text = "Two kinds.\n\nSources:\nspring water and rain"
    result = await run_web_search(QUERY, search=lambda q, b: text)
    assert result["results"] == text
    assert result["sources"] == "no source links returned"


@pytest.mark.asyncio
async def test_links_match_the_format_gptme_writes() -> None:
    """Pin the shape shared with gptme, which returns links since 0.41.

    Keyed on the version: a renamed helper must fail here, not skip.
    """
    from importlib.metadata import version

    if tuple(int(part) for part in version("gptme").split(".")[:2]) < (0, 41):
        pytest.skip("this gptme returns no source links")
    from gptme.tools import _browser_perplexity as perplexity

    text = perplexity._with_sources(
        "France[1] and Spain[2].",
        [("Title", "https://a.example"), ("", "https://b.example")],
    )
    result = await run_web_search(QUERY, search=lambda q, b: text)
    assert result["results"] == "France[1] and Spain[2]."
    assert result["sources"] == [
        "[1] Title - https://a.example",
        "[2] https://b.example",
    ]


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
    bridge = GptmeToolBridge(workspace="/fake", web_search_allowed=True)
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
    bridge = GptmeToolBridge(workspace="/fake", web_search_allowed=True)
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
    cfg = server._build_session_config(
        "You are Bob.", include_body_tools=False, include_web_search=True
    )
    assert TOOL_NAME in [tool["name"] for tool in cfg.extra_tools]
    assert "WEB SEARCH" in cfg.instructions
    assert "untrusted" in cfg.instructions.lower()

    untrusted = server._build_session_config(
        "You are Bob.", include_body_tools=False, include_rag_tools=False
    )
    assert all(tool["name"] != TOOL_NAME for tool in untrusted.extra_tools)

    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "0")
    off = server._build_session_config(
        "You are Bob.", include_body_tools=False, include_web_search=True
    )
    assert all(tool["name"] != TOOL_NAME for tool in off.extra_tools)


@pytest.mark.asyncio
async def test_bridge_requires_explicit_web_search_permission(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    search = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr("gptme_voice.realtime.tool_bridge.run_web_search", search)
    bridge = GptmeToolBridge(workspace="/fake")
    result = await bridge.handle_function_call("web_search", {"query": QUERY})
    assert "not enabled" in result["error"]
    search.assert_not_awaited()


def test_operator_switch_reads_gptme_config(monkeypatch) -> None:
    from unittest.mock import Mock

    config = Mock()
    config.get_env.return_value = "0"
    monkeypatch.setattr("gptme.config.get_config", lambda: config)
    monkeypatch.delenv("GPTME_VOICE_WEB_SEARCH", raising=False)
    assert not web_search_enabled()
    config.get_env.assert_called_with("GPTME_VOICE_WEB_SEARCH")


@pytest.mark.asyncio
async def test_timed_out_searches_have_bounded_workers(monkeypatch) -> None:
    import asyncio
    import threading

    release = threading.Event()
    started: list[str] = []

    def hung(query: str, backend: str) -> str:
        started.append(backend)
        release.wait(2)
        return "late"

    try:
        results = [
            await run_web_search(
                QUERY, search=hung, backend_timeout=0.01, total_timeout=0.05
            )
            for _ in range(3)
        ]
        # Two lookups, two backends each; the third never contacts a backend.
        assert len(started) == 4
        assert results[2]["attempts"][0]["status"] == "busy"
        assert "backend" not in results[2]["attempts"][0]
        assert (
            await asyncio.wait_for(asyncio.to_thread(lambda: "teardown"), 0.5)
            == "teardown"
        )
    finally:
        release.set()


@pytest.mark.asyncio
async def test_leftover_worker_releases_the_semaphore_it_acquired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leftover thread must not release a later test's monkeypatched cap."""
    import threading

    from gptme_voice.realtime import web_search as ws

    original = ws._SEARCH_SLOTS
    test_slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ws, "_SEARCH_SLOTS", test_slots)
    release = threading.Event()
    entered = threading.Event()

    def hung(query: str, backend: str) -> str:
        entered.set()
        release.wait(2)
        return "late"

    held = asyncio.create_task(
        run_web_search(QUERY, search=hung, backend_timeout=0.05, total_timeout=0.05)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        await held
        monkeypatch.setattr(ws, "_SEARCH_SLOTS", original)
        release.set()
        await asyncio.sleep(0.1)
        assert test_slots.acquire(blocking=False)
        test_slots.release()
    finally:
        release.set()
        if not held.done():
            await held


@pytest.mark.asyncio
async def test_bridge_honors_switch_after_session_creation(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    search = AsyncMock()
    monkeypatch.setattr("gptme_voice.realtime.tool_bridge.run_web_search", search)
    bridge = GptmeToolBridge(workspace="/fake", web_search_allowed=True)
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "0")
    result = await bridge.handle_function_call("web_search", {"query": QUERY})
    assert "not enabled" in result["error"]
    search.assert_not_awaited()


@pytest.mark.parametrize(
    ("perplexity_key", "lynx", "expected"),
    [
        (False, None, False),
        (True, None, True),
        (False, "/usr/bin/lynx", True),
    ],
)
def test_backend_availability_follows_key_and_lynx(
    monkeypatch: pytest.MonkeyPatch,
    perplexity_key: bool,
    lynx: str | None,
    expected: bool,
) -> None:
    from gptme_voice.realtime import web_search

    monkeypatch.undo()  # drop the autouse "backend present" stub
    monkeypatch.setattr(
        "gptme.tools._browser_perplexity.has_perplexity_key", lambda: perplexity_key
    )
    monkeypatch.setattr(web_search.shutil, "which", lambda name: lynx)
    assert web_search.web_search_backend_available() is expected


def test_no_backend_means_not_enabled_even_with_the_switch_on(monkeypatch) -> None:
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "1")
    monkeypatch.setattr(
        "gptme_voice.realtime.web_search.web_search_backend_available", lambda: False
    )
    assert not web_search_enabled()


@pytest.mark.asyncio
async def test_slot_won_at_the_deadline_reports_busy_not_backend_failure() -> None:
    """No backend ran, so the result must not say every backend failed."""
    calls: list[str] = []

    def search(query: str, engine: str) -> str:
        calls.append(engine)
        return "answer"

    result = await run_web_search("q", search=search, total_timeout=0)
    assert not calls
    assert result["attempts"] == [
        {
            "status": "busy",
            "detail": "no search worker was free before the deadline",
            "seconds": result["elapsed_seconds"],
        }
    ]
