"""Session and model metadata extraction for the transcript layer."""

from pathlib import Path
from typing import Any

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


def cc_session_metadata(msgs: list[dict]) -> dict[str, Any]:
    """Title, linked PRs and latest git branch from Claude Code records. Pure."""
    titles: dict[str, str] = {}
    pr_links: list[dict[str, Any]] = []
    seen: set[str] = set()
    branch: str | None = None
    for record in msgs:
        rec_type = record.get("type")
        if rec_type == "custom-title" and isinstance(record.get("customTitle"), str):
            titles["custom"] = record["customTitle"]
        elif rec_type == "ai-title" and isinstance(record.get("aiTitle"), str):
            titles["ai"] = record["aiTitle"]
        elif rec_type == "pr-link" and isinstance(record.get("prUrl"), str):
            url = record["prUrl"]
            if url not in seen:
                seen.add(url)
                number = record.get("prNumber")
                pr_links.append(
                    {
                        "url": url,
                        "number": number if isinstance(number, int) else None,
                        "repo": record.get("prRepository")
                        if isinstance(record.get("prRepository"), str)
                        else None,
                    }
                )
        git_branch = record.get("gitBranch")
        if isinstance(git_branch, str) and git_branch:
            branch = git_branch
    source = "custom" if titles.get("custom") else ("ai" if titles.get("ai") else None)
    return {
        "title": titles[source] if source else None,
        "title_source": source,
        "pr_links": pr_links,
        "git_branch": branch,
    }
