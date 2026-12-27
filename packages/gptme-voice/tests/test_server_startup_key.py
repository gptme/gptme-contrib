"""The server refuses to start without the provider key it needs for every call."""

import pytest
from click.testing import CliRunner
from gptme_voice.realtime import server as server_mod


@pytest.fixture
def no_run(monkeypatch, tmp_path):
    started = []
    # Not the developer's own voice settings, nor their call-state directory.
    settings = {"GPTME_VOICE_STATE_DIR": str(tmp_path / "state")}
    monkeypatch.setattr(server_mod, "_get_config_env", settings.get)
    monkeypatch.setattr(server_mod.VoiceServer, "run", lambda self: started.append(1))
    return started


@pytest.mark.parametrize(
    ("provider", "getter", "key"),
    [
        ("openai", "_get_openai_api_key", "OPENAI_API_KEY"),
        ("gpt-live", "_get_openai_api_key", "OPENAI_API_KEY"),
        ("grok", "_get_xai_api_key", "XAI_API_KEY"),
    ],
)
def test_missing_key_stops_startup(
    monkeypatch, tmp_path, no_run, provider, getter, key
):
    monkeypatch.setattr(server_mod, getter, lambda: None)
    result = CliRunner().invoke(
        server_mod.main, ["--workspace", str(tmp_path), "--provider", provider]
    )
    assert result.exit_code == 1
    assert f"{key} is not set" in result.output
    assert no_run == []


def test_present_key_starts(monkeypatch, tmp_path, no_run):
    monkeypatch.setattr(server_mod, "_get_openai_api_key", lambda: "sk-test")
    result = CliRunner().invoke(server_mod.main, ["--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert no_run == [1]
