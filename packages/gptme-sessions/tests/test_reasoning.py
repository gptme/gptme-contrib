"""Synthetic reasoning transcripts. Never include a real log in this suite."""

import json
from datetime import date
from pathlib import Path

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.reasoning_cli import analyze, render


def write(path: Path, *rows: dict) -> Path:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_gptme_visible_only_and_model_switch(tmp_path: Path):
    path = write(
        tmp_path / "conversation.jsonl",
        {"role": "user", "content": "<think>wow</think>"},
        {"role": "system", "content": "<think>bad</think>"},
        {
            "role": "assistant",
            "content": "<think>Wow! <!-- think-sig: bad --> </think> <thinking>Nice layout.</thinking> risky",
            "metadata": {"model": "alias", "served_model": "A", "usage": {"reasoning_tokens": 8}},
        },
        {
            "role": "assistant",
            "content": "<think>bad</think>",
            "reasoning_content": "Unclear",
            "metadata": {"model": "A"},
        },
        {"role": "assistant", "content": "<think>incomplete wow", "metadata": {"model": "B"}},
        {"role": "assistant", "content": "example <think>wow</think>", "metadata": {"model": "B"}},
    )
    result = analyze([path, tmp_path])
    assert result["files"] == 1
    a, b = result["groups"]
    assert a["model"] == "A" and a["visible"] == {"units": 2, "words": 4, "metered": 1, "tokens": 8}
    assert [v["hits"] for v in a["signals"].values()] == [1, 1, 1, 0, 0, 0]
    assert a["signals"]["approval"]["nearby_topics"] == {"interface": 1}
    assert a["signals"]["approval"]["per_10k_words"] == 2500
    assert b["hidden"] == b["unmarked"] == 1
    assert b["reported_tokens"] is None
    assert b["signals"]["enthusiasm"]["per_10k_words"] is None


def test_claude_response_usage_and_tool_results(tmp_path: Path):
    def row(id_: str, uuid: str, block: dict):
        return {
            "type": "assistant",
            "uuid": uuid,
            "message": {
                "id": id_,
                "model": "A",
                "content": [block],
                "usage": {"output_tokens_details": {"thinking_tokens": 40}},
            },
        }

    thinking = row(
        "r", "one", {"type": "thinking", "thinking": "Stuck. Stuck.", "signature": "wow"}
    )
    path = write(
        tmp_path / "cc.jsonl",
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "is_error": True, "content": "wow"}]},
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": False}]}},
        thinking,
        thinking,
        row("r", "two", {"type": "tool_use", "input": {"text": "wow"}}),
        {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
        row("s", "three", {"type": "thinking", "thinking": "Great!"}),
        row("s", "four", {"type": "text", "text": "wow"}),
        row("t", "five", {"type": "redacted_thinking", "data": "wow"}),
        row("u", "six", {"type": "thinking", "thinking": "", "signature": "wow"}),
        {"type": "assistant", "message": {"model": "<synthetic>"}},
    )
    g = analyze([path])["groups"][0]
    assert g["units"] == 4 and g["hidden"] == 2
    assert g["reported_tokens"] == 160 and g["visible"]["tokens"] == 80
    assert g["signals"]["enthusiasm"]["hits"] == 0
    assert g["signals"]["friction"]["units"] == 1
    assert g["after_tool"]["error"]["hits"]["friction"] == 2
    assert g["after_tool"]["other"]["hits"]["approval"] == 1


def test_codex_summaries_only_and_cumulative_usage(tmp_path: Path):
    def total(n: int):
        return {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"reasoning_output_tokens": n}},
            },
        }

    item = {
        "type": "response_item",
        "payload": {
            "type": "reasoning",
            "encrypted_content": "bad",
            "summary": [{"type": "summary_text", "text": "Great tests"}],
        },
    }
    path = write(
        tmp_path / "rollout.jsonl",
        {"type": "session_meta", "payload": {"originator": "codex-tui"}},
        {"type": "turn_context", "payload": {"model": "A"}},
        item,
        total(12),
        {"type": "event_msg", "payload": {"type": "agent_reasoning", "text": "bad"}},
        {
            "type": "response_item",
            "payload": {"type": "reasoning", "encrypted_content": "bad", "summary": []},
        },
        total(22),
    )
    g = analyze([path])["groups"][0]
    assert g["source"] == "summary" and g["reported_tokens"] == 22
    assert g["units"] == 2 and g["hidden"] == 1
    assert g["topics"]["tests"]["tokens"] is None
    assert g["signals"]["criticism"]["hits"] == 0
    with path.open("a") as f:
        for record in [{"type": "turn_context", "payload": {"model": "B"}}, item, total(30)]:
            f.write(json.dumps(record) + "\n")
    result = analyze([path])
    assert result["unattributed_tokens"] == 30
    filtered = analyze([path], model="A")
    assert filtered["unattributed_tokens"] == 30
    assert "30 mixed-model tokens" in render(filtered)
    assert len(filtered["groups"]) == 1
    assert filtered["groups"][0]["reported_tokens"] is None
    assert analyze([path], model="other")["unattributed_tokens"] == 0
    assert all(g["reported_tokens"] is None for g in result["groups"])


def test_topic_allocations_and_proximity(tmp_path: Path):
    text = "risky " + "canvas " * 39 + "test " * 40 + "test git"
    path = write(
        tmp_path / "log.jsonl",
        {
            "role": "assistant",
            "content": f"<think>{text}</think>",
            "metadata": {"usage": {"reasoning_tokens": 101}},
        },
    )
    g = analyze([path])["groups"][0]
    assert {k: v["words"] for k, v in g["topics"].items()} == {
        "interface": 40,
        "tests": 40,
        "mixed": 2,
    }
    assert sum(v["tokens"] for v in g["topics"].values()) == 101
    assert g["signals"]["risk"]["nearby_topics"] == {"interface": 1}
    assert "Est. tok" in render(analyze([path]))


def test_agy_and_pi(tmp_path: Path):
    agy = write(
        tmp_path / "transcript.jsonl",
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "step_index": 0,
            "created_at": "2026-03-01T10:00:00Z",
            "thinking": "Clever",
            "content": "bad",
            "model": "X",
        },
    )
    assert analyze([agy])["groups"][0]["visible"]["words"] == 1
    fixture = Path(__file__).parent / "fixtures/pi/productive-codex.jsonl"
    rows = [json.loads(line) for line in fixture.read_text().splitlines()]
    first = next(r["message"] for r in rows if r.get("message", {}).get("role") == "assistant")
    first["content"].insert(0, {"type": "thinking", "thinking": "Unclear tests"})
    pi = write(tmp_path / "pi.jsonl", *rows)
    g = analyze([pi])["groups"][0]
    assert g["harness"] == "pi" and g["signals"]["uncertainty"]["hits"] == 1


def test_cli_discovery_private_by_default(tmp_path: Path, monkeypatch):
    folder = tmp_path / f"{date.today()}-example"
    folder.mkdir()
    path = write(
        folder / "conversation.jsonl",
        {
            "role": "assistant",
            "metadata": {"model": "tester"},
            "content": "<think>Wow! orbital orbital \x1b[31m .*</think>",
        },
    )
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path))
    runner = CliRunner()
    result = runner.invoke(
        cli, ["reasoning", "--days", "1", "--harness", "gptme", "--model", "TEST", "--json"]
    )
    assert result.exit_code == 0 and "orbital" not in result.output
    assert json.loads(result.output)["groups"][0]["visible"]["units"] == 1
    result = runner.invoke(
        cli,
        [
            "reasoning",
            str(path),
            "--terms",
            "4",
            "--examples",
            "1",
            "--match",
            ".*",
            "--topic",
            "orbital",
            "--json",
        ],
    )
    g = json.loads(result.output)["groups"][0]
    assert g["signals"]["match"]["hits"] == 1
    assert g["signals"]["match"]["nearby_terms"]["orbital"] == 1
    assert g["terms"]["orbital"] == 1 and g["topics"]["custom"]["units"] == 1
    assert "orbital" in g["signals"]["match"]["examples"][0]
    assert "\x1b" not in g["signals"]["match"]["examples"][0]


def test_empty_and_malformed(tmp_path: Path):
    p = write(tmp_path / "empty.jsonl", {"role": "user", "content": "wow"})
    broken = tmp_path / "broken.jsonl"
    broken.write_bytes(b"\xff")
    assert analyze([p, broken])["skipped"] == 2


def test_wow_interjections_are_separate_from_identifiers_and_games(tmp_path: Path):
    texts = [
        "WoW! World of Warcraft looks good.",
        "Check tasks/wow.md and the wow-factor.",
        "WoW! Another update.",
        "Check the wow task. Some wow elsewhere.",
        "Wow, that worked. Oh wow! Impressive.",
    ]
    path = write(
        tmp_path / "conversation.jsonl",
        {"role": "user", "content": "Wow!"},
        *({"role": "assistant", "content": f"<think>{s}</think>"} for s in texts),
    )
    result = analyze([path], examples=3)
    g = result["groups"][0]
    assert g["wow_mentions"] == {
        "warcraft_context": 1,
        "identifier_or_label": 3,
        "mixed_case": 1,
        "ambiguous": 1,
        "interjection": 2,
    }
    cue = g["signals"]["enthusiasm"]
    assert cue["hits"] == 3 and cue["units"] == 1
    assert "warcraft_context 1" in render(result)
    raw = analyze([path], match="wow")["groups"][0]
    assert raw["signals"]["match"]["hits"] == 8


def test_claude_resumed_id_and_changed_usage_are_distinct(tmp_path: Path):
    def row(message_id, output):
        return {
            "type": "assistant",
            "message": {
                "id": message_id,
                "model": "A",
                "content": [{"type": "thinking", "thinking": "Test"}],
                "usage": {"output_tokens": output, "output_tokens_details": {"thinking_tokens": 2}},
            },
        }

    path = write(
        tmp_path / "cc.jsonl",
        row("r", 4),
        row("r", 4),
        row("r", 8),
        row("s", 6),
        row("r", 4),
        {"type": "user", "message": {"content": "continue"}},
        row("r", 4),
        row(None, 4),
        row(None, 4),
    )
    group = analyze([path])["groups"][0]
    assert group["units"] == 7
    assert group["reported_tokens"] == 14
