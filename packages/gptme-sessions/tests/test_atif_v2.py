"""Contract tests for ATIF v2.0 export and the registered gptme adapter."""

from __future__ import annotations

import io
import json
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from gptme_sessions.atif import (
    atif_v2_to_v1_dict,
    session_transcript_to_atif,
    session_transcript_to_atif_v2,
    transcript_to_atif_v2_ndjson,
)
from gptme_sessions.atif_adapter import GptmeAdapter
from gptme_sessions.transcript import NormalizedMessage, SessionTranscript

atif = pytest.importorskip("atif")


def _make_transcript(messages: list[NormalizedMessage], **kwargs) -> SessionTranscript:
    defaults = {
        "schema_version": 1,
        "session_id": "test-session-v2",
        "harness": "gptme",
        "trajectory_path": "/dev/null",
        "model": "claude-sonnet-4-6",
    }
    defaults.update(kwargs)
    return SessionTranscript(messages=messages, **defaults)


# ---------------------------------------------------------------------------
# Metadata, text, reasoning, and official validation
# ---------------------------------------------------------------------------


def test_v2_metadata_and_validation():
    t = _make_transcript(
        [
            NormalizedMessage(
                role="system", content="You are Bob.", timestamp="2026-12-26T10:00:00Z"
            ),
            NormalizedMessage(role="user", content="hello", timestamp="2026-12-26T10:00:01Z"),
            NormalizedMessage(
                role="assistant",
                content="Let me think.",
                is_reasoning=True,
                timestamp="2026-12-26T10:00:02Z",
            ),
            NormalizedMessage(
                role="assistant",
                content="Hi there!",
                timestamp="2026-12-26T10:00:03Z",
            ),
        ]
    )
    doc = session_transcript_to_atif_v2(
        t,
        notes="synthetic contract test",
        extra_agent_fields={"version": "0.35.1", "tool_format": "native"},
    )
    assert atif.validate_document(doc) == []
    assert doc.meta.schema_version == "ATIF-v2.0"
    assert len(doc.trajectories) == 1

    tws = doc.trajectories[0]
    assert tws.session_id == "test-session-v2"
    assert tws.trajectory.agent.name == "gptme"
    assert tws.trajectory.agent.version == "0.35.1"
    assert tws.trajectory.agent.model is not None
    assert tws.trajectory.agent.model.name == "claude-sonnet-4-6"
    assert tws.trajectory.agent.extensions == {"org.gptme.sessions": {"tool_format": "native"}}
    assert tws.trajectory.notes == "synthetic contract test"

    assert len(tws.steps) == 3
    agent_step = tws.steps[2]
    assert agent_step.source == "agent"
    assert agent_step.content is not None
    assert len(agent_step.content) == 2
    assert agent_step.content[0].type == "reasoning"
    assert agent_step.content[0].reasoning is not None
    assert agent_step.content[0].reasoning.text == "Let me think."
    assert agent_step.content[1].type == "text"
    assert agent_step.content[1].text == "Hi there!"


# ---------------------------------------------------------------------------
# Explicit and unlinked tool results, duplicate call IDs
# ---------------------------------------------------------------------------


def test_v2_explicit_and_unlinked_tool_results():
    t = _make_transcript(
        [
            NormalizedMessage(role="user", content="check files"),
            NormalizedMessage(
                role="assistant",
                content="Running ls",
                tool_name="shell",
                tool_input={"command": "ls"},
                tool_call_id="call-1",
            ),
            NormalizedMessage(
                role="tool_result",
                content="a.txt\nb.txt",
                tool_result="a.txt\nb.txt",
                tool_call_id="call-1",
            ),
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="shell",
                tool_input={"command": "false"},
            ),
            NormalizedMessage(
                role="tool_result",
                content="exit 1",
                tool_result="exit 1",
                is_error=True,
            ),
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []

    steps = doc.trajectories[0].steps
    # The second call follows a result, so it is a later model turn.
    assert [s.source for s in steps] == ["user", "agent", "agent"]
    (a1,), (a2,) = steps[1].actions, steps[2].actions
    assert a1.action_id == "call-1"
    assert a1.output is not None and a1.output[0].text == "a.txt\nb.txt"
    assert not a1.errored

    assert a2.action_id == "norm-3-1"
    assert a2.output is not None and a2.output[0].text == "exit 1"
    assert a2.errored is True
    assert a2.error is not None and a2.error.message == "exit 1"


def test_v2_result_with_unknown_call_id_is_kept_as_unlinked_observation():
    t = _make_transcript(
        [
            NormalizedMessage(role="user", content="check files"),
            NormalizedMessage(
                role="assistant",
                content="Running ls",
                tool_name="shell",
                tool_input={"command": "ls"},
                tool_call_id="call-1",
            ),
            NormalizedMessage(
                role="tool_result",
                content="stale output",
                tool_result="stale output",
                tool_call_id="call-missing",
                is_error=True,
            ),
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []

    agent_step = doc.trajectories[0].steps[1]
    assert agent_step.actions is not None
    assert not agent_step.actions[0].output
    ext = agent_step.extensions["org.gptme.sessions"]
    assert ext["unlinked_observations"] == [{"content": "stale output", "is_error": True}]


@pytest.mark.parametrize("call_id", ["missing", None])
def test_v2_result_without_an_owning_step_is_kept_on_the_trajectory(call_id):
    t = _make_transcript(
        [
            NormalizedMessage(
                role="tool_result",
                content="saved output",
                tool_result="saved output",
                tool_call_id=call_id,
                timestamp="2026-01-01T00:00:00Z",
            ),
            NormalizedMessage(role="user", content="continue"),
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []

    ext = doc.trajectories[0].trajectory.extensions["org.gptme.sessions"]
    assert ext["unlinked_observations"] == [
        {"content": "saved output", "timestamp": "2026-01-01T00:00:00Z"}
    ]


@pytest.mark.parametrize("linked_first", [True, False])
def test_v2_batched_linked_and_idless_results_are_both_kept(linked_first):
    linked = NormalizedMessage(
        role="tool_result", content="linked", tool_result="linked", tool_call_id="call-1"
    )
    idless = NormalizedMessage(role="tool_result", content="idless", tool_result="idless")
    extra = NormalizedMessage(role="tool_result", content="extra", tool_result="extra")
    t = _make_transcript(
        [
            NormalizedMessage(
                role="assistant", content="", tool_name="shell", tool_call_id="call-1"
            ),
            NormalizedMessage(role="assistant", content="", tool_name="shell"),
            *([linked, idless] if linked_first else [idless, linked]),
            extra,
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []
    (step,) = doc.trajectories[0].steps
    assert [[p.text for p in a.output or []] for a in step.actions or []] == [
        ["linked"],
        ["idless"],
    ]
    assert '"extra"' in transcript_to_atif_v2_ndjson(t)


def _calls_and_results(call_ids, results):
    return _make_transcript(
        [
            *(
                NormalizedMessage(role="assistant", content="", tool_name="shell", tool_call_id=i)
                for i in call_ids
            ),
            *(NormalizedMessage(role="tool_result", content=r, tool_result=r) for r in results),
        ]
    )


@pytest.mark.parametrize("call_ids", [("call-1", None), (None, "call-1")])
@pytest.mark.parametrize("results", [("out A",), ("out A", "out B")])
def test_v2_idless_results_are_not_guessed_between_calls_with_and_without_an_id(call_ids, results):
    doc = session_transcript_to_atif_v2(_calls_and_results(call_ids, results))
    assert atif.validate_document(doc) == []
    (step,) = doc.trajectories[0].steps
    assert [a.output or [] for a in step.actions or []] == [[], []]
    kept = step.extensions["org.gptme.sessions"]["unlinked_observations"]
    assert [o["content"] for o in kept] == list(results)


def test_v2_idless_results_follow_call_order_when_every_call_has_an_id():
    doc = session_transcript_to_atif_v2(_calls_and_results(("c1", "c2"), ("out A", "out B")))
    (step,) = doc.trajectories[0].steps
    assert [[p.text for p in a.output or []] for a in step.actions or []] == [["out A"], ["out B"]]


def test_v2_assistant_messages_keep_the_v1_step_boundaries():
    usage = {"input_tokens": 10, "output_tokens": 1}
    t = _make_transcript(
        [
            NormalizedMessage(role="assistant", content="", tool_name="shell"),
            NormalizedMessage(role="assistant", content="first", usage=usage),
            NormalizedMessage(role="assistant", content="second", usage=usage),
            # Still answers the call in the first step.
            NormalizedMessage(role="tool_result", content="late", tool_result="late"),
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []
    steps = doc.trajectories[0].steps
    assert [[p.text for p in s.content or []] for s in steps] == [[], ["first"], ["second"]]
    assert [s.metrics.input_tokens for s in steps[1:]] == [10, 10]
    assert [p.text for p in steps[0].actions[0].output] == ["late"]
    v1 = session_transcript_to_atif(t)["steps"]
    assert [s["message"] for s in v1] == ["", "first", "second"]


def test_v2_duplicate_tool_call_id_raises():
    t = _make_transcript(
        [
            NormalizedMessage(role="assistant", content="", tool_name="shell", tool_call_id="dup"),
            NormalizedMessage(role="assistant", content="", tool_name="shell", tool_call_id="dup"),
        ]
    )
    with pytest.raises(ValueError, match="Duplicate tool_call_id: dup"):
        session_transcript_to_atif_v2(t)


# ---------------------------------------------------------------------------
# Missing usage & cache-inclusive accounting
# ---------------------------------------------------------------------------


def test_v2_missing_usage_preserves_unknown_cost():
    t = _make_transcript(
        [
            NormalizedMessage(role="user", content="hi"),
            NormalizedMessage(role="assistant", content="hello"),
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []
    assert doc.trajectories[0].trajectory.final_metrics is None
    assert doc.trajectories[0].steps[1].metrics is None


def test_v2_cache_inclusive_accounting_and_unknown_cost():
    t = _make_transcript(
        [
            NormalizedMessage(role="user", content="hi"),
            NormalizedMessage(
                role="assistant",
                content="ok",
                usage={
                    "input_tokens": 100,
                    "cache_read_tokens": 40,
                    "cache_creation_tokens": 10,
                    "output_tokens": 25,
                },
            ),
        ]
    )
    doc = session_transcript_to_atif_v2(t)
    assert atif.validate_document(doc) == []

    m = doc.trajectories[0].steps[1].metrics
    assert m is not None
    # Inclusive: 100 + 40 + 10 = 150, mapped once
    assert m.input_tokens == 150
    assert m.output_tokens == 25
    assert m.cache_read_tokens == 40
    assert m.cache_write_tokens == 10
    assert m.cost_usd is None

    fm = doc.trajectories[0].trajectory.final_metrics
    assert fm is not None
    assert fm.total_input_tokens == 150
    assert fm.total_output_tokens == 25
    assert fm.total_cache_read_tokens == 40
    assert fm.total_cache_write_tokens == 10
    assert fm.total_cost_usd is None


# ---------------------------------------------------------------------------
# NDJSON round-trip & v1 downgrade contract
# ---------------------------------------------------------------------------


def test_v2_ndjson_roundtrip_and_v1_downgrade():
    t = _make_transcript(
        [
            NormalizedMessage(role="user", content="ping"),
            NormalizedMessage(role="assistant", content="pong"),
        ]
    )
    ndjson = transcript_to_atif_v2_ndjson(t)
    loaded = atif.loads(ndjson.encode("utf-8"))
    assert atif.validate_document(loaded) == []
    assert len(loaded.trajectories) == 1

    v1_dict = atif_v2_to_v1_dict(loaded)
    assert v1_dict["session_id"] == "test-session-v2"
    assert len(v1_dict["steps"]) == 2


# ---------------------------------------------------------------------------
# GptmeAdapter: detect, import_path, import_stream, entry-point discovery
# ---------------------------------------------------------------------------


def _sample_gptme_jsonl() -> bytes:
    records = [
        {"role": "system", "content": "System prompt", "timestamp": "2026-12-26T10:00:00Z"},
        {"role": "user", "content": "List files", "timestamp": "2026-12-26T10:00:01Z"},
        {
            "role": "assistant",
            "content": '@shell(call_abc): {"command": "ls"}',
            "timestamp": "2026-12-26T10:00:02Z",
            "metadata": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 50, "output_tokens": 12, "cache_read_tokens": 20},
            },
        },
        {
            "role": "system",
            "content": "Ran command:\n```stdout\nREADME.md\n```",
            "timestamp": "2026-12-26T10:00:03Z",
            "call_id": "call_abc",
        },
    ]
    return ("\n".join(json.dumps(r) for r in records) + "\n").encode("utf-8")


def test_gptme_adapter_detect():
    adapter = GptmeAdapter()
    assert adapter.detect(_sample_gptme_jsonl(), filename="conversation.jsonl") is True
    assert adapter.detect(b'{"type":"user","parentUuid":"123"}\n') is False
    assert adapter.detect(b"not json\n") is False


def test_gptme_adapter_detects_a_sample_cut_inside_the_first_record():
    adapter = GptmeAdapter()
    raw = json.dumps({"role": "system", "content": "x\u2028" * 5000}, ensure_ascii=False).encode()
    assert adapter.detect(raw + b"\n") is True
    assert adapter.detect(raw[:512]) is True
    # A broken record that is complete is not a cut one.
    assert adapter.detect(raw[:512] + b"\n") is False
    assert adapter.detect(b'{"type": "user", "message": {"role": "user", "content": "x') is False


def test_gptme_adapter_import_path_and_stream(tmp_path: Path):
    adapter = GptmeAdapter()
    src = tmp_path / "conversation.jsonl"
    dst = tmp_path / "out.atif.jsonl"
    raw = _sample_gptme_jsonl()
    src.write_bytes(raw)

    res_path = adapter.import_path(src, dst)
    assert res_path.from_format == "gptme"
    assert res_path.to_format == "atif@2.0"
    assert res_path.records_written >= 3

    doc_from_path = atif.loads(dst.read_bytes())
    assert atif.validate_document(doc_from_path) == []

    # Verify _normalize_gptme parsed the @shell(call_abc) tool call and linked its result
    agent_steps = [s for s in doc_from_path.trajectories[0].steps if s.source == "agent"]
    assert len(agent_steps) == 1
    assert agent_steps[0].actions is not None
    assert agent_steps[0].actions[0].action_id == "call_abc"
    assert agent_steps[0].actions[0].name == "shell"
    assert agent_steps[0].actions[0].output is not None
    assert "README.md" in (agent_steps[0].actions[0].output[0].text or "")

    # Stream path produces an equally valid document
    out_buf = io.BytesIO()
    res_stream = adapter.import_stream(io.BytesIO(raw), out_buf)
    assert res_stream.records_written == res_path.records_written
    doc_from_stream = atif.loads(out_buf.getvalue())
    assert atif.validate_document(doc_from_stream) == []

    # The same bytes give the same document, and neither names a local path.
    again = io.BytesIO()
    adapter.import_stream(io.BytesIO(raw), again)
    assert again.getvalue() == out_buf.getvalue()
    assert b"gptme-atif-" not in out_buf.getvalue()
    assert str(tmp_path).encode() not in dst.read_bytes()


def test_gptme_adapter_split_record_keeps_its_known_cost(tmp_path: Path):
    """One assistant record with prose, a call and trailing prose has one cost.

    The reader splits it into three messages and puts the usage on the first, so
    the others must not read as records with an unknown cost. The log is named
    ``session.jsonl``: the adapter must not depend on the ``conversation.jsonl`` name.
    """
    records = [
        {"role": "user", "content": "List files", "timestamp": "2026-12-26T10:00:01Z"},
        {
            "role": "assistant",
            "content": 'Running ls\n@shell(c1): {"command": "ls"}\nDone.',
            "timestamp": "2026-12-26T10:00:02Z",
            "metadata": {"usage": {"input_tokens": 10, "output_tokens": 3, "cost": 0.01}},
        },
        {"role": "system", "content": "ok", "timestamp": "2026-12-26T10:00:03Z", "call_id": "c1"},
    ]
    src = tmp_path / "session.jsonl"
    src.write_bytes(("\n".join(json.dumps(r) for r in records) + "\n").encode())
    dst = tmp_path / "out.atif.jsonl"
    GptmeAdapter().import_path(src, dst)

    traj = atif.loads(dst.read_bytes()).trajectories[0]
    agent_steps = [s for s in traj.steps if s.source == "agent"]
    assert agent_steps[0].actions is not None
    assert agent_steps[0].actions[0].action_id == "c1"
    assert agent_steps[0].metrics is not None
    assert agent_steps[0].metrics.cost_usd == pytest.approx(0.01)
    fm = traj.trajectory.final_metrics
    assert fm is not None
    assert fm.total_cost_usd == pytest.approx(0.01)
    assert fm.total_input_tokens == 10


def test_gptme_adapter_import_path_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    log = tmp_path / "2026-12-26-my-chat"
    log.mkdir()
    (log / "conversation.jsonl").write_bytes(_sample_gptme_jsonl())
    monkeypatch.chdir(log)
    GptmeAdapter().import_path(Path("conversation.jsonl"), Path("out.jsonl"))
    doc = atif.loads(Path("out.jsonl").read_bytes())
    assert doc.trajectories[0].session_id == "2026-12-26-my-chat"


def test_gptme_adapter_entry_point_discovery():
    import atif.adapters as adapters

    installed = entry_points(group="atif.adapters", name="gptme")
    assert [ep.value for ep in installed] == ["gptme_sessions.atif_adapter:GptmeAdapter"]
    adapters.reset_registry_cache()
    info_list = adapters.list_adapters(load=True)
    formats = {info.format for info in info_list}
    assert "gptme" in formats


@pytest.mark.parametrize("interleaved", [False, True])
def test_gptme_adapter_pairs_idless_results_in_call_order(interleaved):
    calls = [
        {"role": "assistant", "content": "```shell\nprintf first\n```"},
        {"role": "assistant", "content": "```shell\nfalse\n```"},
    ]
    results = [
        {
            "role": "system",
            "content": "Ran command: printf first\nfirst",
            "timestamp": "2026-12-26T10:00:03Z",
        },
        {
            "role": "system",
            "content": "Ran command: false\nError: exit 1",
            "timestamp": "2026-12-26T10:00:04Z",
        },
    ]
    records = [calls[0], results[0], calls[1], results[1]] if interleaved else calls + results
    raw = "\n".join(json.dumps(r) for r in records).encode()
    output = io.BytesIO()
    GptmeAdapter().import_stream(io.BytesIO(raw), output)
    doc = atif.loads(output.getvalue())
    steps = doc.trajectories[0].steps
    assert len(steps) == (2 if interleaved else 1)
    actions = [action for step in steps for action in step.actions]
    for action, result in zip(actions, results, strict=True):
        assert action.output is not None
        assert [p.text for p in action.output] == [result["content"]]
        assert action.end_time.replace("+00:00", "Z") == result["timestamp"]


@pytest.mark.parametrize("same_reply", [False, True])
def test_v2_call_after_a_result_is_a_new_step_unless_it_is_the_same_reply(same_reply):
    messages = []
    for call_id, tokens in [("a", 10), ("b", 20)]:
        carried = same_reply and call_id == "b"
        messages += [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Read",
                tool_call_id=call_id,
                usage=None if carried else {"input_tokens": tokens},
                usage_carried=carried,
            ),
            NormalizedMessage(role="tool_result", content=call_id, tool_call_id=call_id),
        ]
    doc = session_transcript_to_atif_v2(_make_transcript(messages))
    assert atif.validate_document(doc) == []
    steps = doc.trajectories[0].steps
    assert [[a.action_id for a in s.actions] for s in steps] == (
        [["a", "b"]] if same_reply else [["a"], ["b"]]
    )
    assert [s.metrics.input_tokens for s in steps] == ([10] if same_reply else [10, 20])
    assert [a.output[0].text for s in steps for a in s.actions] == ["a", "b"]


def test_v2_claude_reply_split_by_its_results_is_one_step():
    # Claude Code writes one record per block; results can come between them.
    from gptme_sessions.transcript import _normalize_cc

    def call(block_id: str) -> dict:
        return {
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "tool_use", "id": block_id, "name": "Read", "input": {}}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        }

    def result(block_id: str) -> dict:
        return {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": block_id}]},
        }

    messages = _normalize_cc([call("a"), result("a"), call("b"), result("b")])
    doc = session_transcript_to_atif_v2(_make_transcript(messages, harness="claude-code"))
    assert atif.validate_document(doc) == []
    steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert [[a.action_id for a in s.actions] for s in steps] == [["a", "b"]]
    assert (steps[0].metrics.input_tokens, steps[0].metrics.output_tokens) == (10, 5)


@pytest.mark.parametrize("reply_id", [None, "msg_1"])
def test_v1_reasoning_fills_empty_pending_step(reply_id):
    transcript = _make_transcript(
        [
            NormalizedMessage(role="assistant", content="", reply_id=reply_id),
            NormalizedMessage(
                role="assistant", content="thought", is_reasoning=True, reply_id=reply_id
            ),
        ]
    )
    steps = session_transcript_to_atif(transcript)["steps"]
    assert len(steps) == 1
    assert steps[0]["message"] == "thought"
    assert steps[0]["extra"]["is_reasoning"] is True


@pytest.mark.parametrize("version", [1, 2])
def test_positional_normalized_message_keeps_carried_call_group(version):
    carried = NormalizedMessage(
        "assistant", "", None, "Read", {}, None, False, "b", False, None, None, None, True
    )
    transcript = _make_transcript(
        [
            NormalizedMessage(role="assistant", content="", tool_name="Read", tool_call_id="a"),
            NormalizedMessage(role="tool_result", content="ok", tool_call_id="a"),
            carried,
        ]
    )
    if version == 1:
        steps = session_transcript_to_atif(transcript)["steps"]
        groups = [[c["tool_call_id"] for c in s.get("tool_calls", [])] for s in steps]
    else:
        doc = session_transcript_to_atif_v2(transcript)
        assert atif.validate_document(doc) == []
        groups = [[a.action_id for a in s.actions] for s in doc.trajectories[0].steps]
    assert groups == [["a", "b"]]
    assert carried.usage_carried is True
    assert carried.reply_id is None


@pytest.mark.parametrize(
    "block_types,reasoning_only",
    [
        (["thinking", "thinking"], True),
        (["thinking", "text"], False),
        (["text", "thinking"], False),
        (["thinking", "tool_use"], False),
    ],
)
def test_claude_v1_reasoning_flag_describes_whole_step(block_types, reasoning_only):
    from gptme_sessions.transcript import _normalize_cc

    records = []
    for index, block_type in enumerate(block_types):
        block = (
            {"type": "tool_use", "id": "a", "name": "Read", "input": {}}
            if block_type == "tool_use"
            else {"type": block_type, block_type: f"fragment {index}"}
        )
        records.append({"type": "assistant", "message": {"id": "msg_1", "content": [block]}})
    transcript = _make_transcript(
        _normalize_cc(records, include_reasoning=True), harness="claude-code"
    )
    steps = session_transcript_to_atif(transcript)["steps"]
    assert len(steps) == 1
    assert bool(steps[0].get("extra", {}).get("is_reasoning")) is reasoning_only
    for index, block_type in enumerate(block_types):
        if block_type != "tool_use":
            assert f"fragment {index}" in steps[0]["message"]


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("fragment_type", ["text", "thinking", "thinking-and-text"])
@pytest.mark.parametrize("same_reply", [False, True])
def test_claude_text_fragment_after_result_keeps_reply_group(version, fragment_type, same_reply):
    from gptme_sessions.transcript import _normalize_cc

    def assistant(reply_id, content):
        return {
            "type": "assistant",
            "message": {
                "id": reply_id,
                "content": content,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        }

    def call(call_id):
        return {"type": "tool_use", "id": call_id, "name": "Read", "input": {}}

    def result(call_id):
        return {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": call_id, "content": "ok"}]
            },
        }

    reply_id = "msg_1" if same_reply else "msg_2"
    fragment_key = "thinking" if fragment_type == "thinking" else "text"
    fragment = [{"type": fragment_type, fragment_key: "Also checking b."}]
    if fragment_type == "thinking-and-text":
        fragment = [
            {"type": "thinking", "thinking": "Reasoning about b."},
            {"type": "text", "text": "Also checking b."},
        ]
    records = [
        assistant("msg_1", [call("a")]),
        result("a"),
        assistant(reply_id, fragment),
        assistant(reply_id, [call("b")]),
        result("b"),
    ]
    transcript = _make_transcript(
        _normalize_cc(records, include_reasoning=True), harness="claude-code"
    )
    if version == 1:
        steps = session_transcript_to_atif(transcript)["steps"]
        groups = [[c["tool_call_id"] for c in s.get("tool_calls", [])] for s in steps]
        tokens = [s["metrics"]["prompt_tokens"] for s in steps]
        # A mixed reply is not a reasoning-only step: hiding it would hide calls.
        assert all(not s.get("extra", {}).get("is_reasoning") for s in steps)
        assert "Also checking b." in steps[-1]["message"]
        if fragment_type == "thinking-and-text":
            assert "Reasoning about b." in steps[-1]["message"]
            if not same_reply:
                assert not steps[0].get("extra", {}).get("is_reasoning")
                assert "Reasoning about b." not in steps[0]["message"]
        assert [r["source_call_id"] for s in steps for r in s["observation"]["results"]] == [
            "a",
            "b",
        ]
    else:
        doc = session_transcript_to_atif_v2(transcript)
        assert atif.validate_document(doc) == []
        steps = doc.trajectories[0].steps
        groups = [[a.action_id for a in s.actions] for s in steps]
        tokens = [s.metrics.input_tokens for s in steps]
        assert any(
            p.text == "Also checking b." or (p.reasoning and p.reasoning.text == "Also checking b.")
            for p in steps[-1].content
        )
        if fragment_type == "thinking-and-text":
            assert any(
                p.reasoning and p.reasoning.text == "Reasoning about b." for p in steps[-1].content
            )
            if not same_reply:
                assert not any(p.reasoning for p in steps[0].content)
        assert [a.output[0].text for s in steps for a in s.actions] == ["ok", "ok"]
    assert groups == ([["a", "b"]] if same_reply else [["a"], ["b"]])
    assert tokens == ([10] if same_reply else [10, 10])


@pytest.mark.parametrize("version", [1, 2])
def test_gptme_new_reply_reasoning_does_not_join_previous_tool_step(version):
    from gptme_sessions.transcript import _normalize_gptme

    records = [
        {
            "role": "assistant",
            "content": "```shell\nprintf ok\n```",
            "metadata": {"usage": {"input_tokens": 10}},
        },
        {"role": "system", "content": "Ran command: printf ok\n```stdout\nok\n```"},
        {
            "role": "assistant",
            "content": "Finished.",
            "reasoning_content": "Reasoning about the next reply.",
            "metadata": {"usage": {"input_tokens": 20}},
        },
    ]
    transcript = _make_transcript(_normalize_gptme(records, include_reasoning=True))
    assert any(m.is_reasoning and m.usage_carried for m in transcript.messages)
    if version == 1:
        steps = session_transcript_to_atif(transcript)["steps"]
        assert len(steps[0]["tool_calls"]) == 1
        assert "Reasoning about" not in steps[0]["message"]
        assert not steps[0].get("extra", {}).get("is_reasoning")
        assert any("Reasoning about" in s["message"] for s in steps[1:])
    else:
        doc = session_transcript_to_atif_v2(transcript)
        assert atif.validate_document(doc) == []
        steps = doc.trajectories[0].steps
        assert len(steps[0].actions) == 1
        assert not any(p.reasoning for p in steps[0].content)
        assert any(p.reasoning for s in steps[1:] for p in s.content)


@pytest.mark.parametrize("version", [1, 2])
def test_claude_late_reply_fragment_does_not_join_a_different_reply(version):
    from gptme_sessions.transcript import _normalize_cc

    records = []
    for block_id, msg_id, tokens in [("a", "msg_1", 10), ("c", "msg_2", 20), ("b", "msg_1", 10)]:
        records += [
            {
                "type": "assistant",
                "message": {
                    "id": msg_id,
                    "content": [{"type": "tool_use", "id": block_id, "name": "Read", "input": {}}],
                    "usage": {"input_tokens": tokens, "output_tokens": 5},
                },
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": block_id}]},
            },
        ]
    transcript = _make_transcript(_normalize_cc(records), harness="claude-code")
    if version == 1:
        steps = session_transcript_to_atif(transcript)["steps"]
        groups = [[call["tool_call_id"] for call in step.get("tool_calls", [])] for step in steps]
    else:
        doc = session_transcript_to_atif_v2(transcript)
        assert atif.validate_document(doc) == []
        groups = [
            [action.action_id for action in step.actions] for step in doc.trajectories[0].steps
        ]
    assert [group for group in groups if group] == [["a"], ["c"], ["b"]]


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("first_block_type", ["tool_use", "text", "thinking"])
@pytest.mark.parametrize(
    "reply_ids, expected_tokens",
    [
        (["msg_1", "msg_1", "msg_1"], [10]),
        (["msg_1", "msg_2", "msg_2"], [10, 20]),
        (["msg_1", "msg_2", "msg_1"], [10, 20, 0]),
    ],
    ids=["same-reply", "different-reply", "late-fragment"],
)
def test_claude_reply_boundary_before_tool_results(
    version, first_block_type, reply_ids, expected_tokens
):
    from gptme_sessions.transcript import _normalize_cc

    def call(call_id):
        return {"type": "tool_use", "id": call_id, "name": "Read", "input": {}}

    first_block = {
        "tool_use": call("a"),
        "text": {"type": "text", "text": "First reply."},
        "thinking": {"type": "thinking", "thinking": "First thought."},
    }[first_block_type]
    records = [
        {
            "type": "assistant",
            "message": {
                "id": reply_id,
                "content": [block],
                "usage": {"input_tokens": 10 if reply_id == "msg_1" else 20},
            },
        }
        for reply_id, block in zip(reply_ids, [first_block, call("b"), call("c")])
    ]
    call_ids = (["a"] if first_block_type == "tool_use" else []) + ["b", "c"]
    # All results arrive after all calls, in reverse order. IDs retain ownership.
    records += [
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": call_id, "content": call_id}]
            },
        }
        for call_id in reversed(call_ids)
    ]
    transcript = _make_transcript(
        _normalize_cc(records, include_reasoning=True), harness="claude-code"
    )
    first_calls = call_ids[:-2]
    expected_groups = {
        1: [call_ids],
        2: [first_calls, ["b", "c"]],
        3: [first_calls, ["b"], ["c"]],
    }[len(expected_tokens)]
    if version == 1:
        steps = session_transcript_to_atif(transcript)["steps"]
        groups = [[c["tool_call_id"] for c in s.get("tool_calls", [])] for s in steps]
        tokens = [s.get("metrics", {}).get("prompt_tokens", 0) for s in steps]
        for step in steps:
            assert sorted(
                r["content"] for r in step.get("observation", {}).get("results", [])
            ) == sorted(c["tool_call_id"] for c in step.get("tool_calls", []))
    else:
        doc = session_transcript_to_atif_v2(transcript)
        assert atif.validate_document(doc) == []
        steps = doc.trajectories[0].steps
        groups = [[a.action_id for a in s.actions] for s in steps]
        tokens = [s.metrics.input_tokens if s.metrics else 0 for s in steps]
        assert all(a.output[0].text == a.action_id for s in steps for a in s.actions)
    assert groups == expected_groups
    if first_block_type == "thinking" and len(expected_tokens) == 3:
        # The reader moves usage from reasoning to that reply's first visible call.
        expected_tokens = [0, 20, 10]
    assert tokens == expected_tokens


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("trailing", [False, True], ids=["mid-session", "at-end"])
@pytest.mark.parametrize("fragments", [1, 2])
@pytest.mark.parametrize(
    "second_id, expected_tokens",
    [("msg_2", [10, 20]), ("msg_1", [10])],
    ids=["different-reply", "same-reply"],
)
def test_claude_usage_only_reply_keeps_its_own_step(
    version, trailing, fragments, second_id, expected_tokens
):
    """gptme/gptme-contrib#4206: a reply that showed nothing keeps its ID."""
    from gptme_sessions.transcript import _normalize_cc

    def reply(msg_id, content, tokens):
        return {
            "type": "assistant",
            "message": {
                "id": msg_id,
                "model": "same-model",
                "content": content,
                "usage": {"input_tokens": tokens},
            },
        }

    # A second fragment of the empty reply (hidden thinking) repeats its usage.
    empty = [reply("msg_1", [], 10), reply("msg_1", [{"type": "thinking", "thinking": "x"}], 10)]
    records = [
        *empty[:fragments],
        reply(second_id, [{"type": "text", "text": "done"}], 20 if second_id == "msg_2" else 10),
    ]
    if trailing:
        # The empty reply comes last: its placeholder is placed at the end.
        records.reverse()
        expected_tokens = expected_tokens[::-1]
    transcript = _make_transcript(_normalize_cc(records), harness="claude-code")
    if version == 1:
        steps = session_transcript_to_atif(transcript)["steps"]
        texts = [s["message"] for s in steps]
        tokens = [s.get("metrics", {}).get("prompt_tokens", 0) for s in steps]
    else:
        doc = session_transcript_to_atif_v2(transcript)
        assert atif.validate_document(doc) == []
        steps = doc.trajectories[0].steps
        texts = ["".join(p.text or "" for p in s.content) for s in steps]
        tokens = [s.metrics.input_tokens if s.metrics else 0 for s in steps]
    assert tokens == expected_tokens
    assert "done" in texts
    assert sum(tokens) == sum(expected_tokens)


@pytest.mark.parametrize(
    "content",
    ["```shell\nls -la\n```", '@shell(c1): {"command": "ls -la"}'],
    ids=["fenced", "native"],
)
def test_gptme_adapter_canonical_shell_command(content):
    raw = json.dumps({"role": "assistant", "content": content}).encode()
    output = io.BytesIO()
    GptmeAdapter().import_stream(io.BytesIO(raw), output)
    (action,) = atif.loads(output.getvalue()).trajectories[0].steps[0].actions
    assert action.canonical.shell_command.command == "ls -la"
    # The recorded arguments stay as gptme's reader gave them.
    assert action.arguments == (
        {"content": "ls -la"} if content.startswith("```") else {"command": "ls -la"}
    )


@pytest.mark.parametrize("separate_steps", [False, True])
@pytest.mark.parametrize("unknown_first", [False, True])
@pytest.mark.parametrize("unknown_usage", [{"input_tokens": 20}, None, {}])
def test_v2_partial_cost_is_unknown(separate_steps, unknown_first, unknown_usage):
    usages = [{"input_tokens": 10, "cost": 0.01}, unknown_usage]
    if unknown_first:
        usages.reverse()
    # Reasoning shares a step with the text after it; two texts would not.
    messages = [
        NormalizedMessage(
            role="assistant", content="first", usage=usages[0], is_reasoning=not separate_steps
        )
    ]
    if separate_steps:
        messages.append(NormalizedMessage(role="user", content="next"))
    messages.append(NormalizedMessage(role="assistant", content="second", usage=usages[1]))
    doc = session_transcript_to_atif_v2(_make_transcript(messages))
    assert atif.validate_document(doc) == []
    fm = doc.trajectories[0].trajectory.final_metrics
    assert fm.total_input_tokens == (30 if unknown_usage else 10)
    assert fm.total_cost_usd is None
    if not separate_steps:
        assert doc.trajectories[0].steps[0].metrics.cost_usd is None


@pytest.mark.parametrize("cost", [0.0, 0.01])
def test_v2_complete_cost_is_summed(cost):
    doc = session_transcript_to_atif_v2(
        _make_transcript(
            [
                NormalizedMessage(
                    role="assistant", content="first", usage={"input_tokens": 10, "cost": cost}
                ),
                NormalizedMessage(role="user", content="next"),
                NormalizedMessage(
                    role="assistant", content="second", usage={"input_tokens": 20, "cost_usd": cost}
                ),
            ]
        )
    )
    assert doc.trajectories[0].trajectory.final_metrics.total_cost_usd == pytest.approx(2 * cost)


@pytest.mark.parametrize("role", [[], {}, None, 1])
def test_gptme_adapter_rejects_non_string_roles(role):
    sample = (json.dumps({"role": role, "content": "hello"}) + "\n").encode()
    assert GptmeAdapter().detect(sample) is False
