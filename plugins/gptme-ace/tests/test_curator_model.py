"""Tests for the model and request parameters used by the ACE curator."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from gptme_ace import curator as curator_module


def _response(text: str) -> SimpleNamespace:
    # Newer Claude models think by default, so the text block is not first.
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking="..."),
            SimpleNamespace(type="text", text=text),
        ]
    )


@pytest.fixture
def curator(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTME_ACE_MODEL", "claude-test-model")
    client = MagicMock()
    monkeypatch.setattr(curator_module, "HAS_ANTHROPIC", True)
    monkeypatch.setattr(curator_module, "Anthropic", lambda api_key=None: client)
    monkeypatch.setattr(curator_module, "InsightStorage", MagicMock)
    return curator_module.CuratorAgent(api_key="test")


def test_validate_lesson_match_uses_configured_model(curator, tmp_path):
    lesson = tmp_path / "git-worktree-workflow.md"
    lesson.write_text("# Git Worktree Workflow\n\n## Rule\nUse worktrees.\n")
    curator.client.messages.create.return_value = _response("MATCH: direct fit")

    is_match, _ = curator._validate_lesson_match(MagicMock(), lesson)

    assert is_match
    kwargs = curator.client.messages.create.call_args.kwargs
    assert kwargs["model"] == "claude-test-model"
    assert "temperature" not in kwargs


def test_generate_operations_uses_configured_model(curator, monkeypatch):
    monkeypatch.setattr(curator, "_build_curator_prompt", lambda *a: "prompt")
    curator.client.messages.create.return_value = _response(
        '[{"type": "add", "section": "Rule", "content": "x"}]'
    )

    operations = curator._generate_operations(MagicMock(), None)

    assert len(operations) == 1
    kwargs = curator.client.messages.create.call_args.kwargs
    assert kwargs["model"] == "claude-test-model"
    assert "temperature" not in kwargs
