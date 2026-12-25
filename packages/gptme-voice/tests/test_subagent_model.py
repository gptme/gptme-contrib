"""Fast voice subagents fall back to gptme's default model without an OpenRouter key."""

import gptme.config
import pytest
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


@pytest.mark.parametrize(
    ("openrouter_key", "env_fast", "expected"),
    [
        ("sk-or-test", None, GptmeToolBridge.MODEL_FAST),
        (None, None, None),
        (None, "openrouter/explicit", "openrouter/explicit"),
    ],
    ids=["openrouter-key", "openai-key-only", "explicit-setting-wins"],
)
def test_fast_model(monkeypatch, openrouter_key, env_fast, expected):
    class _Config:
        def get_env(self, name):
            return openrouter_key if name == "OPENROUTER_API_KEY" else None

    monkeypatch.delenv("GPTME_VOICE_SUBAGENT_MODEL", raising=False)
    if env_fast:
        monkeypatch.setenv("GPTME_VOICE_SUBAGENT_MODEL_FAST", env_fast)
    else:
        monkeypatch.delenv("GPTME_VOICE_SUBAGENT_MODEL_FAST", raising=False)
    monkeypatch.setattr(gptme.config, "get_config", lambda: _Config())
    assert GptmeToolBridge(workspace="/fake/workspace").model_fast == expected
