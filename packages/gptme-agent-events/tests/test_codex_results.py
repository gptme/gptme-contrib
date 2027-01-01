"""Codex result/workdir regressions, including the public Publisher boundary.

Ported from bob/bughunt-events-cli-extractors and the reviewed #2370 fixes.
No live publisher writes or visibility requests are made.
"""

from __future__ import annotations

import json
import os

import pytest

from gptme_agent_events import CodexExtractor
from gptme_agent_events.extractors import _codex_status
from gptme_agent_events.publish import Publisher, RepoVisibility
from gptme_sessions.codex_results import decode_codex_result


def _codex_decode(out):
    result = decode_codex_result(out)
    return _codex_status(result), bool(result.handles), result.text, result.handles


def _codex_output(out):
    return _codex_decode(out)[:3]


def record(payload, rtype="response_item"):
    return {"type": rtype, "timestamp": "2026-11-12T12:00:00Z", "payload": payload}


def call(cid="c", cmd="git commit -m x", workdir=None, tool="exec"):
    args = {"cmd": cmd}
    if workdir is not None:
        args["workdir"] = workdir
    if tool == "exec":
        return record(
            {
                "type": "custom_tool_call",
                "name": tool,
                "call_id": cid,
                "input": f"text(JSON.stringify(await tools.exec_command({json.dumps(args)})));",
            }
        )
    return record(
        {"type": "function_call", "name": tool, "call_id": cid, "arguments": json.dumps(args)}
    )


def result(cid="c", code=0, text="[main abc1234] x\n", *, blocks=None):
    if blocks is None:
        blocks = [
            "Script completed\nWall time 0.1 seconds\nOutput:\n",
            json.dumps({"exit_code": code, "output": text}, separators=(",", ":")),
        ]
    return record(
        {
            "type": "custom_tool_call_output",
            "call_id": cid,
            "output": [{"type": "input_text", "text": b} for b in blocks],
        }
    )


def kinds(events):
    return [e.kind for e in events]


@pytest.fixture
def ex(monkeypatch):
    # No checkout or network required: two distinct known repos suffice to
    # detect attribution to the session cwd instead of the tool's workdir.
    monkeypatch.setattr(
        "gptme_agent_events.extractors.github_slug",
        lambda directory: {"/session": "o/session", "/worktree": "o/public"}.get(directory),
    )
    extractor = CodexExtractor("rollout", agent="bob")
    extractor.feed(record({"cwd": "/session"}, "turn_context"))
    return extractor


class FakeVisibility(RepoVisibility):
    def lookup(self, slug):
        return slug == "o/public"


@pytest.mark.parametrize("code", [0, 1, 128, "128"])
def test_failed_exec_cannot_publish_a_public_milestone(ex, code):
    rows = []

    def write(row):
        rows.append(row.copy())
        return True

    pub = Publisher(
        {"bob": "bob"}, write, visibility=FakeVisibility(token=""), clock=lambda: 1_000_000.0
    )
    # Start in a public cwd so the original false commit actually passes the
    # visibility gate even before workdir parsing is fixed.
    ex.feed(record({"cwd": "/worktree"}, "turn_context"))
    for ev in ex.feed(call()) + ex.feed(result(code=code)):
        pub.handle(ev)
    assert pub.tick(flush=True) == 1
    row = rows[-1]
    assert row["milestone_kind"] == ("commit" if code == 0 else None)
    assert row["milestone_repo"] == ("o/public" if code == 0 else None)
    assert row["milestone_url"] == (
        "https://github.com/o/public/commit/abc1234" if code == 0 else None
    )
    assert row["private_commits_1h"] == 0


@pytest.mark.parametrize("code", [128, "128", -1])
@pytest.mark.parametrize("shape", ["list", "string", "dict", "metadata"])
def test_failed_structured_results_are_errors(ex, code, shape):
    ex.feed(call(cmd="git commit -m x; git push"))
    data = {"exit_code": code, "output": "fatal: index.lock"}
    if shape == "metadata":
        data = {"metadata": {"exit_code": code}, "output": "fatal: index.lock"}
    out = result(blocks=[json.dumps(data)])
    if shape == "string":
        out["payload"]["output"] = json.dumps(data)
    elif shape == "dict":
        out["payload"]["output"] = data
    assert kinds(ex.feed(out)) == ["error"]


@pytest.mark.parametrize("tool", ["exec", "exec_command"])
@pytest.mark.parametrize("workdir", ["/worktree", "../worktree"])
def test_commit_uses_its_own_workdir_and_unescaped_identity(ex, tool, workdir):
    ex.feed(call(workdir=workdir, tool=tool))
    ex.feed(record({"cwd": "/another-turn/nested"}, "turn_context"))
    (commit,) = ex.feed(result(text="hooks [100%]\n[main abc1234] x\n"))
    assert commit.kind == "commit"
    assert commit.detail["dir"] == "/worktree"
    assert commit.detail["repo"] == "o/public"
    assert commit.detail["sha"] == "abc1234"


def test_two_pending_calls_keep_separate_workdirs(ex):
    ex.feed(call("a", workdir="/worktree"))
    ex.feed(call("b", workdir="/session"))
    (b,) = ex.feed(result("b"))
    (a,) = ex.feed(result("a"))
    assert (a.detail["dir"], a.detail["repo"]) == ("/worktree", "o/public")
    assert (b.detail["dir"], b.detail["repo"]) == ("/session", "o/session")


@pytest.mark.parametrize(
    "workdirs",
    [(None, "/worktree"), ("/session", "/worktree"), ("/private", "/worktree")],
)
@pytest.mark.parametrize("code", [0, 128])
def test_mixed_workdirs_do_not_attribute_whole_cell_to_one_worktree(ex, workdirs, code):
    # A private commit must not borrow the public session repository's identity.
    ex.feed(record({"cwd": "/worktree"}, "turn_context"))
    args = []
    for cmd, wd in zip(["git commit -m x", "ls"], workdirs):
        arg = {"cmd": cmd}
        if wd:
            arg["workdir"] = wd
        args.append(f"await tools.exec_command({json.dumps(arg)});")
    tool_events = ex.feed(
        record(
            {"type": "custom_tool_call", "name": "exec", "call_id": "c", "input": "\n".join(args)}
        )
    )
    events = ex.feed(result(code=code))
    assert kinds(events) == (["error"] if code else [])
    rows = []

    def write(row):
        rows.append(row.copy())
        return True

    pub = Publisher(
        {"bob": "bob"}, write, visibility=FakeVisibility(token=""), clock=lambda: 1_000_000.0
    )
    for event in tool_events + events:
        pub.handle(event)
    assert pub.tick(flush=True) == 1
    assert rows[-1]["milestone_kind"] is None
    assert rows[-1]["milestone_url"] is None
    # A later ordinary call still uses the session cwd.
    ex.feed(call("next"))
    (commit,) = ex.feed(result("next"))
    assert commit.detail["repo"] == "o/public"


def test_single_quoted_js_workdir(ex):
    ex.feed(
        record(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c",
                "input": "await tools.exec_command({cmd: 'git commit -m x', workdir: '/worktree'});",
            }
        )
    )
    (commit,) = ex.feed(result())
    assert commit.detail["repo"] == "o/public"


@pytest.mark.parametrize("shell", ["bash", "/bin/bash", "sh", "zsh"])
def test_legacy_local_shell_unwraps_script(ex, shell):
    ex.feed(
        record(
            {
                "type": "local_shell_call",
                "call_id": "c",
                "action": {"type": "exec", "command": [shell, "-lc", "git push origin HEAD"]},
            }
        )
    )
    assert kinds(ex.feed(result())) == ["push"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("status", [128, "128", "running"])
def test_sibling_success_cannot_mask_failure_or_running(ex, reverse, status):
    ex.feed(call(cmd="git commit -m x; git push"))
    first = {"session_id": 7} if status == "running" else {"exit_code": status}
    blocks = [
        json.dumps({**first, "output": "hooks"}),
        json.dumps({"exit_code": 0, "output": "done"}),
    ]
    if reverse:
        blocks.reverse()
    assert kinds(ex.feed(result(blocks=blocks))) == ([] if status == "running" else ["error"])


@pytest.mark.parametrize("running", ["inner", "cell", "direct", "two_processes"])
def test_running_command_never_lands(ex, running):
    ex.feed(call(workdir="/worktree"))
    if running == "inner":
        blocks = [json.dumps({"session_id": 7, "output": "hooks"})]
    elif running == "cell":
        # A completed sibling cannot override the cell's running header.
        blocks = ["Script running with cell ID 7\n", json.dumps({"exit_code": 0, "output": "done"})]
    elif running == "two_processes":
        blocks = [json.dumps({"session_id": n, "output": "hooks"}) for n in (7, 8)]
    else:
        blocks = [
            "Chunk ID: abc\nWall time: 1 seconds\nProcess running with session ID 7\nOutput:\n"
        ]
    assert ex.feed(result(blocks=blocks)) == []
    # Running calls are retired rather than left available for a later result
    # to misattribute. This tests cleanup, not continuation-handle tracking.
    assert ex.feed(result()) == []


@pytest.mark.parametrize("prefix", ["Script running checks", "Process running checks"])
def test_completed_stdout_is_not_a_running_status(ex, prefix):
    ex.feed(call())
    assert kinds(ex.feed(result(text=prefix + "\n[main abc1234] x"))) == ["commit"]


def test_unusable_boolean_exit_code_keeps_fallback_text(ex):
    ex.feed(call())
    assert kinds(
        ex.feed(result(blocks=[json.dumps({"exit_code": True, "stderr": "exited with code 1"})]))
    ) == ["error"]


@pytest.mark.parametrize("code", [0, 128])
def test_follower_reflog_fallback_cannot_publish_failed_commit(tmp_path, code):
    """Exercise poll -> _with_git -> Publisher past the 5s shell fallback.

    The commit exists as an object only, so no reflog corroborates the shell result.
    The success control demonstrates that the fallback path is really active.
    """
    import subprocess

    from gptme_agent_events.follow import Follower, Source
    from gptme_agent_events.gitwatch import GitWatcher

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/o/public.git"],
        check=True,
    )
    env = {
        **os.environ,
        **{f"GIT_{who}_NAME": "t" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "t@example.com" for who in ("AUTHOR", "COMMITTER")},
    }

    def git_out(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL, env=env, text=True
        ).strip()

    sha = git_out(
        "commit-tree", "--no-gpg-sign", git_out("hash-object", "-wt", "tree", "--stdin"), "-m", "x"
    )
    log = tmp_path / "rollout.jsonl"
    log.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                record({"cwd": str(repo)}, "turn_context"),
                call(),
                result(code=code, text=f"[main {sha[:7]}] x\n"),
            ]
        )
        + "\n"
    )
    now = [log.stat().st_mtime]

    def clock():
        return now[0]

    git = GitWatcher(agent="bob", clock=clock)
    follower = Follower(
        [Source("codex", tmp_path, ("rollout.jsonl",))],
        agent="bob",
        from_start=True,
        git=git,
        clock=clock,
    )
    rows = []

    def write(row):
        rows.append(row.copy())
        return True

    pub = Publisher({"bob": "bob"}, write, visibility=FakeVisibility(token=""), clock=clock)
    first = follower.poll()
    assert git.watches(str(repo))
    assert "commit" not in kinds(first)  # queued pending reflog matching
    for ev in first:
        pub.handle(ev)
    pub.tick(flush=True)
    now[0] += 6
    second = follower.poll()
    for ev in second:
        pub.handle(ev)
    pub.tick(flush=True)
    assert rows[-1]["milestone_kind"] == ("commit" if code == 0 else None)
    assert rows[-1]["milestone_repo"] == ("o/public" if code == 0 else None)
    assert "error" in kinds(first) if code else "commit" in kinds(second)


@pytest.mark.parametrize("structured", [False, True])
def test_output_parser_preserves_text_and_detects_multiline_running(structured):
    text = (
        "Chunk ID: abc\nWall time: 1 seconds\nProcess running with session ID 7\nOutput:\nhooks\n"
    )
    output = {"session_id": 7, "output": text} if structured else text
    code, running, decoded = _codex_output(output)
    assert code is None
    assert running is True
    assert decoded == text


def test_direct_completed_stdout_running_marker_does_not_override_status(ex):
    ex.feed(call(tool="exec_command"))
    out = result()
    out["payload"]["output"] = (
        "Chunk ID: abc\nWall time: 1 seconds\nProcess exited with code 0\nOutput:\n"
        "Process running with session ID 7\n[main abc1234] x\n"
    )
    assert kinds(ex.feed(out)) == ["commit"]


def test_all_commands_with_same_workdir_can_override_session(ex):
    src = "\n".join(
        f"await tools.exec_command({json.dumps({'cmd': cmd, 'workdir': '/worktree'})});"
        for cmd in ["ls", "git commit -m x"]
    )
    ex.feed(record({"type": "custom_tool_call", "name": "exec", "call_id": "c", "input": src}))
    (commit,) = ex.feed(result())
    assert commit.detail["repo"] == "o/public"


@pytest.mark.parametrize("reverse", [False, True])
def test_known_failure_is_reported_even_with_running_sibling(ex, reverse):
    ex.feed(call())
    blocks = [
        json.dumps({"exit_code": 128, "output": "fatal: index.lock"}),
        json.dumps({"session_id": 7, "output": "hooks"}),
    ]
    if reverse:
        blocks.reverse()
    assert kinds(ex.feed(result(blocks=blocks))) == ["error"]


@pytest.mark.parametrize("sibling_failure", [False, True])
def test_structured_running_stdout_cannot_invent_failure(ex, sibling_failure):
    text = "Process exited with code 1\n"
    blocks = [json.dumps({"session_id": 7, "output": text})]
    if sibling_failure:
        blocks.append(json.dumps({"exit_code": 128, "output": "fatal"}))
    code, running, decoded = _codex_output(blocks)
    assert code == (128 if sibling_failure else None)
    assert running is True
    assert text in decoded
    ex.feed(call())
    assert kinds(ex.feed(result(blocks=blocks))) == (["error"] if sibling_failure else [])


@pytest.mark.parametrize(
    "header, expected_code, running",
    [
        ("Process running with session ID 7\n", None, True),
        ("Wall time: 1 seconds\n", None, False),
        ("Process exited with code 0\n", 0, False),
    ],
)
def test_direct_status_fallback_never_reads_stdout(header, expected_code, running):
    text = "Chunk ID: abc\n" + header + "Output:\nProcess exited with code 1\n"
    assert _codex_output(text) == (expected_code, running, text)


def test_legacy_unframed_exit_status_still_parses():
    text = "Process exited with code 1\n"
    assert _codex_output(text) == (1, False, text)


@pytest.mark.parametrize("real_workdir", [None, "/session"])
def test_workdir_literal_inside_cmd_cannot_override_session(ex, real_workdir):
    ex.feed(call(cmd="echo workdir: '/worktree'; git commit -m x", workdir=real_workdir))
    (commit,) = ex.feed(result())
    assert commit.detail["dir"] == "/session"
    assert commit.detail["repo"] == "o/session"


@pytest.mark.parametrize(
    "property_source",
    [
        "workdir: `/private`",
        "workdir: `/private/${name}`",
        "workdir: wt",
        "workdir: path.join(root, 'private')",
        "workdir: '/private' + suffix",
        "workdir",
        "workdir,",
    ],
)
def test_unresolved_js_workdir_cannot_borrow_public_session(ex, property_source):
    ex.feed(record({"cwd": "/worktree"}, "turn_context"))
    src = (
        "const workdir = '/private'; "
        f"await tools.exec_command({{cmd: 'git commit -m x', {property_source}}});"
    )
    tool_events = ex.feed(
        record({"type": "custom_tool_call", "name": "exec", "call_id": "c", "input": src})
    )
    events = ex.feed(result())
    assert events == []
    rows = []

    def write(row):
        rows.append(row.copy())
        return True

    pub = Publisher(
        {"bob": "bob"}, write, visibility=FakeVisibility(token=""), clock=lambda: 1_000_000.0
    )
    for event in tool_events + events:
        pub.handle(event)
    assert pub.tick(flush=True) == 1
    assert rows[-1]["milestone_url"] is None


@pytest.mark.parametrize("workdir", ["/worktree", "../worktree"])
def test_legacy_local_shell_uses_working_directory(ex, workdir):
    ex.feed(
        record(
            {
                "type": "local_shell_call",
                "call_id": "c",
                "action": {
                    "type": "exec",
                    "command": ["bash", "-lc", "git commit -m x"],
                    "working_directory": workdir,
                },
            }
        )
    )
    ex.feed(record({"cwd": "/another-turn"}, "turn_context"))
    (commit,) = ex.feed(result())
    assert commit.detail["dir"] == "/worktree"
    assert commit.detail["repo"] == "o/public"


@pytest.mark.parametrize(
    "stdout",
    ["hook: Exit code: 1", "Process exited with code 1", "Process running with session ID 7"],
)
def test_raw_exec_stdout_block_cannot_invent_status(ex, stdout):
    ex.feed(call())
    assert (
        ex.feed(
            result(
                blocks=[
                    "Script completed\nWall time 0.1 seconds\nOutput:\n",
                    stdout + "\n[main abc1234] x\n",
                ]
            )
        )
        == []
    )
    assert not ex.has_open_calls


@pytest.mark.parametrize("code", [0, 128])
def test_relative_workdir_without_turn_cwd_suppresses_landing(code):
    ex = CodexExtractor("rollout", agent="bob")
    ex.feed(call(workdir="../worktree"))
    assert kinds(ex.feed(result(code=code))) == (["error"] if code else [])


@pytest.mark.parametrize("tool", ["exec", "exec_command"])
def test_empty_workdir_uses_session_default(ex, tool):
    ex.feed(call(workdir="", tool=tool))
    (commit,) = ex.feed(result())
    assert commit.detail["dir"] == "/session"
    assert commit.detail["repo"] == "o/session"


@pytest.mark.parametrize(
    "stdout", ["Process exited with code 1", "Process running with session ID 7"]
)
def test_structured_stdout_without_status_cannot_invent_status(ex, stdout):
    ex.feed(call())
    assert ex.feed(result(blocks=[json.dumps({"output": stdout + "\n[main abc1234] x"})])) == []
    assert not ex.has_open_calls


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([{"chunk_id": "a", "exit_code": 0, "output": "x"}], (0, False, set())),
        (
            [
                {"chunk_id": "a", "exit_code": 0, "output": "x"},
                {"chunk_id": "b", "exit_code": 2, "output": "y"},
            ],
            (2, False, set()),
        ),
        ([{"chunk_id": "a", "session_id": 7, "output": ""}], (None, True, {"session:7"})),
        # JSON the script printed itself is not a command result.
        ([{"exit_code": 1}], (None, False, set())),
    ],
)
@pytest.mark.parametrize("as_array", [False, True])
def test_promise_all_settled_results_carry_status(values, expected, as_array):
    entries = [{"status": "fulfilled", "value": v} for v in values]
    # Rejected without `reason` is not a Codex allSettled throw (aw-watcher-agent
    # ignores it too). A throw with `reason` is tested separately: it is a failure.
    entries.append({"status": "rejected"})
    texts = [json.dumps(entries)] if as_array else [json.dumps(e) for e in entries]
    out = [{"type": "input_text", "text": t} for t in ["Script completed\nOutput:\n", *texts]]
    code, running, _, handles = _codex_decode(out)
    assert (code, running, handles) == expected


@pytest.mark.parametrize("as_array", [False, True])
def test_rejected_allsettled_sibling_is_failure(as_array):
    """A rejected exec beside exit 0 must not decode as success (review P1 7b4957235ba4)."""
    ok = {"chunk_id": "a", "exit_code": 0, "output": "x"}
    entries = [
        {"status": "fulfilled", "value": ok},
        {"status": "rejected", "reason": "sandbox denied git push"},
    ]
    texts = [json.dumps(entries)] if as_array else [json.dumps(e) for e in entries]
    out = [{"type": "input_text", "text": t} for t in ["Script completed\nOutput:\n", *texts]]
    code, running, _, handles = _codex_decode(out)
    assert code not in (None, 0)
    assert running is False
    assert handles == set()


def test_rejected_allsettled_sibling_does_not_publish_push(ex):
    """A push that never ran must not land because a sibling git status exited 0."""
    ex.feed(call(cmd="git commit -m x; git push"))
    ok = {"chunk_id": "a", "exit_code": 0, "output": "[main abc1234] x\n"}
    entries = [
        {"status": "fulfilled", "value": ok},
        {"status": "rejected", "reason": "sandbox denied git push"},
    ]
    assert kinds(ex.feed(result(blocks=[json.dumps(entries)]))) == ["error"]


@pytest.mark.parametrize("as_array", [False, True])
def test_rejected_allsettled_only_is_failure(as_array):
    """All-rejected cells must still decode as failure, including array form (review P2 c39592e3bae4)."""
    entries = [{"status": "rejected", "reason": "sandbox denied git push"}]
    texts = [json.dumps(entries)] if as_array else [json.dumps(e) for e in entries]
    out = [{"type": "input_text", "text": t} for t in ["Script completed\nOutput:\n", *texts]]
    code, running, _, handles = _codex_decode(out)
    assert code not in (None, 0)
    assert running is False
    assert handles == set()


def test_rejected_allsettled_only_emits_error(ex):
    """An all-rejected array must emit error, not drop the call (review P2 c39592e3bae4)."""
    ex.feed(call(cmd="git push"))
    entries = [{"status": "rejected", "reason": "sandbox denied git push"}]
    blocks = [
        "Script completed\nWall time 0.1 seconds\nOutput:\n",
        json.dumps(entries),
    ]
    assert kinds(ex.feed(result(blocks=blocks))) == ["error"]
    assert not ex.has_open_calls


@pytest.mark.parametrize(("total", "expected"), [(1, ["commit"]), (2, [])])
def test_truncated_cell_lands_only_when_no_result_was_cut_out(ex, total, expected):
    """Codex drops whole lines from a long cell; one of them may be the failure."""
    ex.feed(call())
    ok = json.dumps({"chunk_id": "a", "exit_code": 0, "output": "[main abc1234] x\n"})
    text = (
        "Warning: truncated output (original token count: 10906)\n"
        f"Total output lines: {total}\n\n{ok}"
    )
    header = "Script completed\nWall time 0.1 seconds\nOutput:\n"
    assert kinds(ex.feed(result(blocks=[header, text]))) == expected


def test_a_script_that_threw_after_a_command_is_a_failure():
    done = json.dumps({"chunk_id": "a", "exit_code": 0, "output": "[main abc1234] x"})
    header = "Script failed\nWall time 1.0 seconds\nOutput:\n"
    out = [{"type": "input_text", "text": t} for t in (header, done)]
    assert _codex_status(decode_codex_result(out)) == 1


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("suffix", ["", "\n", "\n\n"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_later_multiline_results_cannot_announce_a_failed_commit(ex, wrapped, suffix, legacy):
    ex.feed(call(cmd="git commit -m x; git push"))
    success = {"chunk_id": "a", "exit_code": 0, "output": "[main abc1234] x"}
    failure = {"chunk_id": "b", "exit_code": 2, "output": "push failed"}
    entries = [success, failure]
    if legacy:
        for entry in entries:
            del entry["chunk_id"]
    if wrapped:
        entries = [{"status": "fulfilled", "value": entry} for entry in entries]
    out = result(
        blocks=[
            "Script completed\nWall time 1.0 seconds\nOutput:\n",
            json.dumps(success),
            "\n".join(map(json.dumps, entries)) + suffix,
        ]
    )
    assert kinds(ex.feed(out)) == ["error"]


@pytest.mark.parametrize("reason", [{}, "sandbox denied git push"])
def test_a_multiline_rejected_sibling_cannot_announce_a_push(ex, reason):
    ex.feed(call(cmd="git commit -m x; git push"))
    success = {"chunk_id": "a", "exit_code": 0, "output": "[main abc1234] x"}
    entries = [
        {"status": "fulfilled", "value": success},
        {"status": "rejected", "reason": reason},
    ]
    out = result(
        blocks=[
            "Script completed\nWall time 1.0 seconds\nOutput:\n",
            json.dumps(success),
            "\n".join(map(json.dumps, entries)),
        ]
    )
    assert kinds(ex.feed(out)) == ["error"]
