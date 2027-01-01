"""A call written in a JavaScript string, comment or regex runs no command."""

import json
from pathlib import Path

import pytest

from gptme_sessions.codex_exec import exec_command_calls, mask_js
from gptme_sessions.github_refs import extract_refs
from gptme_sessions.signals import extract_from_path
from gptme_sessions.transcript import NormalizedMessage

CALL = 'tools.exec_command({cmd: "gh pr comment 7 --repo o/r --body x > /work/out.md"})'
CMD = "gh pr comment 7 --repo o/r --body x > /work/out.md"

NOT_RUN = {
    "single-quoted": f"const example = '{CALL}'; text(example);",
    "double-quoted": f"text({json.dumps(CALL)});",
    "template": f"text(`example: {CALL}`);",
    "line-comment": f'// {CALL}\ntext("example");',
    "block-comment": f'/* it\'s\n{CALL} */ text("example");',
    "regex": f"text(/{CALL.replace('/', '.')}/.test(x));",
    **{
        f"regex-after-{word}": f"const r = {word} /{CALL.replace('/', '.')}/;"
        for word in ("await", "void", "yield")
    },
}
RUN = {
    "direct": f"text(await {CALL});",
    "variable": f"const r = await {CALL}; text(r.output);",
    "after-quoted-example": f"text('{CALL}'); await {CALL};",
    "after-comment-apostrophe": f"// don't stop here\nawait {CALL};",
    "after-regex-with-quote": f"""const s = x.replace(/["'`]/g, ""); await {CALL};""",
    "after-division": f"const half = n / 2; const s = 'a/b'; await {CALL};",
    "after-increment-division": f"const k = i++ / 2; await {CALL};",
    "after-decrement-division": f"const k = i-- / 2; await {CALL};",
    "after-keyword-property": f"const k = s.delete / 2; await {CALL}; const m = 1 / 2;",
    "after-string-division": f"const n = 'x' / 2; await {CALL}; const m = 1 / 2;",
    "in-template-expression": f"text(`got ${{(await {CALL}).output}} {{}} done`);",
    "after-template-with-braces": f"text(`${{ {{a: `}}`}}.a }} it's`); await {CALL};",
    "second-key": f'await tools.exec_command({{workdir: f("/a", {{b: 1}}), "cmd": {json.dumps(CMD)}}});',
    "commented-key": f"await tools.exec_command({{ // run, now\n cmd: {json.dumps(CMD)},}});",
    "unrelated-shorthand": f'const workdir = "/work"; await tools.exec_command({{cmd: {json.dumps(CMD)}, workdir}});',
}


def _signals(tmp_path: Path, source: str, output: str = "") -> dict:
    call = {"call_id": "c1", "type": "custom_tool_call", "name": "exec", "input": source}
    records = [
        {"type": "session_meta", "payload": {"id": "s1", "originator": "codex_exec"}},
        {"type": "turn_context", "payload": {"model": "m"}},
        {"type": "response_item", "payload": call},
    ]
    if output:
        result = {"call_id": "c1", "type": "custom_tool_call_output", "output": output}
        records.append({"type": "response_item", "payload": result})
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return extract_from_path(path)


def _refs(source: str) -> list:
    message = NormalizedMessage(
        role="assistant", content="", tool_name="exec", tool_input={"raw": source}
    )
    return extract_refs([message])


@pytest.mark.parametrize("source", NOT_RUN.values(), ids=NOT_RUN)
def test_an_example_is_not_a_command(tmp_path: Path, source: str) -> None:
    assert list(exec_command_calls(source)) == []
    signals = _signals(tmp_path, source)
    assert signals["tool_calls"] == {"exec": 1}
    assert signals["file_writes"] == []
    assert signals["productive"] is False
    assert signals["gh_interactions"] == 0
    assert _refs(source) == []


@pytest.mark.parametrize("source", RUN.values(), ids=RUN)
def test_a_real_call_still_counts(tmp_path: Path, source: str) -> None:
    assert [call["cmd"] for call in exec_command_calls(source)] == [CMD]
    signals = _signals(tmp_path, source)
    assert signals["file_writes"] == ["/work/out.md"]
    assert signals["gh_interactions"] == 1
    assert _refs(source)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "const example = 'tools.exec_command({cmd: \"gh pr comment 7 --body test\"})'; text(example);",
            0,
        ),
        ('// tools.exec_command({cmd: "gh pr comment 7 --body test"})\ntext("example");', 0),
        ('text(await tools.exec_command({cmd: "gh pr comment 7 --body test"}));', 1),
        (
            'const r = await tools.exec_command({cmd: "gh pr comment 7 --body test"}); text(r.output);',
            1,
        ),
        (
            'await tools.exec_command({cmd: "gh pr comment 7 --body test"}); '
            'await tools.exec_command({cmd: "gh issue comment 8 --body test"});',
            2,
        ),
        ('await tools.write_stdin({session_id: 1, chars: "gh pr comment 7 --body test\\n"});', 0),
    ],
    ids=["issue-quoted", "issue-commented", "issue-direct", "variable", "multiple", "stdin"],
)
def test_issue_4398_interactions(tmp_path: Path, source: str, expected: int) -> None:
    # The exact issue inputs, through a real custom_tool_call JSONL, not a
    # matcher stub. A missing counter must fail just as a wrong count does.
    signals = _signals(tmp_path, source)
    assert signals["gh_interactions"] == expected
    assert signals["productive"] is (expected > 0)
    assert signals["file_writes"] == []


def test_several_calls_keep_their_order_and_own_arguments() -> None:
    source = (
        'await Promise.all([tools.exec_command({cmd: "a", workdir: "/x"}), '
        'tools.exec_command({cmd}), tools.exec_command({cmd: "b", cmd: "c"})]);'
    )
    calls = list(exec_command_calls(source))
    assert calls == [{"cmd": "a", "workdir": "/x"}, {"cmd": None}, {"cmd": "c"}]


def test_part_of_a_command_is_not_the_command() -> None:
    source = 'tools.exec_command({cmd: "tee /tmp/" + name, workdir: "/x" /* here */})'
    assert list(exec_command_calls(source)) == [{"cmd": None, "workdir": "/x"}]


@pytest.mark.parametrize(
    "override",
    ["cmd", "...{cmd}", '["cmd"]: cmd'],
    ids=["shorthand", "spread", "computed"],
)
@pytest.mark.parametrize("literal_last", [False, True], ids=["overridden", "literal-last"])
@pytest.mark.parametrize("command", ["gh pr comment 7 --repo o/r --body x", CMD])
def test_an_overridden_literal_is_not_the_command(
    tmp_path: Path, override: str, literal_last: bool, command: str
) -> None:
    literal = f"cmd: {json.dumps(command)}"
    entries = f"{override}, {literal}" if literal_last else f"{literal}, {override}"
    source = f'const cmd = "echo noop"; await tools.exec_command({{{entries}}});'
    (call,) = exec_command_calls(source)
    assert call["cmd"] == (command if literal_last else None)
    signals = _signals(tmp_path, source)
    assert signals["gh_interactions"] == int(literal_last)
    assert signals["file_writes"] == (["/work/out.md"] if literal_last and command == CMD else [])
    assert signals["productive"] is literal_last
    assert bool(_refs(source)) is literal_last


def test_a_nested_property_is_not_the_command() -> None:
    assert list(exec_command_calls('tools.exec_command({env: {cmd: "a"}})')) == [{"env": None}]


@pytest.mark.parametrize(
    ("arguments", "repo"),
    [
        ('{cmd: "gh pr view 7"}', "o/session"),
        ('{workdir: "/a", cmd: "gh pr view 7"}', "o/a"),
        ('{...opts, workdir: "/a", cmd: "gh pr view 7"}', "o/a"),
        ('{workdir: "/a", ...opts, cmd: "gh pr view 7"}', None),
        ('{...opts, cmd: "gh pr view 7"}', None),
        ('{cmd: "gh pr view 7", workdir}', None),
        ('{cmd: "gh pr view 7", workdir: root + "/a"}', None),
        ('{workdir, cmd: "gh pr view 7 --repo o/named"}', "o/named"),
    ],
)
def test_an_unknown_workdir_is_not_the_session_directory(arguments: str, repo: str | None) -> None:
    message = NormalizedMessage(
        role="assistant",
        content="",
        tool_name="exec",
        tool_input={"raw": f"await tools.exec_command({arguments});"},
        cwd="/session",
    )
    (event,) = extract_refs([message], repo_cache={"/session\0": "o/session", "/a\0": "o/a"})
    assert (event.repo, event.number) == (repo, 7)


@pytest.mark.parametrize("source", [*NOT_RUN.values(), *RUN.values(), "'", "`${", "/*", "a\\"])
def test_the_mask_keeps_every_offset(source: str) -> None:
    masked = mask_js(source)
    assert len(masked) == len(source)
    assert all(m in (" ", c) for m, c in zip(masked, source, strict=True))


def test_a_quoted_pr_create_earns_no_credit(tmp_path: Path) -> None:
    url = "https://github.com/o/r/pull/7"
    create = 'tools.exec_command({cmd: "gh pr create --fill"})'
    result = json.dumps({"exit_code": 0, "output": url})
    output = f"Script completed\nWall time 0.1 seconds\nOutput:\n{result}\n"
    quoted = _signals(tmp_path, f"const e = '{create}'; text(e); text(saved);", output)
    assert quoted["prs_submitted"] == []
    beside_example = f"// tools.view_image({{}})\nconst r = await {create}; text(r.output);"
    real = _signals(tmp_path, beside_example, output)
    assert real["prs_submitted"] == ["PR #7"]
