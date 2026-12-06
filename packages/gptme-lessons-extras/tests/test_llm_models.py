"""The lesson LLM helpers must not pin retired Anthropic model ids."""

import pytest

pytest.importorskip("gptme.llm.models")

from gptme.llm.models import get_recommended_model, get_summary_model
from gptme.message import Message
from gptme_lessons_extras.utils import llm, variants

MAIN = f"anthropic/{get_recommended_model('anthropic')}"
CHEAP = (
    f"anthropic/{get_summary_model('anthropic') or get_recommended_model('anthropic')}"
)


@pytest.fixture
def calls(monkeypatch, tmp_path):
    seen: list[str] = []
    template = tmp_path / "template.md"
    template.write_text("---\n---\n", encoding="utf-8")

    def fake_reply(messages, model, stream=False, **kwargs):
        seen.append(model)
        return [Message("assistant", '{"scores": {}, "rationale": ""}')]

    monkeypatch.setattr(llm, "reply", fake_reply)
    monkeypatch.setattr(variants, "reply", fake_reply)
    monkeypatch.setattr(llm, "_find_lesson_template", lambda: template)
    return seen


def test_summarize_and_judge_use_cheap_model(calls):
    llm.llm_summarize_episode({"kind": "x"}, [{"role": "user", "content": "hi"}])
    llm.llm_judge_score("---\n---\n", {"title": "t"}, "conv")
    assert calls == [CHEAP, CHEAP]


def test_reflect_and_variants_use_recommended_model(calls):
    llm.llm_author_reflect({"title": "t"}, "conv")
    variants.generate_lesson_variants({"title": "t"}, "conv", num_variants=1)
    assert calls == [MAIN, MAIN]
