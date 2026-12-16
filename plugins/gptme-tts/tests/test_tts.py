import asyncio
import importlib
import sys
import types
from unittest.mock import MagicMock, patch

import pytest


def _has_gptme():
    try:
        import gptme  # noqa: F401

        return True
    except ImportError:
        return False


def test_tool_spec():
    """Test that the tool spec is properly defined."""
    from gptme_tts.tts import tool

    assert tool.name == "tts"
    assert tool.desc
    assert tool.functions
    assert tool.hooks


def test_split_text_single_sentence():
    from gptme_tts.tts import split_text

    assert split_text("Hello, world!") == ["Hello, world!"]


def test_split_text_multiple_sentences():
    from gptme_tts.tts import split_text

    assert split_text("Hello, world! I'm Bob") == ["Hello, world!", "I'm Bob"]


def test_split_text_decimals():
    from gptme_tts.tts import split_text

    result = split_text("0.5x")
    assert result == ["0.5x"]


def test_split_text_numbers_before_punctuation():
    from gptme_tts.tts import split_text

    assert split_text("The dog was 12. The cat was 3.") == [
        "The dog was 12.",
        "The cat was 3.",
    ]


def test_split_text_paragraphs():
    from gptme_tts.tts import split_text

    assert split_text(
        """
Text without punctuation

Another paragraph
"""
    ) == ["Text without punctuation", "", "Another paragraph"]


def test_join_short_sentences():
    from gptme_tts.tts import join_short_sentences

    # Test basic sentence joining
    sentences: list[str] = ["Hello.", "World."]
    result = join_short_sentences(sentences, min_length=100)
    assert result == ["Hello. World."]

    # Test with min_length to force splits
    sentences = ["One two", "three four", "five."]
    result = join_short_sentences(sentences, min_length=10)
    assert result == ["One two three four five."]

    # Test with max_length to limit combining
    result = join_short_sentences(sentences, min_length=10, max_length=20)
    assert result == ["One two three four", "five."]

    # Test with empty lines (should preserve paragraph breaks)
    sentences = ["Hello.", "", "World."]
    result = join_short_sentences(sentences, min_length=100)
    assert result == ["Hello.", "", "World."]

    # Test with multiple sentences and punctuation
    sentences = ["First.", "Second!", "Third?", "Fourth."]
    result = join_short_sentences(sentences, min_length=100)
    assert result == ["First. Second! Third? Fourth."]


def test_split_text_lists():
    from gptme_tts.tts import split_text

    assert split_text(
        """
- Test
- Test2
"""
    ) == ["- Test", "- Test2"]

    # Markdown list (numbered)
    assert split_text(
        """
1. Test.
2. Test2
"""
    ) == ["1. Test.", "2. Test2"]

    # We can strip trailing punctuation from list items
    assert [
        part.strip()
        for part in split_text(
            """
1. Test.
2. Test2.
"""
        )
    ] == ["1. Test", "2. Test2"]

    # Replace asterisk lists with dashes
    assert split_text(
        """
* Test
* Test2
"""
    ) == ["- Test", "- Test2"]


def test_clean_for_speech():
    from gptme_tts.tts import (
        _strip_at_tool_calls,
        re_thinking,
        re_tool_use,
        re_tool_use_at_start,
        re_tool_use_xml,
    )

    # complete
    assert re_thinking.search("<thinking>thinking</thinking>")
    assert re_tool_use.search("```tool\ncontents\n```")

    # with arg
    assert re_tool_use.search("```save ~/path_to/test-file1.txt\ncontents\n```")

    # with `text` contents
    assert re_tool_use.search("```file.md\ncontents with `code` string\n```")

    # incomplete
    assert re_thinking.search("\n<thinking>thinking")
    assert re_tool_use.search("```savefile.txt\ncontents")

    # make sure spoken content is correct
    assert (
        re_tool_use.sub("", "Using tool\n```tool\ncontents\n```").strip()
        == "Using tool"
    )
    assert re_tool_use.sub("", "```tool\ncontents\n```\nRan tool").strip() == "Ran tool"

    # xml-format tool calls
    xml_block = "<tool-use>\n<shell>\nls -la\n</shell>\n</tool-use>"
    assert re_tool_use_xml.search(xml_block)
    assert (
        re_tool_use_xml.sub("", f"Before.\n{xml_block}\nAfter.").strip()
        == "Before.\n\nAfter."
    )

    # @tool-format calls
    at_block = '@shell: {\n  "command": "ls"\n}'
    assert re_tool_use_at_start.search(at_block)
    assert (
        _strip_at_tool_calls(f"Before.\n{at_block}\nAfter.").strip()
        == "Before.\n\nAfter."
    )

    # @tool-format with call id
    at_id_block = '@shell(abc123): {\n  "command": "ls"\n}'
    assert re_tool_use_at_start.search(at_id_block)

    # clean_for_speech strips all three formats
    # (internal whitespace is not collapsed here; split_text/join handles that downstream)
    from gptme_tts.tts import clean_for_speech

    result_xml = clean_for_speech(f"Hello.\n{xml_block}\nDone.")
    assert "Hello." in result_xml and "Done." in result_xml
    assert "<tool-use>" not in result_xml

    result_at = clean_for_speech(f"Hello.\n{at_block}\nDone.")
    assert "Hello." in result_at and "Done." in result_at
    assert "@shell" not in result_at

    # Single-line @tool calls must not consume ordinary speech that follows,
    # whether the subsequent text starts on the next line or immediately after.
    single_line_at = '@shell: {"command":"ls"}'
    assert re_tool_use_at_start.search(single_line_at)
    assert clean_for_speech(f"{single_line_at}\nDone.").strip() == "Done."
    # No newline between tool call and speech — was previously consumed by \Z fallback.
    assert (
        clean_for_speech(f"{single_line_at} Some spoken result.").strip()
        == "Some spoken result."
    )
    # A later brace in ordinary speech must not extend the tool-call match.
    assert (
        clean_for_speech(f"{single_line_at} Keep this }} brace.").strip()
        == "Keep this } brace."
    )

    # partial (incomplete, still streaming) — closing delimiter not yet received
    partial_xml = "<tool-use>\n<shell>\nls -la"  # no </tool-use>
    assert re_tool_use_xml.search(partial_xml)
    assert "<tool-use>" not in re_tool_use_xml.sub("", partial_xml)

    partial_at = '@shell: {\n  "command": "echo Hello."'  # no closing \n}
    assert re_tool_use_at_start.search(partial_at)
    assert "@shell" not in _strip_at_tool_calls(partial_at)

    # partial xml: punctuation inside an incomplete block must not leak to speech
    result_partial_xml = clean_for_speech(f"Safe sentence.\n{partial_xml}")
    assert "Safe sentence." in result_partial_xml
    assert "<tool-use>" not in result_partial_xml

    # partial @tool: punctuation in json args must not leak to speech
    result_partial_at = clean_for_speech(f"Safe sentence.\n{partial_at}")
    assert "Safe sentence." in result_partial_at
    assert "@shell" not in result_partial_at


def test_request_timeout_configurable(monkeypatch):
    """Per-request timeout defaults to 30s and is overridable via env."""
    from gptme_tts.tts import DEFAULT_REQUEST_TIMEOUT, _request_timeout

    monkeypatch.delenv("GPTME_TTS_TIMEOUT", raising=False)
    assert _request_timeout() == DEFAULT_REQUEST_TIMEOUT

    monkeypatch.setenv("GPTME_TTS_TIMEOUT", "60")
    assert _request_timeout() == 60.0

    # Invalid / non-positive values fall back to the default.
    monkeypatch.setenv("GPTME_TTS_TIMEOUT", "not-a-number")
    assert _request_timeout() == DEFAULT_REQUEST_TIMEOUT
    monkeypatch.setenv("GPTME_TTS_TIMEOUT", "0")
    assert _request_timeout() == DEFAULT_REQUEST_TIMEOUT


def test_backend_selection(monkeypatch):
    """GPTME_TTS_BACKEND selects the backend (default 'server')."""
    import gptme_tts.tts as tts_mod

    monkeypatch.delenv("GPTME_TTS_BACKEND", raising=False)
    assert tts_mod._backend() == "server"
    monkeypatch.setenv("GPTME_TTS_BACKEND", "OpenRouter")
    assert tts_mod._backend() == "openrouter"


def test_synthesize_openrouter_builds_request_and_decodes_pcm(monkeypatch):
    """OpenRouter backend posts the right body and decodes pcm bytes to int16."""
    import gptme_tts.tts as tts_mod
    import numpy as np

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setenv("GPTME_TTS_MODEL", "x-ai/grok-voice-tts-1.0")
    monkeypatch.setenv("GPTME_TTS_VOICE", "ringo")

    pcm_bytes = np.array([0, 100, -100, 32767], dtype="<i2").tobytes()
    captured: dict = {}

    class FakeResp:
        status_code = 200
        content = pcm_bytes

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json)
        return FakeResp()

    # requests is imported lazily inside _synthesize_openrouter, so patch the
    # real module rather than a (nonexistent) tts module attribute
    monkeypatch.setattr("requests.post", fake_post)

    sample_rate, data = tts_mod._synthesize_openrouter("Hello")

    assert sample_rate == 24000
    assert list(data) == [0, 100, -100, 32767]
    assert captured["url"] == "https://openrouter.ai/api/v1/audio/speech"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    body = captured["json"]
    assert body["model"] == "x-ai/grok-voice-tts-1.0"
    assert body["input"] == "Hello"
    assert body["voice"] == "ringo"
    assert body["response_format"] == "pcm"


def test_synthesize_openrouter_no_api_key(monkeypatch):
    """OpenRouter backend skips (returns None) when no API key is available."""
    import gptme_tts.tts as tts_mod

    monkeypatch.setattr(tts_mod, "_get_openrouter_api_key", lambda: None)
    assert tts_mod._synthesize_openrouter("hi") is None


def _openrouter_response(status_code, content):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    return resp


def test_synthesize_openrouter_4xx_logs_once_then_backs_off(monkeypatch, caplog):
    """A bad key/voice gets one concise line, not a body dump per sentence (#3265)."""
    import gptme_tts.tts as tts_mod

    calls = []
    body = (
        b'{"error": {"message": "Invalid voice \'ringo\' for this model", '
        b'"code": 400, "metadata": {"raw": "' + b"x" * 1000 + b'"}}}'
    )

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json["input"])
        return _openrouter_response(400, body)

    now = [1000.0]
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr(tts_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(tts_mod, "_openrouter_failed_until", 0.0)
    with caplog.at_level("DEBUG", logger="gptme_tts.tts"):
        assert tts_mod._synthesize_openrouter("First sentence.") is None
        assert tts_mod._synthesize_openrouter("Second sentence.") is None
    assert calls == ["First sentence."]
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "400" in errors[0].getMessage()
    assert "Invalid voice 'ringo' for this model" in errors[0].getMessage()
    assert "x" * 100 not in caplog.text
    assert "Error content" not in caplog.text

    now[0] += tts_mod._SERVER_RETRY_SECONDS + 1
    assert tts_mod._synthesize_openrouter("Third sentence.") is None
    assert calls == ["First sentence.", "Third sentence."]


@pytest.mark.parametrize(
    "status,body,backs_off",
    [
        (401, b'{"error": {"message": "No auth credentials found"}}', True),
        (402, b'{"error": {"message": "Insufficient credits"}}', True),
        (429, b'{"error": {"message": "Rate limit exceeded"}}', True),
        (400, b'{"error": {"message": "Unknown model foo/bar"}}', True),
        (
            400,
            b'{"error": {"message": "Provider returned error", "code": 400,'
            b' "metadata": {"raw": "invalid voice \'ringo\'"}}}',
            True,
        ),
        (
            400,
            b'{"error": {"message": "Provider returned error", "code": 400,'
            b' "metadata": {"raw": "input text too long"}}}',
            False,
        ),
        (403, b'{"error": {"message": "Input was flagged by moderation"}}', False),
        (413, b'{"error": {"message": "Input too long"}}', False),
        (400, b'{"error": {"message": "Input must not be empty"}}', False),
    ],
)
def test_synthesize_openrouter_per_input_4xx_does_not_silence_later_chunks(
    monkeypatch, status, body, backs_off
):
    """One rejected sentence must not mute the rest of the answer for 60s."""
    import gptme_tts.tts as tts_mod

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json["input"])
        return _openrouter_response(status, body)

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr(tts_mod, "_openrouter_failed_until", 0.0)
    assert tts_mod._synthesize_openrouter("One.") is None
    assert tts_mod._synthesize_openrouter("Two.") is None
    assert calls == (["One."] if backs_off else ["One.", "Two."])


def test_synthesize_openrouter_5xx_skips_chunk_only(monkeypatch, caplog):
    """A transient 5xx skips that chunk without silencing later sentences."""
    import gptme_tts.tts as tts_mod

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json["input"])
        return _openrouter_response(502, b"<html>" + b"bad gateway " * 100 + b"</html>")

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr(tts_mod, "_openrouter_failed_until", 0.0)
    with caplog.at_level("DEBUG", logger="gptme_tts.tts"):
        assert tts_mod._synthesize_openrouter("One.") is None
        assert tts_mod._synthesize_openrouter("Two.") is None
    assert calls == ["One.", "Two."]
    assert tts_mod._openrouter_failed_until == 0.0
    assert all(len(r.getMessage()) < 300 for r in caplog.records)


def test_synthesize_openrouter_connection_error_backs_off(monkeypatch, caplog):
    """Offline: one warning per retry window, not one per queued sentence."""
    import gptme_tts.tts as tts_mod
    import requests

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json["input"])
        raise requests.exceptions.ConnectionError("offline")

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr(tts_mod, "_openrouter_failed_until", 0.0)
    with caplog.at_level("WARNING", logger="gptme_tts.tts"):
        assert tts_mod._synthesize_openrouter("One.") is None
        assert tts_mod._synthesize_openrouter("Two.") is None
    assert calls == ["One."]
    assert len(caplog.records) == 1


def test_error_detail_collapses_html_and_truncates():
    import gptme_tts.tts as tts_mod

    html = b"<!DOCTYPE HTML>\n<html>\n  <body>" + b"y " * 500 + b"</body></html>"
    detail = tts_mod._error_detail(html)
    assert "\n" not in detail
    assert len(detail) == tts_mod._ERROR_DETAIL_MAX_CHARS
    assert tts_mod._error_detail(b"") == ""
    assert tts_mod._error_detail(b'{"error": "quota exceeded"}') == "quota exceeded"


def test_hooks_registered():
    """Test that TTS hooks are properly registered in the tool spec."""
    from gptme_tts.tts import tool

    assert "speak_on_generation" in tool.hooks
    assert "wait_on_session_end" in tool.hooks
    assert "speak_on_chunk" in tool.hooks
    assert "reset_stream" in tool.hooks

    # Hook types use the current dot-notation HookType values.
    assert tool.hooks["reset_stream"][0] == "generation.pre"
    assert tool.hooks["speak_on_chunk"][0] == "generation.chunk"
    assert tool.hooks["speak_on_generation"][0] == "generation.post"
    assert tool.hooks["wait_on_session_end"][0] == "session.end"


def test_speak_on_chunk_streams_sentences():
    """speak_on_chunk voices complete sentences as they stream, skipping code."""
    import gptme_tts.tts as tts_mod
    from gptme_tts.tts import (
        reset_stream_on_generation,
        speak_on_chunk,
        speak_on_generation,
    )

    spoken: list[tuple[str, bool]] = []

    def fake_speak(text, block=False, interrupt=True, clean=True):
        spoken.append((text, interrupt))

    with patch.object(tts_mod, "speak", fake_speak):
        list(reset_stream_on_generation())
        for chunk in [
            "Hi there!\n",
            "How are you?\n",
            "```python\n",
            "print(1)\n",
            "```\n",
            "All done now.",
        ]:
            list(speak_on_chunk(chunk))

        msg = MagicMock()
        msg.role = "assistant"
        list(speak_on_generation(message=msg))

    texts = [t for t, _ in spoken]
    # Sentences voiced incrementally; the code block is never spoken.
    assert "Hi there!" in texts
    assert "How are you?" in texts
    assert not any("print(1)" in t for t in texts)
    assert any("All done now." in t for t in texts)
    # The very first segment interrupts prior speech; later ones queue.
    assert spoken[0][1] is True
    assert all(interrupt is False for _, interrupt in spoken[1:])


def test_speak_on_generation_non_streamed_speaks_whole_message():
    """Without prior chunks, generation.post speaks the full message (fallback)."""
    import gptme_tts.tts as tts_mod
    from gptme_tts.tts import reset_stream_on_generation, speak_on_generation

    with patch.object(tts_mod, "speak") as mock_speak:
        list(reset_stream_on_generation())  # no chunks streamed
        msg = MagicMock()
        msg.role = "assistant"
        msg.content = "Hello, world!"
        list(speak_on_generation(message=msg))
        mock_speak.assert_called_once_with("Hello, world!")


@pytest.mark.skipif(not _has_gptme(), reason="gptme not installed")
def test_speak_on_generation_hook():
    """Test that speak_on_generation hook calls speak() for assistant messages."""
    from gptme.message import Message
    from gptme_tts.tts import speak_on_generation

    with patch("gptme_tts.tts.speak") as mock_speak:
        # Test with assistant message
        msg = Message("assistant", "Hello, world!")
        result = list(speak_on_generation(message=msg))

        mock_speak.assert_called_once_with("Hello, world!")
        assert len(result) == 1
        assert result[0] is None

        mock_speak.reset_mock()

        # Test with non-assistant message (should not speak)
        user_msg = Message("user", "Test user message")
        result = list(speak_on_generation(message=user_msg))
        mock_speak.assert_not_called()


@pytest.mark.skipif(not _has_gptme(), reason="gptme not installed")
def test_wait_on_session_end_hook():
    """Test that wait_on_session_end hook waits for TTS when enabled."""
    from gptme_tts.tts import wait_on_session_end

    with (
        patch("gptme_tts.tts.tts_request_queue") as mock_queue,
        patch("gptme_tts.tts.stop"),
        patch("gptme_tts.tts.os.environ.get", return_value="1"),
        patch("gptme_tts.tts.wait_for_audio") as mock_wait_audio,
    ):
        mock_manager = MagicMock()
        result = list(wait_on_session_end(manager=mock_manager))

        mock_queue.join.assert_called_once()
        mock_wait_audio.assert_called_once()
        assert len(result) == 1
        assert result[0] is None


@pytest.mark.skipif(not _has_gptme(), reason="gptme not installed")
def test_wait_on_session_end_disabled():
    """Test that wait_on_session_end hook does nothing when disabled."""
    from gptme_tts.tts import wait_on_session_end

    with patch("gptme_tts.tts.os.environ.get", return_value="0"):
        mock_manager = MagicMock()

        with patch("gptme_tts.tts.tts_request_queue") as mock_queue:
            result = list(wait_on_session_end(manager=mock_manager))

        mock_queue.join.assert_not_called()
        assert len(result) == 0


# --- Backend teardown contract tests ---


def _import_tts_kokoro():
    kokoro_stub = types.ModuleType("kokoro")
    kokoro_stub.KPipeline = type("DummyPipeline", (), {})
    kokoro_stub.__version__ = "test"

    previous = sys.modules.get("kokoro")
    sys.modules.pop("tts_kokoro", None)
    sys.modules["kokoro"] = kokoro_stub
    try:
        return importlib.import_module("tts_kokoro")
    finally:
        if previous is None:
            sys.modules.pop("kokoro", None)
        else:
            sys.modules["kokoro"] = previous


def _import_tts_chatterbox():
    gradio_client_stub = types.ModuleType("gradio_client")

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            pass

    gradio_client_stub.Client = DummyClient
    gradio_client_stub.handle_file = lambda path: path

    previous = sys.modules.get("gradio_client")
    sys.modules.pop("tts_chatterbox", None)
    sys.modules["gradio_client"] = gradio_client_stub
    try:
        return importlib.import_module("tts_chatterbox")
    finally:
        if previous is None:
            sys.modules.pop("gradio_client", None)
        else:
            sys.modules["gradio_client"] = previous


def _import_tts_server():
    fastapi_stub = types.ModuleType("fastapi")
    fastapi_responses_stub = types.ModuleType("fastapi.responses")

    class DummyFastAPI:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, *args, **kwargs):
            def decorator(func):
                return func

            return decorator

    class DummyHTTPException(Exception):
        def __init__(self, status_code: int, detail: str):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class DummyStreamingResponse:
        def __init__(self, *args, **kwargs):
            pass

    fastapi_stub.FastAPI = DummyFastAPI
    fastapi_stub.HTTPException = DummyHTTPException
    fastapi_responses_stub.StreamingResponse = DummyStreamingResponse

    previous_fastapi = sys.modules.get("fastapi")
    previous_fastapi_responses = sys.modules.get("fastapi.responses")
    sys.modules.pop("tts_server", None)
    sys.modules["fastapi"] = fastapi_stub
    sys.modules["fastapi.responses"] = fastapi_responses_stub
    try:
        return importlib.import_module("tts_server")
    finally:
        if previous_fastapi is None:
            sys.modules.pop("fastapi", None)
        else:
            sys.modules["fastapi"] = previous_fastapi
        if previous_fastapi_responses is None:
            sys.modules.pop("fastapi.responses", None)
        else:
            sys.modules["fastapi.responses"] = previous_fastapi_responses


def test_kokoro_backend_close_contract():
    """KokoroTTSBackend.close() exists, is idempotent, and does not raise."""
    module = _import_tts_kokoro()

    with patch.object(module.KokoroTTSBackend, "_check_espeak", return_value=None):
        backend = module.KokoroTTSBackend(lang_code="a", voice="af_heart")

    backend.pipeline = object()
    backend.close()
    assert backend.pipeline is None

    backend.close()
    assert backend.pipeline is None


def test_chatterbox_backend_close_contract():
    """ChatterboxTTSBackend.close() exists, is idempotent, and does not raise."""
    module = _import_tts_chatterbox()

    with patch.dict("os.environ", {"HF_TOKEN": "test-token"}):
        backend = module.ChatterboxTTSBackend(voice_sample_dir="/tmp")
        backend.close()

    client = MagicMock()
    backend.client = client
    backend.close()
    client.close.assert_called_once()
    assert backend.client is None

    backend.close()
    client.close.assert_called_once()


def test_lifespan_shutdown_calls_close():
    """FastAPI lifespan shutdown path calls close() on the backend."""
    module = _import_tts_server()

    backend = MagicMock()

    async def exercise_lifespan():
        module.current_backend = None
        module.backend_name = "kokoro"
        async with module.lifespan(module.app):
            assert module.current_backend is backend

        backend.close.assert_called_once()
        assert module.current_backend is None

    with patch.object(
        module.TTSBackendLoader,
        "load_kokoro_backend",
        return_value=backend,
    ) as load_backend:
        asyncio.run(exercise_lifespan())

    load_backend.assert_called_once_with(lang_code="a", voice="af_heart")


def test_list_voices_kittentts_uses_tts_model_env_var():
    """The temporary kittentts backend should honor TTS_MODEL for --list-voices."""
    module = _import_tts_server()
    temp_backend = MagicMock()
    temp_backend.list_voices.return_value = ["Jasper"]

    with (
        patch.dict("os.environ", {"TTS_MODEL": "KittenML/kitten-tts-mini-0.8"}),
        patch.object(
            module.TTSBackendLoader,
            "load_kittentts_backend",
            return_value=temp_backend,
        ) as load_backend,
        patch("click.echo"),
    ):
        module.main.callback(
            port=8765,
            host="127.0.0.1",
            backend="kittentts",
            voice=None,
            lang="a",
            voice_dir=None,
            list_voices=True,
            list_backends=False,
            verbose=False,
        )

    load_backend.assert_called_once_with(
        model="KittenML/kitten-tts-mini-0.8",
        voice="Jasper",
    )
    temp_backend.close.assert_called_once()


def test_unavailable_kittentts_backend_prints_install_hint():
    """Unavailable kittentts backend should tell users how to install it."""
    module = _import_tts_server()

    with (
        patch.object(
            module.TTSBackendLoader, "get_available_backends", return_value=[]
        ),
        patch("click.echo") as echo,
        pytest.raises(SystemExit) as excinfo,
    ):
        module.main.callback(
            port=8765,
            host="127.0.0.1",
            backend="kittentts",
            voice=None,
            lang="a",
            voice_dir=None,
            list_voices=False,
            list_backends=False,
            verbose=False,
        )

    assert excinfo.value.code == 1
    echo.assert_any_call("Backend 'kittentts' is not available.", err=True)
    echo.assert_any_call("Available backends: []", err=True)
    echo.assert_any_call(
        f"Install KittenTTS: pip install {module.KITTENTTS_WHEEL_URL}",
        err=True,
    )
    echo.assert_any_call("Also install: pip install soundfile numpy scipy", err=True)


def _serve(handler_cls):
    """Run an HTTP server on a free localhost port; returns (server, port)."""
    import threading
    from http.server import HTTPServer

    server = HTTPServer(("localhost", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def test_server_status_rejects_non_tts_service(monkeypatch):
    """A plain HTTP server on the port is not mistaken for the TTS server (#3265)."""
    from http.server import BaseHTTPRequestHandler

    import gptme_tts.tts as tts_mod

    class NotFound(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!DOCTYPE HTML><html>404</html>")

        def log_message(self, *args):
            pass

    server, port = _serve(NotFound)
    try:
        monkeypatch.setattr(tts_mod, "port", port)
        assert tts_mod._server_status() == "not_tts"
    finally:
        server.shutdown()


def test_server_status_accepts_tts_health(monkeypatch):
    from http.server import BaseHTTPRequestHandler

    import gptme_tts.tts as tts_mod

    class Healthy(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"status": "healthy", "backend": "kokoro"}'
            self.send_response(200 if self.path == "/health" else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server, port = _serve(Healthy)
    try:
        monkeypatch.setattr(tts_mod, "port", port)
        assert tts_mod._server_status() == "ok"
    finally:
        server.shutdown()


def test_server_status_absent(monkeypatch):
    import socket

    import gptme_tts.tts as tts_mod

    sock = socket.socket()
    sock.bind(("localhost", 0))
    free_port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setattr(tts_mod, "port", free_port)
    assert tts_mod._server_status() == "absent"


def test_synthesize_server_error_logs_once_then_stops(monkeypatch, caplog):
    """A failing server gets one concise error, not one HTML dump per sentence."""
    import gptme_tts.tts as tts_mod

    calls = []

    def fake_get(self, url, params=None, timeout=None):
        calls.append(url)
        resp = MagicMock()
        resp.status_code = 404
        resp.content = b"<!DOCTYPE HTML><html>not found</html>"
        return resp

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    with caplog.at_level("DEBUG", logger="gptme_tts.tts"):
        assert tts_mod._synthesize_server("First sentence.") is None
        assert tts_mod._synthesize_server("Second sentence.") is None
    assert len(calls) == 1
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "404" in errors[0].getMessage()
    assert "DOCTYPE" not in caplog.text


def test_synthesize_server_500_skips_chunk_only(monkeypatch, caplog):
    """A per-chunk 5xx must not silence the rest of the session (review of #3268)."""
    import gptme_tts.tts as tts_mod

    calls = []

    def fake_get(self, url, params=None, timeout=None):
        calls.append(params["text"])
        resp = MagicMock()
        resp.status_code = 500
        resp.content = b"voice 'nope' rejected\n" + b"x" * 1000
        return resp

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    with caplog.at_level("DEBUG", logger="gptme_tts.tts"):
        assert tts_mod._synthesize_server("First sentence.") is None
        assert tts_mod._synthesize_server("Second sentence.") is None
    assert calls == ["First sentence.", "Second sentence."]
    assert tts_mod._server_failed_until == 0.0
    assert "voice 'nope' rejected" in caplog.text
    assert "x" * 300 not in caplog.text


def test_synthesize_server_retries_after_cooldown(monkeypatch):
    """A ConnectionError blip disables server TTS only for the retry window (review of #3268)."""
    import gptme_tts.tts as tts_mod
    import requests

    calls = []

    def fake_get(self, url, params=None, timeout=None):
        calls.append(params["text"])
        raise requests.exceptions.ConnectionError("refused")

    now = [1000.0]
    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(tts_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    assert tts_mod._synthesize_server("One.") is None
    assert tts_mod._synthesize_server("Two.") is None  # inside the window: skipped
    assert calls == ["One."]
    now[0] += tts_mod._SERVER_RETRY_SECONDS + 1
    assert tts_mod._synthesize_server("Three.") is None  # window over: retried
    assert calls == ["One.", "Three."]


def test_synthesize_server_timeout_trips_cooldown(monkeypatch):
    """A listener that accepts TCP but never answers HTTP stalls a bounded number
    of times per window, not once per sentence (review of #3268). Uses a real
    silent socket and the real requests session, as _synthesize_server calls it."""
    import socket
    import time

    import gptme_tts.tts as tts_mod

    silent = socket.socket()
    silent.bind(("localhost", 0))
    silent.listen(5)  # accepts TCP via the backlog, never reads or replies
    try:
        monkeypatch.setattr(tts_mod, "port", silent.getsockname()[1])
        monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
        monkeypatch.setattr(tts_mod, "_server_consecutive_timeouts", 0)
        monkeypatch.setattr(tts_mod, "_request_timeout", lambda: 0.3)
        # A silent listener fails the probe; the cooldown still guards one that
        # goes silent after it passed.
        assert tts_mod._server_status() == "not_tts"
        assert tts_mod._synthesize_server("First sentence.") is None
        assert tts_mod._server_failed_until == 0.0  # one slow chunk: no cooldown
        assert tts_mod._synthesize_server("Second sentence.") is None
        assert tts_mod._server_failed_until > 0.0  # consecutive: cooldown
        start = time.monotonic()
        assert tts_mod._synthesize_server("Third sentence.") is None
        assert time.monotonic() - start < 0.2  # skipped, no third stall
    finally:
        silent.close()


def test_synthesize_server_single_timeout_keeps_next_chunk(monkeypatch):
    """One slow chunk (chatterbox cold start) must not drop the next 60s (#3277)."""
    import gptme_tts.tts as tts_mod
    import requests

    calls = []
    answers = iter(["timeout", 500, "timeout", 500])

    def fake_get(self, url, params=None, timeout=None):
        calls.append(params["text"])
        answer = next(answers)
        if answer == "timeout":
            raise requests.exceptions.Timeout("slow")
        resp = MagicMock()
        resp.status_code = answer
        resp.content = b"boom"
        return resp

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    monkeypatch.setattr(tts_mod, "_server_consecutive_timeouts", 0)
    for text in ("One.", "Two.", "Three.", "Four."):
        assert tts_mod._synthesize_server(text) is None
    # Timeouts separated by an HTTP answer never reach the cooldown threshold.
    assert calls == ["One.", "Two.", "Three.", "Four."]
    assert tts_mod._server_failed_until == 0.0


def test_synthesize_server_connection_error_resets_timeout_streak(monkeypatch):
    """A refused connection after one timeout must not carry that streak into
    the restarted server's first cold-start timeout (#3280 review)."""
    import gptme_tts.tts as tts_mod
    import requests

    answers = iter(["timeout", "refused", "timeout"])

    def fake_get(self, url, params=None, timeout=None):
        answer = next(answers)
        if answer == "timeout":
            raise requests.exceptions.Timeout("slow")
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    monkeypatch.setattr(tts_mod, "_server_consecutive_timeouts", 0)

    # One timeout: no cooldown, streak is 1.
    assert tts_mod._synthesize_server("One.") is None
    assert tts_mod._server_consecutive_timeouts == 1
    assert tts_mod._server_failed_until == 0.0

    # Server restart: refused connection starts the cooldown, and the stale
    # streak from the old listener must not survive.
    assert tts_mod._synthesize_server("Two.") is None
    assert tts_mod._server_consecutive_timeouts == 0

    # Window over; the restarted server's first chunk is a cold-start timeout.
    # With the stale streak this would trip the cooldown immediately.
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    assert tts_mod._synthesize_server("Three.") is None
    assert tts_mod._server_failed_until == 0.0


def test_synthesize_server_success_clears_cooldown(monkeypatch):
    """A successful /tts resets the failure state (#3277)."""
    import io

    import gptme_tts.tts as tts_mod
    import numpy as np
    from scipy.io import wavfile

    buf = io.BytesIO()
    wavfile.write(buf, 24000, np.zeros(10, dtype=np.int16))

    def fake_get(self, url, params=None, timeout=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = buf.getvalue()
        return resp

    now = [1000.0]
    monkeypatch.setattr(tts_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(tts_mod, "_server_failed_until", 990.0)  # expired
    monkeypatch.setattr(tts_mod, "_server_consecutive_timeouts", 1)
    result = tts_mod._synthesize_server("Hello.")
    assert result is not None and result[0] == 24000
    assert tts_mod._server_failed_until == 0.0
    assert tts_mod._server_consecutive_timeouts == 0


def test_is_available_ignores_cooldown(monkeypatch):
    """A cooldown must not leave the tool unavailable at load time (#3277 review).

    ``available`` is evaluated when tools load; a False there drops TTS and its
    hooks for the whole session, but the cooldown lasts 60s. Chunks are skipped
    per chunk in ``_synthesize_server`` instead.
    """
    import gptme_tts.tts as tts_mod

    monkeypatch.setattr(tts_mod, "has_tts_imports", True)
    monkeypatch.setattr(tts_mod, "is_audio_available", lambda: True)
    monkeypatch.setattr(tts_mod, "_backend", lambda: "server")
    monkeypatch.setattr(tts_mod, "_server_status", lambda: "ok")
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    tts_mod._mark_server_failed()
    assert tts_mod._server_in_cooldown()
    assert tts_mod.is_available() is True
    assert tts_mod._unavailable_reason() is None


def test_synthesize_server_ignores_env_proxy(monkeypatch):
    """/tts goes straight to the local server like /health, not via HTTP_PROXY (#3277)."""
    import io
    from http.server import BaseHTTPRequestHandler

    import gptme_tts.tts as tts_mod
    import numpy as np
    from scipy.io import wavfile

    buf = io.BytesIO()
    wavfile.write(buf, 24000, np.zeros(10, dtype=np.int16))
    wav = buf.getvalue()

    class Tts(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav)))
            self.end_headers()
            self.wfile.write(wav)

        def log_message(self, *args):
            pass

    server, port = _serve(Tts)
    try:
        # A proxy that is not listening: routing through it fails the request.
        for var in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(var, "http://127.0.0.1:9")
        for var in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(tts_mod, "port", port)
        monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
        result = tts_mod._synthesize_server("Hello.")
        assert result is not None and result[0] == 24000
    finally:
        server.shutdown()


def test_init_probes_server_once(monkeypatch):
    """init() classifies the server with one /health probe, not two (#3277)."""
    import gptme_tts.tts as tts_mod

    probes = []
    logs = []
    monkeypatch.setattr(tts_mod, "has_tts_imports", True)
    monkeypatch.setattr(tts_mod, "is_audio_available", lambda: True)
    monkeypatch.setattr(tts_mod, "_backend", lambda: "server")
    monkeypatch.setattr(tts_mod, "_server_failed_until", 0.0)
    monkeypatch.delenv("GPTME_TTS_SPEED", raising=False)  # its warning is also logged
    monkeypatch.setattr(
        tts_mod, "_server_status", lambda: probes.append(1) or "not_tts"
    )
    monkeypatch.setattr(tts_mod.console, "log", lambda msg: logs.append(msg))
    tts_mod.init()
    assert probes == [1]
    assert logs == [
        f"TTS disabled: the service on {tts_mod.host}:{tts_mod.port} "
        "is not a TTS server"
    ]


def test_server_status_ignores_env_proxy(monkeypatch):
    """The /health probe goes straight to the local server, not via HTTP_PROXY."""
    from http.server import BaseHTTPRequestHandler

    import gptme_tts.tts as tts_mod

    class Healthy(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status": "healthy"}')

        def log_message(self, *args):
            pass

    server, port = _serve(Healthy)
    try:
        # A proxy that is not listening: routing through it would give not_tts.
        for var in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(var, "http://127.0.0.1:9")
        for var in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(tts_mod, "port", port)
        assert tts_mod._server_status() == "ok"
    finally:
        server.shutdown()


def test_server_status_slow_health_is_not_tts(monkeypatch):
    """A listener that accepts TCP but answers /health late is not tts_server.py (review of #3268)."""
    import time as _time
    from http.server import BaseHTTPRequestHandler

    import gptme_tts.tts as tts_mod

    class Loading(BaseHTTPRequestHandler):
        def do_GET(self):
            _time.sleep(0.6)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status": "healthy"}')
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server, port = _serve(Loading)
    try:
        monkeypatch.setattr(tts_mod, "port", port)
        monkeypatch.setattr(tts_mod, "_HEALTH_TIMEOUT", 0.2)
        monkeypatch.setattr(tts_mod, "has_tts_imports", True)
        monkeypatch.setattr(tts_mod, "is_audio_available", lambda: True)
        monkeypatch.setattr(tts_mod, "_backend", lambda: "server")
        assert tts_mod._server_status() == "not_tts"
        assert tts_mod.is_available() is False
    finally:
        server.shutdown()
