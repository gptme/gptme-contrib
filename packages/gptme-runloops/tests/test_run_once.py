"""Tests for one-shot, resumable runs (Executor.run_once + the `run` CLI).

The backend CLIs are mocked at run_captured; tests assert the argv plumbing
per backend (resume, model, tool restriction) and the result parsing.
"""

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from gptme_runloops.cli import main
from gptme_runloops.utils import run_once as ro
from gptme_runloops.utils.executor import (
    ClaudeCodeExecutor,
    CodexExecutor,
    GptmeExecutor,
    GrokBuildExecutor,
    get_executor,
    list_backends,
)
from gptme_runloops.utils.run_once import ResumeNotSupportedError, RunOnceResult

WS = Path("/tmp")
SID = "1403ce9d-3940-4716-9ddf-f22e2e3f824a"


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> MagicMock:
    return MagicMock(stdout=stdout, stderr=stderr, returncode=returncode)


def _argv(mock_run: MagicMock) -> list[str]:
    return mock_run.call_args[0][0]


# --- claude-code ---


def _cc_json(**over) -> str:
    out = {
        "result": "done",
        "session_id": SID,
        "is_error": False,
        "total_cost_usd": 0.12,
        "modelUsage": {
            "claude-haiku-4-5": {"outputTokens": 10},
            "claude-opus-4-8": {"outputTokens": 900},
        },
    }
    out.update(over)
    return json.dumps(out)


def test_claude_fresh_with_allowlist():
    with patch.object(ro, "run_captured", return_value=_proc(_cc_json())) as run:
        r = ClaudeCodeExecutor().run_once(
            "hi", WS, 60, model="opus", allowed_tools=["Read", "Bash(ls:*)"]
        )
    argv = _argv(run)
    assert argv[:3] == ["claude", "-p", "hi"]
    assert "--resume" not in argv
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--allowedTools") + 1 :][:2] == ["Read", "Bash(ls:*)"]
    assert "--dangerously-skip-permissions" not in argv
    assert r.session_id == SID
    assert r.model == "claude-opus-4-8"  # main model, not the subagent's
    assert r.result == "done" and not r.is_error and r.agent_output
    assert r.cost_usd == 0.12 and r.resumed is False


def test_claude_resume_and_default_permissions():
    with patch.object(ro, "run_captured", return_value=_proc(_cc_json())) as run:
        r = ClaudeCodeExecutor().run_once("more", WS, 60, resume=SID)
    argv = _argv(run)
    assert argv[argv.index("--resume") + 1] == SID
    assert "--dangerously-skip-permissions" in argv
    assert r.resumed is True


def test_claude_rejected_resume_has_no_agent_output():
    proc = _proc("", "No conversation found with session ID", returncode=1)
    with patch.object(ro, "run_captured", return_value=proc):
        r = ClaudeCodeExecutor().run_once("more", WS, 60, resume=SID)
    assert r.is_error and not r.agent_output
    assert "No conversation found" in r.result


def test_claude_strips_nesting_env(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    with patch.object(ro, "run_captured", return_value=_proc(_cc_json())) as run:
        ClaudeCodeExecutor().run_once("hi", WS, 60, env={"X": "1"})
    env = run.call_args.kwargs["env"]
    assert "CLAUDECODE" not in env and env["X"] == "1"


def _cc_stream(*events: dict) -> str:
    return "\n".join(json.dumps(e) for e in events)


def _assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _text(t: str) -> dict:
    return {"type": "text", "text": t}


def _result_event(**over) -> dict:
    return {**json.loads(_cc_json()), "type": "result", **over}


def test_claude_report_joins_every_assistant_text_turn():
    stdout = _cc_stream(
        {"type": "system", "subtype": "init"},
        _assistant(_text("Candidates: A, B, C.")),
        _assistant({"type": "thinking", "thinking": "hmm"}, {"type": "tool_use"}),
        {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
        _assistant(_text("  Analysis of A.  "), _text("")),
        _assistant(_text("Report above.")),
        _result_event(result="Report above."),
    )
    with patch.object(ro, "run_captured", return_value=_proc(stdout)) as run:
        r = ClaudeCodeExecutor().run_once("hi", WS, 60, resume=SID, report=True)
    argv = _argv(run)
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in argv  # required for stream-json under -p
    assert argv[argv.index("--resume") + 1] == SID
    assert r.report_text == "Candidates: A, B, C.\n\nAnalysis of A.\n\nReport above."
    assert r.result == "Report above."  # final-message contract unchanged
    assert r.session_id == SID and r.cost_usd == 0.12 and r.resumed is True
    assert r.model == "claude-opus-4-8" and not r.is_error and r.agent_output
    assert r.to_dict()["report_text"] == r.report_text


def test_claude_report_defaults_off():
    with patch.object(ro, "run_captured", return_value=_proc(_cc_json())) as run:
        r = ClaudeCodeExecutor().run_once("hi", WS, 60)
    argv = _argv(run)
    assert argv[argv.index("--output-format") + 1] == "json"
    assert "--verbose" not in argv
    assert r.report_text is None


def test_claude_report_without_text_turns_is_none():
    stdout = _cc_stream(_assistant({"type": "tool_use"}), _result_event())
    with patch.object(ro, "run_captured", return_value=_proc(stdout)):
        r = ClaudeCodeExecutor().run_once("hi", WS, 60, report=True)
    assert r.report_text is None and r.result == "done"


def test_claude_report_failure_keeps_error_semantics():
    stdout = _cc_stream(
        _assistant(_text("partial")), _result_event(result="", is_error=True)
    )
    with patch.object(ro, "run_captured", return_value=_proc(stdout, "boom", 1)):
        r = ClaudeCodeExecutor().run_once("hi", WS, 60, report=True)
    assert r.is_error and r.agent_output
    assert r.report_text == "partial"


def test_claude_report_tolerates_garbage_lines():
    stdout = "not json\n[1]\n" + _cc_stream(_assistant(_text("ok")), _result_event())
    with patch.object(ro, "run_captured", return_value=_proc(stdout)):
        r = ClaudeCodeExecutor().run_once("hi", WS, 60, report=True)
    assert r.report_text == "ok" and r.result == "done"


def test_report_rejected_on_other_backends():
    for ex in (CodexExecutor(), GptmeExecutor()):
        with pytest.raises(ValueError, match="report"):
            ex.run_once("hi", WS, 60, report=True)


def test_claude_rejects_sandbox():
    with pytest.raises(ValueError):
        ClaudeCodeExecutor().run_once("hi", WS, 60, sandbox="read-only")


@pytest.mark.parametrize(
    "subtype",
    [
        "error_during_execution",
        "error_max_turns",
        "error_max_budget_usd",
        "error_max_structured_output_retries",
        "unknown_future_subtype",
    ],
)
@pytest.mark.parametrize("report", [False, True])
def test_claude_explicit_non_success_preserves_partial_output(subtype, report):
    payload = {"subtype": subtype, "result": "Partial work"}
    stdout = (
        _cc_stream(_assistant(_text("partial report")), _result_event(**payload))
        if report
        else _cc_json(**payload)
    )
    with patch.object(ro, "run_captured", return_value=_proc(stdout)):
        r = ClaudeCodeExecutor().run_once("more", WS, 60, resume=SID, report=report)
    assert r.report_text == ("partial report" if report else None)
    assert r.is_error and r.exit_code == 1
    assert r.result == "Partial work" and r.agent_output
    assert r.session_id == SID and r.resumed
    assert r.model == "claude-opus-4-8" and r.cost_usd == 0.12


@pytest.mark.parametrize("text", ["", " ", "\n\t"])
@pytest.mark.parametrize("report", [False, True])
def test_claude_blank_result_is_not_success(text, report):
    payload = {"subtype": "success", "result": text}
    stdout = (
        _cc_stream(_assistant(_text("partial report")), _result_event(**payload))
        if report
        else _cc_json(**payload)
    )
    with patch.object(ro, "run_captured", return_value=_proc(stdout)):
        r = ClaudeCodeExecutor().run_once("hi", WS, 60, report=report)
    assert r.report_text == ("partial report" if report else None)
    assert r.is_error
    assert r.agent_output == (bool(text) or report)
    assert r.session_id == SID


@pytest.mark.parametrize("subtype", ["success", None])
@pytest.mark.parametrize("report", [False, True])
def test_claude_success_and_legacy_result(subtype, report):
    payload = {} if subtype is None else {"subtype": subtype}
    payload["result"] = "  done\n"
    stdout = (
        _cc_stream(_assistant(_text("full report")), _result_event(**payload))
        if report
        else _cc_json(**payload)
    )
    with patch.object(ro, "run_captured", return_value=_proc(stdout)):
        r = ClaudeCodeExecutor().run_once("hi", WS, 60, report=report)
    assert r.report_text == ("full report" if report else None)
    assert not r.is_error and r.agent_output
    assert r.result == "  done\n"  # Validation must not rewrite useful output.


# --- codex ---


def _codex_side_effect(thread_id: str, text: str, returncode: int = 0):
    def fake_run(cmd, **kwargs):
        out = Path(cmd[cmd.index("-o") + 1])
        if text:
            out.write_text(text + "\n", encoding="utf-8")
        events = [
            {"type": "thread.started", "thread_id": thread_id},
            {"type": "turn.completed", "usage": {}},
        ]
        return _proc("\n".join(json.dumps(e) for e in events), "", returncode)

    return fake_run


def test_codex_fresh():
    with patch.object(
        ro, "run_captured", side_effect=_codex_side_effect(SID, "pong")
    ) as run:
        r = CodexExecutor().run_once("ping", WS, 60, model="gpt-5.5")
    argv = _argv(run)
    assert argv[:3] == ["codex", "exec", "--json"]
    assert "resume" not in argv
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert argv[argv.index("-C") + 1] == str(WS)
    assert argv[argv.index("-m") + 1] == "gpt-5.5"
    assert argv[-1] == "ping"
    assert r.session_id == SID and r.result == "pong" and not r.is_error
    assert r.model == "gpt-5.5"


def test_codex_resume_uses_config_sandbox():
    with patch.object(
        ro, "run_captured", side_effect=_codex_side_effect(SID, "again")
    ) as run:
        r = CodexExecutor().run_once("more", WS, 60, resume=SID, sandbox="read-only")
    argv = _argv(run)
    assert argv[:4] == ["codex", "exec", "resume", "--json"]
    assert 'sandbox_mode="read-only"' in argv
    assert "-s" not in argv and "-C" not in argv
    assert argv[-2:] == [SID, "more"]
    assert r.resumed and r.result == "again"


def test_codex_rejects_allowlist_and_bad_sandbox():
    with pytest.raises(ValueError, match="allowlist"):
        CodexExecutor().run_once("x", WS, 60, allowed_tools=["Read"])
    with pytest.raises(ValueError, match="sandbox"):
        CodexExecutor().run_once("x", WS, 60, sandbox="yolo")


def test_codex_no_message_is_error():
    with patch.object(
        ro, "run_captured", side_effect=_codex_side_effect(SID, "", returncode=1)
    ):
        r = CodexExecutor().run_once("x", WS, 60, resume=SID)
    assert r.is_error and not r.agent_output


# --- gptme ---


def _gptme_stdout(*contents: str, model: str = "openrouter/x/y") -> str:
    lines = [{"type": "message", "role": "user", "content": "hi"}]
    for c in contents:
        lines.append(
            {
                "type": "message",
                "role": "assistant",
                "content": c,
                "metadata": {"model": model, "cost": 0.1},
            }
        )
    return "\n".join(json.dumps(x) for x in lines)


def test_gptme_fresh_names_session(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_LOGS_HOME", str(tmp_path))

    def fake_run(cmd, **kwargs):
        (tmp_path / cmd[cmd.index("--name") + 1]).mkdir()
        return _proc(_gptme_stdout("answer", "<think>x</think>\n@complete(id): {}"))

    with patch.object(ro, "run_captured", side_effect=fake_run) as run:
        r = GptmeExecutor().run_once(
            "q", WS, 60, model="m/x", allowed_tools=["read", "save"]
        )
    argv = _argv(run)
    name = argv[argv.index("--name") + 1]
    assert name.startswith("run-once-")
    assert argv[argv.index("--tools") + 1] == "read,save"
    assert argv[argv.index("--model") + 1] == "m/x"
    assert "--non-interactive" in argv and argv[-1] == "q"
    assert r.session_id == name
    assert r.result == "answer"  # tool-call-only final message skipped
    assert r.model == "openrouter/x/y"
    assert r.cost_usd == pytest.approx(0.2)


def test_gptme_resume_reuses_name(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_LOGS_HOME", str(tmp_path))
    (tmp_path / "run-once-abc").mkdir()
    with patch.object(
        ro, "run_captured", return_value=_proc(_gptme_stdout("ok"))
    ) as run:
        r = GptmeExecutor().run_once("more", WS, 60, resume="run-once-abc")
    argv = _argv(run)
    assert argv[argv.index("--name") + 1] == "run-once-abc"
    assert r.session_id == "run-once-abc" and r.resumed


def test_gptme_unpersisted_session_not_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_LOGS_HOME", str(tmp_path))
    with patch.object(ro, "run_captured", return_value=_proc(_gptme_stdout("ok"))):
        r = GptmeExecutor().run_once("q", WS, 60)
    assert r.session_id is None and r.result == "ok"


# --- shared behavior ---


def test_timeout_result():
    with patch.object(
        ro, "run_captured", side_effect=subprocess.TimeoutExpired("claude", 5)
    ):
        r = ClaudeCodeExecutor().run_once("x", WS, 5, resume=SID)
    assert r.timed_out and r.is_error and r.exit_code == 124
    assert not r.agent_output and r.session_id == SID


def test_grok_build_cannot_resume_or_run_once():
    with pytest.raises(ResumeNotSupportedError):
        GrokBuildExecutor().run_once("x", WS, 60, resume=SID)
    with pytest.raises(NotImplementedError):
        GrokBuildExecutor().run_once("x", WS, 60)


def test_codex_registered():
    assert "codex" in list_backends()
    with patch("shutil.which", return_value="/usr/bin/codex"):
        assert isinstance(get_executor("codex"), CodexExecutor)


def test_codex_execute_uses_run_once():
    res = RunOnceResult("codex", None, SID, "out", 0)
    with patch.object(CodexExecutor, "run_once", return_value=res) as once:
        er = CodexExecutor().execute("p", WS, 60, model="gpt-5.5")
    assert er.exit_code == 0
    assert once.call_args.kwargs["model"] == "gpt-5.5"


# --- `run` CLI ---


def _cli(args: list[str], results: list[RunOnceResult]):
    with (
        patch("shutil.which", return_value="/usr/bin/x"),
        patch(
            "gptme_runloops.utils.executor.Executor.run_once", side_effect=results
        ) as once,
    ):
        res = CliRunner().invoke(main, ["run", "--workspace", "/tmp", *args])
    return res, once


def test_cli_run_prints_json_and_passes_options():
    ok = RunOnceResult("claude-code", "claude-opus-4-8", SID, "hi", 0)
    res, once = _cli(
        [
            "--backend",
            "claude-code",
            "--model",
            "opus",
            "--allowed-tool",
            "Read",
            "--allowed-tool",
            "Edit",
            "prompt",
        ],
        [ok],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["session_id"] == SID and out["model"] == "claude-opus-4-8"
    assert out["is_error"] is False
    kw = once.call_args.kwargs
    assert kw["model"] == "opus" and kw["allowed_tools"] == ["Read", "Edit"]
    assert kw["resume"] is None
    assert kw["report"] is False


def test_cli_resume_failure_errors_by_default():
    rejected = RunOnceResult(
        "codex", None, SID, "no such thread", 1, True, agent_output=False
    )
    res, once = _cli(["--backend", "codex", "--resume", SID, "more"], [rejected])
    assert res.exit_code == 1
    assert json.loads(res.output)["is_error"] is True
    assert once.call_count == 1


def test_cli_resume_failure_fresh_fallback(tmp_path):
    rejected = RunOnceResult(
        "codex", None, SID, "no such thread", 1, True, agent_output=False
    )
    fresh = RunOnceResult("codex", None, "new-id", "done", 0)
    fb = tmp_path / "fb.txt"
    fb.write_text("context + more")
    res, once = _cli(
        [
            "--backend",
            "codex",
            "--resume",
            SID,
            "--on-resume-failure",
            "fresh",
            "--fallback-prompt-file",
            str(fb),
            "more",
        ],
        [rejected, fresh],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["resume_failed"] is True and out["session_id"] == "new-id"
    assert once.call_args_list[1].args[0] == "context + more"
    assert once.call_args_list[1].kwargs["resume"] is None


def test_cli_no_fallback_when_resumed_session_ran():
    # The session ran and reported an error: never re-run it fresh.
    ran = RunOnceResult("claude-code", None, SID, "tool denied", 1, True)
    res, once = _cli(
        [
            "--backend",
            "claude-code",
            "--resume",
            SID,
            "--on-resume-failure",
            "fresh",
            "x",
        ],
        [ran],
    )
    assert res.exit_code == 1 and once.call_count == 1


@pytest.mark.parametrize("text", ["", " ", "\n\t"])
@pytest.mark.parametrize("subtype", ["success", "error_during_execution"])
def test_cli_no_fresh_fallback_after_streamed_assistant_output(text, subtype):
    stdout = _cc_stream(
        _assistant(_text("Applied the requested edit.")),
        _result_event(result=text, subtype=subtype),
    )
    with (
        patch("shutil.which", return_value="/usr/bin/claude"),
        patch.object(ro, "run_captured", return_value=_proc(stdout)) as run,
    ):
        res = CliRunner().invoke(
            main,
            [
                "run",
                "--workspace",
                str(WS),
                "--backend",
                "claude-code",
                "--resume",
                SID,
                "--on-resume-failure",
                "fresh",
                "--report",
                "more",
            ],
        )
    assert res.exit_code == 1, res.output
    out = json.loads(res.output)
    assert out["is_error"] and out["agent_output"]
    assert out["report_text"] == "Applied the requested edit."
    assert out["session_id"] == SID and out["resumed"]
    assert run.call_count == 1
    assert _argv(run)[_argv(run).index("--resume") + 1] == SID


def test_cli_unsupported_resume_is_usage_error():
    with patch(
        "gptme_runloops.utils.executor._resolve_grok_build_binary", return_value="/x"
    ):
        res = CliRunner().invoke(
            main,
            [
                "run",
                "--workspace",
                "/tmp",
                "--backend",
                "grok-build",
                "--resume",
                SID,
                "x",
            ],
        )
    assert res.exit_code == 2
    assert "resume is not supported" in res.output


def test_cli_backend_from_env(monkeypatch):
    monkeypatch.setenv("AGENT_BACKEND", "codex")
    ok = RunOnceResult("codex", None, SID, "hi", 0)
    with (
        patch("shutil.which", return_value="/usr/bin/x"),
        patch.object(CodexExecutor, "run_once", return_value=ok) as once,
    ):
        res = CliRunner().invoke(main, ["run", "--workspace", "/tmp", "p"])
    assert res.exit_code == 0, res.output
    assert once.called


def test_gptme_visible_text_strips_markdown_tool_blocks():
    msg = "Here you go.\n```save out.txt\ncontent\n```\n```python\nx = 1\n```\n```complete\n```"
    assert ro.gptme_visible_text(msg) == "Here you go.\n\n```python\nx = 1\n```"
    assert ro.gptme_visible_text("```complete\n```") == ""


def test_codex_model_falls_back_to_config(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('model = "gpt-9"\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with patch.object(ro, "run_captured", side_effect=_codex_side_effect(SID, "ok")):
        r = CodexExecutor().run_once("x", WS, 60)
    assert r.model == "gpt-9"


def test_cli_report_flag_prints_report_text():
    r = RunOnceResult("claude-code", None, SID, "done", 0, report_text="a\n\nb")
    res, once = _cli(["--backend", "claude-code", "--report", "p"], [r])
    assert res.exit_code == 0, res.output
    assert once.call_args.kwargs["report"] is True
    assert json.loads(res.output)["report_text"] == "a\n\nb"


def _cc_error_result(subtype: str, num_turns: int) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": subtype,
            "is_error": True,
            "duration_ms": 91234,
            "num_turns": num_turns,
            "session_id": SID,
            "total_cost_usd": 0.83,
            "errors": ["API Error: 529 overloaded"],
        }
    )


def _invoke_resume_fresh(backend: str, binary: str, proc: MagicMock):
    with (
        patch("shutil.which", return_value=binary),
        patch.object(ro, "run_captured", return_value=proc) as run,
    ):
        res = CliRunner().invoke(
            main,
            [
                "run",
                "--workspace",
                str(WS),
                "--backend",
                backend,
                "--resume",
                SID,
                "--on-resume-failure",
                "fresh",
                "more",
            ],
        )
    return res, run


@pytest.mark.parametrize("subtype", ["error_during_execution", "error_max_turns"])
def test_cli_no_fresh_rerun_after_claude_session_ran_then_errored(subtype):
    # gptme/gptme-contrib#3059: the error result has no `result` key, but the
    # session ran 12 turns; a fresh re-run would duplicate their side effects.
    proc = _proc(_cc_error_result(subtype, 12), returncode=1)
    res, run = _invoke_resume_fresh("claude-code", "/usr/bin/claude", proc)
    assert res.exit_code == 1, res.output
    out = json.loads(res.output)
    assert out["is_error"] and out["agent_output"]
    assert run.call_count == 1


def test_claude_error_result_with_zero_turns_has_no_agent_output():
    proc = _proc(_cc_error_result("error_during_execution", 0), returncode=1)
    with patch.object(ro, "run_captured", return_value=proc):
        r = ClaudeCodeExecutor().run_once("more", WS, 60, resume=SID)
    assert r.is_error and not r.agent_output


def test_cli_no_fresh_rerun_after_codex_turn_ran_then_failed():
    events = [
        {"type": "thread.started", "thread_id": SID},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"type": "turn.failed", "error": {"message": "usage limit reached"}},
    ]
    proc = _proc("\n".join(json.dumps(e) for e in events), returncode=1)
    res, run = _invoke_resume_fresh("codex", "/usr/bin/codex", proc)
    assert res.exit_code == 1, res.output
    out = json.loads(res.output)
    assert out["is_error"] and out["agent_output"]
    assert run.call_count == 1


def test_cli_no_fresh_rerun_after_gptme_tool_call_then_error(tmp_path, monkeypatch):
    # Same bug class as gptme/gptme-contrib#3059: the resumed gptme session
    # emitted only a tool call (no prose) and then crashed. JSON mode does not
    # replay history, so any assistant row means this run acted.
    monkeypatch.setenv("GPTME_LOGS_HOME", str(tmp_path))
    proc = _proc(_gptme_stdout("```shell\ngit push\n```"), returncode=1)
    res, run = _invoke_resume_fresh("gptme", "/usr/bin/gptme", proc)
    assert res.exit_code == 1, res.output
    out = json.loads(res.output)
    assert out["is_error"] and out["agent_output"]
    assert run.call_count == 1


def test_gptme_error_without_assistant_rows_has_no_agent_output(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_LOGS_HOME", str(tmp_path))
    proc = _proc(_gptme_stdout(), returncode=1)
    with patch.object(ro, "run_captured", return_value=proc):
        r = GptmeExecutor().run_once("more", WS, 60, resume=SID)
    assert r.is_error and not r.agent_output


@pytest.mark.parametrize("resume", [None, SID])
@pytest.mark.parametrize("as_bytes", [False, True])
def test_codex_timeout_keeps_the_thread_id(resume, as_bytes):
    """Codex prints the thread id first, so a timed-out run can be resumed."""
    partial = json.dumps({"type": "thread.started", "thread_id": "THREAD-1"})
    output = f'{partial}\n{{"type": "it'
    timeout = subprocess.TimeoutExpired(
        "codex", 5, output=output.encode() if as_bytes else output
    )
    with patch.object(ro, "run_captured", side_effect=timeout):
        r = ro.codex_run_once("hi", WS, 5, resume=resume)
    assert (r.session_id, r.exit_code, r.timed_out) == ("THREAD-1", 124, True)
    assert not r.agent_output


def test_codex_timeout_of_a_real_process_keeps_the_thread_id(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    codex.write_text(
        "#!/bin/sh\n"
        """echo '{"type":"thread.started","thread_id":"THREAD-1"}'\n"""
        "exec sleep 20\n"
    )
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    assert ro.codex_run_once("hi", tmp_path, 1).session_id == "THREAD-1"


def test_codex_timeout_after_a_command_counts_as_agent_output():
    partial = json.dumps({"type": "item.completed", "item": {"type": "command"}})
    timeout = subprocess.TimeoutExpired("codex", 5, output=partial)
    with patch.object(ro, "run_captured", side_effect=timeout):
        assert ro.codex_run_once("hi", WS, 5, resume=SID).agent_output


def test_codex_timeout_without_output_keeps_the_resumed_id():
    with patch.object(
        ro, "run_captured", side_effect=subprocess.TimeoutExpired("codex", 5)
    ):
        assert ro.codex_run_once("hi", WS, 5, resume=SID).session_id == SID
