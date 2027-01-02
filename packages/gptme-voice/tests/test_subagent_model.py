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
    monkeypatch.delenv("GPTME_VOICE_SUBAGENT_PATH", raising=False)
    monkeypatch.setattr(gptme.config, "get_config", lambda: _Config())
    assert GptmeToolBridge(workspace="/fake/workspace").model_fast == expected


@pytest.mark.parametrize("where", ["workspace", "untrusted-workspace", "wrapper"])
def test_a_key_only_the_subagent_sees_keeps_the_preset(monkeypatch, tmp_path, where):
    class _NoKey:
        def get_env(self, name):
            return None

    for name in ("", "_FAST"):
        monkeypatch.delenv(f"GPTME_VOICE_SUBAGENT_MODEL{name}", raising=False)
    monkeypatch.delenv("GPTME_VOICE_SUBAGENT_PATH", raising=False)
    monkeypatch.setattr(gptme.config, "get_config", lambda: _NoKey())
    # gptme reads GPTME_TRUST_PROJECT_SHELL once, on import, so unsetting it is too late.
    monkeypatch.setattr("gptme.config.trust._launcher_trusts_all", False, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    if where in ("workspace", "untrusted-workspace"):
        toml = '[env]\nOPENROUTER_API_KEY = "sk-or-test"\n'
        (tmp_path / "gptme.toml").write_text(toml)
        if where == "workspace":
            from gptme.config.trust import _record, compute_project_hash, trust_source

            project = gptme.config.get_project_config(tmp_path, quiet=True)
            assert project is not None
            _record(compute_project_hash(trust_source(project)), True, tmp_path)
    else:
        monkeypatch.setenv("GPTME_VOICE_SUBAGENT_PATH", "/opt/my-gptme")
    bridge = GptmeToolBridge(workspace=str(tmp_path))
    expected = None if where == "untrusted-workspace" else GptmeToolBridge.MODEL_FAST
    assert bridge.model_fast == expected


def test_a_broken_gptme_toml_does_not_end_the_call(monkeypatch, tmp_path):
    for name in ("MODEL", "MODEL_FAST", "PATH"):
        monkeypatch.delenv(f"GPTME_VOICE_SUBAGENT_{name}", raising=False)
    monkeypatch.setattr(
        gptme.config,
        "get_config",
        lambda: type("C", (), {"get_env": lambda *_: None})(),
    )
    (tmp_path / "gptme.toml").write_text("not [ toml")
    assert GptmeToolBridge(workspace=str(tmp_path)).model_fast is None


def test_a_broken_user_config_does_not_end_the_call(monkeypatch, tmp_path):
    for name in ("MODEL", "MODEL_FAST", "PATH"):
        monkeypatch.delenv(f"GPTME_VOICE_SUBAGENT_{name}", raising=False)

    def broken_config():
        raise ValueError("malformed user config")

    monkeypatch.setattr(gptme.config, "get_config", broken_config)
    assert GptmeToolBridge(workspace=str(tmp_path)).model_fast is None


def test_plain_gptme_absolute_path_without_key_uses_default(monkeypatch, tmp_path):
    class _NoKey:
        def get_env(self, name):
            return None

    for name in ("MODEL", "MODEL_FAST"):
        monkeypatch.delenv(f"GPTME_VOICE_SUBAGENT_{name}", raising=False)
    monkeypatch.setenv("GPTME_VOICE_SUBAGENT_PATH", "/usr/local/bin/gptme")
    monkeypatch.setattr(gptme.config, "get_config", lambda: _NoKey())
    assert GptmeToolBridge(workspace=str(tmp_path)).model_fast is None
