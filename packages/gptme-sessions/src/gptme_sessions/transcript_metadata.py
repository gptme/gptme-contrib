"""Model metadata extraction for the transcript layer."""

from pathlib import Path

from .agy import agy_model


def extract_model(fmt: str, msgs: list[dict], path: Path) -> str | None:
    """Extract a model string for the detected harness when possible."""
    if fmt == "claude_code":
        from .discovery import _SENTINEL_MODELS

        for record in msgs:
            msg = record.get("message")
            if record.get("type") == "assistant" and isinstance(msg, dict):
                model = msg.get("model")
                if isinstance(model, str) and model and model not in _SENTINEL_MODELS:
                    return model
        return None

    if fmt == "gptme":
        session_dir = path.parent if path.suffix == ".jsonl" else path
        from .discovery import parse_gptme_config

        return parse_gptme_config(session_dir).get("model") or None

    if fmt == "codex":
        for record in msgs:
            if record.get("type") not in ("session_meta", "turn_context"):
                continue
            payload = record.get("payload") or {}
            model = payload.get("model")
            if model:
                return str(model)
        return None

    if fmt == "copilot":
        for record in msgs:
            if record.get("type") != "session.start":
                continue
            data = record.get("data") or {}
            model = data.get("selectedModel")
            if model:
                return str(model)
        return None

    if fmt == "agy":
        return agy_model(msgs)

    if fmt == "grok":
        for record in reversed(msgs):
            if record.get("type") != "end":
                continue
            model_usage = record.get("modelUsage") or {}
            model_name = next(iter(model_usage), None)
            if model_name:
                return str(model_name)
        return None

    return None
