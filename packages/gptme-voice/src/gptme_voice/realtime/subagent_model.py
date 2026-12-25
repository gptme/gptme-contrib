"""Which model a fast voice subagent runs on."""

import os


def fast_model(legacy_env_model: str | None, preset: str) -> str | None:
    """``GPTME_VOICE_SUBAGENT_MODEL_FAST``, then the legacy setting, then the preset.

    The preset is an OpenRouter model, so with only an OpenAI key every fast
    subagent died with ``OPENROUTER_API_KEY not set``. Without that key, use
    gptme's default model, which picks a provider that has one.
    """
    explicit = os.environ.get("GPTME_VOICE_SUBAGENT_MODEL_FAST") or legacy_env_model
    if explicit or not preset.startswith("openrouter/"):
        return explicit or preset
    from gptme.config import get_config

    return preset if get_config().get_env("OPENROUTER_API_KEY") else None
