"""Tests for subagent_summary: classifier, tree aggregation, extract_from_path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.signals import extract_from_path
from gptme_sessions.subagent_summary import (
    ChildSpec,
    classify_agent,
    cmd_mutation,
    empty_summary,
    infer_session_kind,
    max_concurrency,
    summarize_subagents,
)
from gptme_sessions.transcript import read_session_tree


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _cc_assistant(
    ts: str,
    *,
    tool_name: str | None = None,
    tool_id: str | None = "tool-1",
    tool_input: dict | None = None,
    text: str | None = None,
    usage: dict | None = None,
    entrypoint: str | None = None,
) -> dict:
    content: list[dict] = []
    if text is not None:
        content.append({"type": "text", "text": text})
    if tool_name is not None:
        item: dict = {
            "type": "tool_use",
            "name": tool_name,
            "input": tool_input or {},
        }
        if tool_id is not None:
            item["id"] = tool_id
        content.append(item)
    record: dict = {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "role": "assistant",
            "model": "claude-opus-4-6",
            "content": content,
        },
    }
    if usage:
        record["message"]["usage"] = usage
    if entrypoint:
        record["entrypoint"] = entrypoint
    return record


def _cc_user(ts: str, text: str, *, entrypoint: str | None = None) -> dict:
    record: dict = {
        "type": "user",
        "timestamp": ts,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    if entrypoint:
        record["entrypoint"] = entrypoint
    return record


def _cc_tool_result(ts: str, tool_id: str, content: str) -> dict:
    return {
        "type": "user",
        "timestamp": ts,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": content}],
        },
    }


def _meta(tool_use_id: str, agent_type: str, spawn_depth: int, description: str) -> dict:
    return {
        "agentType": agent_type,
        "description": description,
        "toolUseId": tool_use_id,
        "spawnDepth": spawn_depth,
    }


def _notif(task_id: str, tool_use_id: str, result: str = "done") -> str:
    return (
        "<task-notification>"
        f"<task-id>{task_id}</task-id>"
        f"<tool-use-id>{tool_use_id}</tool-use-id>"
        "<summary>Agent Explore</summary>"
        f"<result>{result}</result>"
        "<duration_ms>1000</duration_ms>"
        "</task-notification>"
    )


# ---------------------------------------------------------------------------
# classifier
# ---------------------------------------------------------------------------


def test_cmd_mutation_strong_verbs_are_acting() -> None:
    label, _ = cmd_mutation("git-safe-commit --scope-only file.py -m 'x'")
    assert label == "acting"
    label, _ = cmd_mutation("gh pr create --title x")
    assert label == "acting"


@pytest.mark.parametrize(
    "command",
    [
        'gh api graphql -f query=\'{repository(owner:"o",name:"r"){id}}\' --jq .data',
        "gh api graphql -F n=5 -f query='query($n:Int!){viewer{id}}'",
        'gh api graphql -f query="query { viewer { login } }"',
        # An escaped ``$`` inside double quotes is a literal character, not expansion.
        'gh api graphql -f query="query { viewer { login } } \\$notavar"',
        "gh api graphql -f query='\n  # who am I\n  {viewer{login}}'",
        "gh api graphql -f query='{a}'; gh api graphql -f query='{b}'",
    ],
)
def test_cmd_mutation_graphql_query_is_a_read(command: str) -> None:
    assert cmd_mutation(command) == (None, None)


@pytest.mark.parametrize(
    "command",
    [
        "gh api graphql -f query='mutation{addStar(input:{starrableId:\"T\"}){clientMutationId}}'",
        "gh api graphql -f query='query A{a} mutation B{b}'",
        # One call shows its query, the other hides it.
        "gh api graphql -f query='{a}'; gh api graphql -f query=\"$Q\"",
        # The document is not in the command: it may be a mutation.
        "gh api graphql -F query=@q.graphql",
        "gh api graphql --input body.json",
        # With --input the file is the request body and -f only adds to the address.
        "gh api graphql --input m.json -f query='{a}'",
        "gh api graphql -f query='{a}' --input=-",
        "gh api graphql -f query=$Q",
        # a second document beside the visible read
        "gh api graphql -f query='{a}' -F query=@m.graphql",
        "gh api graphql -f query=$Q -f query='{a}'",
        "gh api graphql -f query='{a}' -F 'query=@m.graphql'",
        "gh api graphql -f query='{a}' --raw-field query=$(cat m.graphql)",
        # Double quotes still expand: the document sent is not the one visible here.
        'gh api graphql -f query="query A{viewer{login}} $(cat m.graphql)" -f operationName=B',
        'gh api graphql -f query="query A{a} `cat m.graphql`"',
        # A document that only appears inside quoted text is not the call's.
        "echo \"e.g. gh api graphql -f query='{a}'\"; gh api graphql -F query=@m.graphql",
        # A query does not hide a write next to it.
        "gh api graphql -f query='{a}' && git add x.py",
        # A ``query=`` of another command is not the call's document.
        "echo query='{viewer{login}}'; gh api graphql -f query=$Q",
        "printf %s query='{a}' | gh api graphql -F query=@m.graphql",
        "echo query='{viewer{login}}' $(gh api graphql -F query=@m.graphql)",
    ],
)
def test_cmd_mutation_graphql_write_or_unseen_document_is_acting(command: str) -> None:
    assert cmd_mutation(command)[0] == "acting"


def test_cmd_mutation_quoted_verbs_are_not_acting() -> None:
    label, _ = cmd_mutation("grep 'git-safe-commit' scripts/foo.py")
    assert label is None
    label, _ = cmd_mutation("git merge-base HEAD origin/master")
    assert label is None


def test_cmd_mutation_scratch_vs_repo_redirects() -> None:
    label, _ = cmd_mutation("echo hi > /tmp/out.txt")
    assert label == "scratch"
    label, _ = cmd_mutation("echo hi > journal/foo.md")
    assert label == "acting"
    label, _ = cmd_mutation("echo hi > so.md", cwd_scratch=True)
    assert label == "scratch"


def test_cmd_mutation_absolute_scratch_fileop_is_scratch() -> None:
    # Production false positive (2026-11-18, scratch-only verifier child in a PM
    # session): absolute scratch operands were labelled acting unless the shell
    # had already `cd`'d into scratch.
    assert (
        cmd_mutation("mkdir -p /tmp/bob-scratch/review-2240/verifier; sed -n '1,3p' x.go")[0]
        == "scratch"
    )
    assert (
        cmd_mutation(
            "cat > /tmp/bob-scratch/review-2240/verifier/test_boundary.py <<'PY'\nprint(1)\nPY"
        )[0]
        == "scratch"
    )
    assert cmd_mutation("rm -rf /tmp/bob-scratch/review-2240/verifier")[0] == "scratch"


def test_cmd_mutation_scratch_fileop_with_repo_read_is_scratch() -> None:
    # The production command shape: write in scratch, read a repo file on the
    # same line. The repo path is a read, not a fileop target.
    label, _ = cmd_mutation(
        "mkdir -p /tmp/bob-scratch/review-2240/verifier; "
        "sed -n '310,348p' /home/bob/bob/packages/gptme-cloud/x.py"
    )
    assert label == "scratch"


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /tmp/x 'main.go'",
        "mkdir -p /tmp/x && rm 'journal/a.md'",
        "rm -rf /tmp/x journal/''a.md",
        "cp --target-directory=packages/gptme-sessions /tmp/a.py",
        "cp -tpackages/gptme-sessions /tmp/a.py",
        "rm -- /tmp/x -rf",
        'mkdir -p /tmp/x; python3 -c \'open("main.go", "w").write("x")\'',
        "touch /tmp/../home/alice/repo/x",
        "touch /tmp/worktrees",
    ],
)
def test_cmd_mutation_scratch_proof_keeps_unknown_writes_acting(command: str) -> None:
    assert cmd_mutation(command)[0] == "acting"


@pytest.mark.parametrize(
    "command",
    [
        "touch /tmp/$TARGET",
        "touch /tmp/${TARGET}",
        "touch /tmp/`printf ../../home/alice/repo/x`",
        "touch /tmp/{x,../home/alice/repo/x}",
        r"touch /tmp/\.\./home/alice/repo/x",
        "touch /tmp/*/x",
        "touch /tmp/[ab]/x",
        "touch /tmp/?/x",
        "> main.go mkdir -p /tmp/x",
        "> 'main.go' mkdir -p /tmp/x",
        "mkdir -p /tmp/x > main.go",
        "mkdir -p /tmp/x; echo hi > main.go",
    ],
)
def test_cmd_mutation_scratch_proof_rejects_expansions_and_repo_redirects(command: str) -> None:
    assert cmd_mutation(command)[0] == "acting"
    assert classify_agent({"shell": 1}, [command], [])[0] == "acting"


@pytest.mark.parametrize("marker", ["<< EOF", "<< 'EOF'", "<<- EOF", "<<EOF"])
def test_cmd_mutation_scratch_heredoc_delimiter_is_not_a_target(marker: str) -> None:
    assert cmd_mutation(f"cat > /tmp/out {marker}\nhi\nEOF")[0] == "scratch"


@pytest.mark.parametrize(
    "consumer",
    [
        "cat > /tmp/test_boundary.py",
        "cat > /tmp/python.py",
        "tee /tmp/test_boundary.py",
        "python3 -",
        "python -",
        "uv run --script -",
        "pypy3 -",
        "/opt/custom-python-runner -",
        "cat | /opt/custom-python-runner -",
    ],
)
@pytest.mark.parametrize("marker", ["<<'PY'", "<< PY"])
def test_cmd_mutation_saved_python_is_data_but_stdin_python_executes(
    consumer: str, marker: str
) -> None:
    command = f"{consumer} {marker}\nPath('main.go').write_text('x')\nPY"
    expected = "scratch" if consumer.startswith(("cat >", "tee ")) else "acting"
    assert cmd_mutation(command)[0] == expected
    assert classify_agent({"shell": 1}, [command], [])[0] == expected


@pytest.mark.parametrize(
    "stubbed_function",
    [
        "os.makedirs",
        "os.remove",
        "os.removedirs",
        "os.renames",
        "shutil.rmtree",
        "shutil.copyfile",
        "shutil.copytree",
    ],
)
def test_cmd_mutation_python_write_stub_is_not_a_write(stubbed_function: str) -> None:
    # Production false positive (2026-12-03, read-only PM Explore child): a
    # probe disabled writes with ``os.makedirs=lambda ...`` and ran through the
    # brain venv's interpreter, whose absolute path reads as a repo hit.
    stub = (
        f"cd /tmp/review/5517; P='\nimport os\n{stubbed_function}=lambda *a,**k:None\n"
        'shutil.rmtree = print\n\'; /home/bob/bob/.venv/bin/python -c "$P"'
    )
    assert cmd_mutation(stub) == (None, None)
    assert classify_agent({"shell": 1}, [stub], [])[0] == "readonly"


@pytest.mark.parametrize(
    "expression",
    [
        "list(map(os.remove, glob.glob('state/*.json')))",
        "pool.map(os.unlink, paths)",
        "functools.partial(shutil.rmtree, ignore_errors=True)(d)",
        "for f in (os.remove,): f(p)",
        "list(map(shutil.copyfile, sources, destinations))",
        "list(map(shutil.copytree, sources, destinations))",
        "list(map(shutil.copy2, sources, destinations))",
        "list(map(shutil.move, sources, destinations))",
        "os.removedirs('build/out')",
        "os.renames('old/a.txt', 'new/a.txt')",
        "list(map(os.removedirs, dirs))",
    ],
)
def test_cmd_mutation_python_write_reference_is_acting(expression: str) -> None:
    # These are command strings to classify, not Python code to execute.
    command = f'python3 -c "{expression}"'
    assert cmd_mutation(command)[0] == "acting"
    assert classify_agent({"shell": 1}, [command], [])[0] == "acting"


@pytest.mark.parametrize(
    "command", ["cat > /dev/null <<< ''", "cat >/dev/null", "cat >> /dev/null"]
)
def test_cmd_mutation_cat_to_dev_null_is_not_a_write(command: str) -> None:
    assert cmd_mutation(command) == (None, None)


def test_cmd_mutation_cat_to_dev_null_lookalike_still_acting() -> None:
    assert cmd_mutation("cat > /dev/nullx/../../home/bob/x")[0] == "acting"


@pytest.mark.parametrize(
    "call",
    ["os.makedirs('out')", "os.remove ('x')", "shutil.copyfile(a, b)", "shutil.rmtree(d)"],
)
def test_cmd_mutation_python_write_calls_still_acting(call: str) -> None:
    command = f'/home/bob/bob/.venv/bin/python -c "import os, shutil; {call}"'
    assert cmd_mutation(command)[0] == "acting"


def test_cmd_mutation_relative_fileop_still_acting() -> None:
    # A repo-root cwd is the common case, so relative operands keep the bias.
    assert cmd_mutation("mkdir -p state/x")[0] == "acting"
    assert cmd_mutation("cat > journal/a.md")[0] == "acting"
    assert cmd_mutation("sed -i 's/a/b/' main.go")[0] == "acting"


def test_cmd_mutation_mixed_scratch_and_relative_fileop_is_acting() -> None:
    assert cmd_mutation("mkdir -p /tmp/x && rm journal/a.md")[0] == "acting"
    assert cmd_mutation("cp /tmp/x/a.py packages/gptme-sessions/x.py")[0] == "acting"


def test_cmd_mutation_ignores_redirect_chars_in_data_heredoc() -> None:
    # Production false positive (2026-11-09, read-only verifier child): Python
    # source on stdin contained ``('>','E ')`` and read as ``> ','``.
    script = "python3 - <<'PY'\nkept = [s for s in ls if s.startswith(('>','E '))]\nPY"
    assert cmd_mutation(script) == (None, None)
    tabbed = "cat <<-EOF\n\tfoo > bar.txt\n\tEOF\nls"
    assert cmd_mutation(tabbed) == (None, None)


def test_cmd_mutation_heredoc_keeps_real_shell_mutations() -> None:
    # Redirects outside the body, bodies fed to a shell, and Python writes
    # inside the body all still count.
    after = "python3 - <<'PY'\nx = a > b\nPY\necho hi > out.txt"
    assert cmd_mutation(after)[0] == "acting"
    assert cmd_mutation("cat > /home/alice/x.md <<'EOF'\nhi\nEOF")[0] == "acting"
    assert cmd_mutation("bash <<'EOF'\necho hi > /home/alice/x\nEOF")[0] == "acting"
    write = "python3 - <<'PY'\nopen('/home/alice/repo/x', 'w').write('y')\nPY"
    assert cmd_mutation(write)[0] == "acting"


def test_cmd_mutation_heredoc_evidence_names_actual_fileop() -> None:
    command = "cat <<'EOF'\n" + "a" * 100 + "\nEOF\ntouch out.txt"
    label, evidence = cmd_mutation(command)
    assert label == "acting"
    assert evidence is not None and "touch out.txt" in evidence


@pytest.mark.parametrize("header", ["# example <<EOF", "echo hi # example <<EOF", "cat <<EOF"])
def test_cmd_mutation_unterminated_or_commented_heredoc_keeps_evidence(header: str) -> None:
    assert cmd_mutation(f"{header}\ntouch out.txt")[0] == "acting"


@pytest.mark.parametrize("delimiter", ["EOF.txt", "EOF-END", "'EOF.txt'", "EOF'part'"])
def test_cmd_mutation_unsupported_heredoc_delimiter_keeps_following_commands(
    delimiter: str,
) -> None:
    terminator = delimiter.replace("'", "")
    command = f"cat <<{delimiter}\nhello\n{terminator}\ngit commit -am update"
    assert cmd_mutation(command)[0] == "acting"


@pytest.mark.parametrize("backslashes", [1, 2, 3, 4])
def test_cmd_mutation_heredoc_line_continuation_respects_escaping(backslashes: int) -> None:
    command = "cat <<EOF\n" + "\\" * backslashes + "\n$(touch out.txt)\nEOF"
    assert cmd_mutation(command)[0] == "acting"


@pytest.mark.parametrize(
    "header",
    [
        "bash \\\n<<'EOF'",
        "ba\\\nsh <<'EOF'",
        "bash \\\n  -s \\\n  <<'EOF'",
        "cat <<'EOF' | bash",
    ],
)
def test_cmd_mutation_continued_shell_heredoc_keeps_body(header: str, tmp_path: Path) -> None:
    import subprocess

    command = f"{header}\ntouch out.txt\nEOF"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True)
    assert (tmp_path / "out.txt").exists()
    label, evidence = cmd_mutation(command)
    assert label == "acting"
    assert evidence is not None and "touch out.txt" in evidence
    assert classify_agent({"shell": 1}, [command], [])[0] == "acting"


@pytest.mark.parametrize("header", ["cat <<EOF", "cat <<-EOF"])
def test_cmd_mutation_continued_heredoc_delimiter_keeps_following_write(
    header: str, tmp_path: Path
) -> None:
    import subprocess

    command = f"{header}\nEO\\\nF\ntouch out.txt\ncat <<EOF\nhello\nEOF"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "out.txt").exists()
    label, evidence = cmd_mutation(command)
    assert label == "acting"
    assert evidence is not None and "touch out.txt" in evidence
    assert classify_agent({"shell": 1}, [command], [])[0] == "acting"
    # Quoted delimiters do not fold backslash-newline in their bodies.
    quoted = "cat <<'EOF'\nEO\\\nF\ntouch out.txt\nEOF"
    assert cmd_mutation(quoted) == (None, None)


def test_cmd_mutation_continued_data_heredoc_remains_literal() -> None:
    command = "cat \\\n<<'EOF'\ntouch out.txt\nEOF"
    assert cmd_mutation(command) == (None, None)
    pipeline = "cat <<'EOF' | cat\ntouch out.txt\nEOF"
    assert cmd_mutation(pipeline) == (None, None)


def test_heredoc_body_precedes_pipeline_continuation(tmp_path: Path) -> None:
    import subprocess

    # A newline after | starts the pending heredoc, not the next executable.
    # Putting bash before the body (as one review proposed) is invalid syntax.
    invalid = "cat <<'EOF' |\nbash\ntouch out.txt\nEOF"
    result = subprocess.run(["bash", "-c", invalid], cwd=tmp_path, capture_output=True)
    assert result.returncode == 2
    assert not (tmp_path / "out.txt").exists()
    valid = "cat <<'EOF' |\ntouch out.txt\nEOF\nbash"
    subprocess.run(["bash", "-c", valid], cwd=tmp_path, check=True)
    assert (tmp_path / "out.txt").exists()
    assert cmd_mutation(valid)[0] == "acting"


@pytest.mark.parametrize(
    "shell", ['"/bin/bash"', "'/bin/sh'", '"bash"', "env '/bin/bash'", "/bin/ash"]
)
def test_cmd_mutation_quoted_shell_heredoc_executes_body(shell: str) -> None:
    assert cmd_mutation(f"{shell} <<'EOF'\ntouch out.txt\nEOF")[0] == "acting"


@pytest.mark.parametrize(
    "body",
    [
        "$(git commit -am update)",
        "`git commit -am update`",
        "'$(git commit -am update)'",
        '"$(git commit -am update)"',
        "$(\ngit commit -am update\n)",
        "$(printf '%s' \"$(date)\"; touch out.txt)",
    ],
)
def test_cmd_mutation_unquoted_heredoc_expansions_are_shell(body: str) -> None:
    assert cmd_mutation(f"cat <<EOF\n{body}\nEOF")[0] == "acting"


@pytest.mark.parametrize("delimiter", ["'EOF'", '"EOF"'])
def test_cmd_mutation_quoted_heredoc_expansions_are_literal(delimiter: str) -> None:
    assert cmd_mutation(f"cat <<{delimiter}\n$(git commit -am update)\nEOF") == (None, None)


def test_cmd_mutation_separate_heredoc_expansions_keep_quote_context(tmp_path: Path) -> None:
    import subprocess

    command = "cat <<EOF\n$(printf x) '$(touch out.txt)' $(printf y)\nEOF"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "out.txt").exists()
    assert cmd_mutation(command)[0] == "acting"
    literal = "cat <<EOF\n$(printf '%s' '$(touch out.txt)')\nEOF"
    assert cmd_mutation(literal) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        "$(case x in\nx)\ntouch out.txt\n;;\nesac)",
        "$(case x in x) touch out.txt;; esac)",
        "$(printf '%s' \"$(case x in x) touch out.txt;; esac)\")",
    ],
)
def test_cmd_mutation_heredoc_case_substitution_keeps_write(body: str, tmp_path: Path) -> None:
    import subprocess

    command = f"cat <<EOF\n{body}\nEOF"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "out.txt").exists()
    label, evidence = cmd_mutation(command)
    assert label == "acting"
    assert evidence is not None and "touch out.txt" in evidence
    assert classify_agent({"shell": 1}, [command], [])[0] == "acting"
    literal = "cat <<EOF\n$(printf '%s' 'case x in x) touch out.txt;; esac')\nEOF"
    assert cmd_mutation(literal) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        "$(printf x # )\ntouch out.txt\n)",
        "$(printf x # ') case\ntouch out.txt\n)",
        '$(printf "%s" "$(printf x # )\ntouch out.txt\n)")',
    ],
)
def test_cmd_mutation_heredoc_substitution_comments_keep_write(body: str, tmp_path: Path) -> None:
    import subprocess

    command = f"cat <<EOF\n{body}\nEOF"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "out.txt").exists()
    label, evidence = cmd_mutation(command)
    assert label == "acting"
    assert evidence is not None and "touch out.txt" in evidence
    assert classify_agent({"shell": 1}, [command], [])[0] == "acting"


@pytest.mark.parametrize(
    "body",
    [
        "$(printf x # ignored\n# touch out.txt\n)",
        "$(printf '%s' '# ) touch out.txt')",
        "$(printf '%s' x#) 'touch out.txt'",
        "$(printf '%s' \\#) 'touch out.txt'",
    ],
)
def test_cmd_mutation_heredoc_comment_and_hash_data_remain_readonly(
    body: str, tmp_path: Path
) -> None:
    import subprocess

    command = f"cat <<EOF\n{body}\nEOF"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    assert not (tmp_path / "out.txt").exists()
    assert cmd_mutation(command) == (None, None)
    assert classify_agent({"shell": 1}, [command], [])[0] == "readonly"


def test_cmd_mutation_escaped_heredoc_expansions_are_literal() -> None:
    assert cmd_mutation("cat <<EOF\n\\$(git commit -am update)\nEOF") == (None, None)
    assert cmd_mutation("cat <<EOF\n\\`git commit -am update\\`\nEOF") == (None, None)
    assert cmd_mutation("cat <<EOF\n$(git status --short)\nEOF") == (None, None)


def test_cmd_mutation_home_dir_is_user_agnostic() -> None:
    label, _ = cmd_mutation("echo hi > /home/alice/repo/out.md")
    assert label == "acting"
    label, _ = cmd_mutation("echo hi > /home/alice/.cache/out.md")
    assert label == "scratch"
    label, _ = cmd_mutation("python3 scripts/memory/agent-remember.py save x")
    assert label == "acting"


def test_cmd_mutation_get_api_is_not_acting() -> None:
    label, _ = cmd_mutation("gh api -X GET -f q=foo repos/x")
    assert label is None


def test_classify_agent_readonly_explore() -> None:
    label, _ = classify_agent({"Read": 3, "Grep": 2}, ["git log --oneline", "gh pr view 1"], [])
    assert label == "readonly"


def test_classify_agent_scratch_write() -> None:
    label, _ = classify_agent({"Write": 1}, [], ["/tmp/scratch/out.md"])
    assert label == "scratch"


def test_classify_agent_acting_write() -> None:
    label, _ = classify_agent({"Write": 1}, [], ["packages/gptme-sessions/src/x.py"])
    assert label == "acting"


def test_classify_agent_sticky_cwd_scratch_then_relative_redirect() -> None:
    label, _ = classify_agent(
        {"Bash": 2},
        ["cd /tmp && pwd", "echo hi > so.md"],
        [],
        sticky_cwd=True,
    )
    assert label == "scratch"


def test_max_concurrency_overlap() -> None:
    assert max_concurrency([]) == 0
    assert max_concurrency([(0.0, 10.0), (20.0, 30.0)]) == 1
    assert max_concurrency([(0.0, 10.0), (5.0, 15.0)]) == 2


def test_infer_session_kind_sentinel_and_cli() -> None:
    assert (
        infer_session_kind(
            harness="claude-code",
            entrypoint="cli",
            first_prompt="hello",
        )
        == "interactive"
    )
    assert (
        infer_session_kind(
            harness="claude-code",
            entrypoint="sdk-cli",
            first_prompt="BOB_SESSION_SENTINEL=abc autonomous work session",
        )
        == "autonomous"
    )
    assert (
        infer_session_kind(
            harness="codex",
            entrypoint="",
            first_prompt="",
            originator="codex-tui",
        )
        == "interactive"
    )


# ---------------------------------------------------------------------------
# extract_from_path / tree aggregation
# ---------------------------------------------------------------------------


def test_extract_from_path_nested_count_depth_and_usage(tmp_path: Path) -> None:
    session = tmp_path / "sess-1.jsonl"
    _write_jsonl(
        session,
        [
            _cc_user("2026-03-01T10:00:00.000Z", "do work", entrypoint="sdk-cli"),
            _cc_assistant(
                "2026-03-01T10:00:01.000Z",
                tool_name="Agent",
                tool_id="tool_agent_1",
                tool_input={"description": "top", "subagent_type": "Explore", "prompt": "x"},
                usage={"input_tokens": 1, "output_tokens": 1},
            ),
        ],
    )
    sub = tmp_path / "sess-1" / "subagents"
    _write_jsonl(
        sub / "agent-a1.jsonl",
        [
            _cc_assistant(
                "2026-03-01T10:00:02.000Z",
                tool_name="Agent",
                tool_id="tool_agent_2",
                tool_input={"description": "nested", "subagent_type": "Explore", "prompt": "y"},
                usage={"input_tokens": 20, "output_tokens": 10},
            ),
            _cc_assistant(
                "2026-03-01T10:00:08.000Z",
                tool_name="Write",
                tool_id="tool_write_a1",
                tool_input={"file_path": "a1.py", "content": "# x"},
            ),
        ],
    )
    _write_jsonl(sub / "agent-a1.meta.json", [_meta("tool_agent_1", "Explore", 1, "top")])
    _write_jsonl(
        sub / "agent-a2.jsonl",
        [
            _cc_assistant(
                "2026-03-01T10:00:03.000Z",
                tool_name="Read",
                tool_id="tool_read_a2",
                tool_input={"file_path": "README.md"},
                usage={"input_tokens": 5, "output_tokens": 2},
            ),
        ],
    )
    _write_jsonl(sub / "agent-a2.meta.json", [_meta("tool_agent_2", "Explore", 2, "nested")])

    result = extract_from_path(session)
    summary = result["subagent_summary"]
    assert summary["subagents_total"] == 2
    assert summary["subagents_depth_max"] == 2
    assert summary["subagents_acting"] == 1  # a1 wrote a1.py
    assert summary["subagents_readonly"] == 1  # a2 only Read
    assert summary["subagents_scratch"] == 0
    assert summary["subagent_tokens_total"] == 37  # 30 + 7
    # Per-model split sums the children's token types (3394): a1 = 20/10, a2 = 5/2.
    assert summary["subagent_usage_by_model"] == {
        "claude-opus-4-6": {"input_tokens": 25, "output_tokens": 12}
    }
    assert summary["spawns_total"] == 1
    assert summary["session_kind"] == "oneshot"


def test_extract_from_path_no_subagents_is_zeroed(tmp_path: Path) -> None:
    session = tmp_path / "solo.jsonl"
    _write_jsonl(
        session,
        [
            _cc_user("2026-03-01T10:00:00.000Z", "hello", entrypoint="cli"),
            _cc_assistant(
                "2026-03-01T10:00:01.000Z",
                tool_name="Read",
                tool_id="r1",
                tool_input={"file_path": "x.py"},
            ),
        ],
    )
    summary = extract_from_path(session)["subagent_summary"]
    expected = empty_summary()
    expected["session_kind"] = "interactive"
    expected["active_seconds"] = 1
    assert summary["subagents_total"] == 0
    assert summary["subagents_depth_max"] == 0
    assert summary["subagents_max_concurrent"] == 0
    assert summary["session_kind"] == "interactive"
    assert set(summary) == set(expected)


def test_concurrency_and_parent_kept_working(tmp_path: Path) -> None:
    session = tmp_path / "par.jsonl"
    parent = [
        _cc_user("2026-03-01T10:00:00.000Z", "parallel please", entrypoint="cli"),
        _cc_assistant(
            "2026-03-01T10:00:01.000Z",
            tool_name="Agent",
            tool_id="tool_a",
            tool_input={"description": "a", "subagent_type": "Explore", "prompt": "a"},
        ),
        _cc_assistant(
            "2026-03-01T10:00:02.000Z",
            tool_name="Agent",
            tool_id="tool_b",
            tool_input={"description": "b", "subagent_type": "Explore", "prompt": "b"},
        ),
        # non-spawn parent turn after both children have started
        _cc_assistant(
            "2026-03-01T10:00:08.000Z",
            tool_name="Read",
            tool_id="tool_read",
            tool_input={"file_path": "notes.md"},
        ),
        _cc_user("2026-03-01T10:00:12.000Z", _notif("a", "tool_a", "alpha-result")),
        _cc_user("2026-03-01T10:00:16.000Z", _notif("b", "tool_b", "beta-result")),
    ]
    _write_jsonl(session, parent)
    sub = tmp_path / "par" / "subagents"
    _write_jsonl(
        sub / "agent-a.jsonl",
        [
            _cc_assistant(
                "2026-03-01T10:00:03.000Z",
                tool_name="Grep",
                tool_id="g1",
                tool_input={"pattern": "x"},
            ),
            _cc_tool_result("2026-03-01T10:00:04.000Z", "g1", "x" * 50),
            _cc_assistant("2026-03-01T10:00:11.000Z", text="done a"),
        ],
    )
    _write_jsonl(sub / "agent-a.meta.json", [_meta("tool_a", "Explore", 1, "a")])
    _write_jsonl(
        sub / "agent-b.jsonl",
        [
            _cc_assistant(
                "2026-03-01T10:00:06.000Z",
                tool_name="Grep",
                tool_id="g2",
                tool_input={"pattern": "y"},
            ),
            _cc_tool_result("2026-03-01T10:00:07.000Z", "g2", "y" * 20),
            _cc_assistant("2026-03-01T10:00:15.000Z", text="done b"),
        ],
    )
    _write_jsonl(sub / "agent-b.meta.json", [_meta("tool_b", "Explore", 1, "b")])

    summary = extract_from_path(session)["subagent_summary"]
    assert summary["subagents_total"] == 2
    assert summary["subagents_max_concurrent"] == 2
    assert summary["subagents_readonly"] == 2
    assert summary["spawns_total"] == 2
    assert summary["spawns_parent_kept_working"] == 2
    assert summary["subagent_tool_output_bytes"] == 70
    assert summary["subagent_report_bytes"] > 0
    assert summary["subagent_seconds_total"] >= 8
    assert summary["session_kind"] == "interactive"
    assert summary["parent_idle_max_seconds"] >= 0
    children = summary["subagent_children"]
    assert len(children) == 2
    assert {c["agent_type"] for c in children} == {"Explore"}
    assert {c["label"] for c in children} == {"readonly"}
    assert all(c["result_used"] is True for c in children)
    assert sum(c["tool_output_bytes"] for c in children) == 70


def test_kept_working_uses_launch_ts_when_agent_call_has_no_id() -> None:
    """Parent work between launch and child's first record still counts.

    Real Claude Code Agent tool_use blocks sometimes omit id, and child
    metadata can be missing — both used to start the kept-working window
    at the child's first record and drop the in-between parent turn.
    """
    parent = [
        _cc_user("2026-03-01T10:00:00.000Z", "go"),
        _cc_assistant(
            "2026-03-01T10:00:01.000Z",
            tool_name="Agent",
            tool_id=None,
            tool_input={"subagent_type": "Explore", "prompt": "a"},
        ),
        _cc_assistant(
            "2026-03-01T10:00:02.000Z",
            tool_name="Read",
            tool_id="r1",
            tool_input={"file_path": "x.md"},
        ),
    ]
    child = [
        _cc_assistant(
            "2026-03-01T10:00:03.000Z",
            tool_name="Grep",
            tool_id="g1",
            tool_input={"pattern": "x"},
        ),
        _cc_assistant("2026-03-01T10:00:05.000Z", text="done"),
    ]
    summary = summarize_subagents(
        parent,
        [ChildSpec(records=child, spawn_depth=1, session_id="agent-orphan")],
        harness="claude-code",
    )
    assert summary["spawns_total"] == 1
    assert summary["spawns_parent_kept_working"] == 1


def test_idless_launch_assignment_is_order_independent() -> None:
    """Ambiguous (id-less) launches are assigned in chronological order.

    With one eligible launch and two id-less children, the children list's
    filename order used to decide which child claimed the launch, shifting
    that child's kept-working window and changing the kept count. Matching in
    ascending first-record order makes the result independent of list order.
    """
    parent = [
        _cc_user("2026-03-01T10:00:00.000Z", "go"),
        _cc_assistant(
            "2026-03-01T10:00:01.000Z",
            tool_name="Agent",
            tool_id=None,
            tool_input={"subagent_type": "Explore", "prompt": "a"},
        ),
        # non-spawn parent work between the launch and the children's records
        _cc_assistant(
            "2026-03-01T10:00:03.000Z",
            tool_name="Read",
            tool_id="r1",
            tool_input={"file_path": "x.md"},
        ),
        _cc_assistant(
            "2026-03-01T10:00:08.000Z",
            tool_name="Read",
            tool_id="r2",
            tool_input={"file_path": "y.md"},
        ),
        # a second id-less launch neither child may use (starts after them)
        _cc_assistant(
            "2026-03-01T10:00:10.000Z",
            tool_name="Agent",
            tool_id=None,
            tool_input={"subagent_type": "Explore", "prompt": "b"},
        ),
    ]
    early = [
        _cc_assistant(
            "2026-03-01T10:00:05.000Z",
            tool_name="Grep",
            tool_id="g1",
            tool_input={"pattern": "x"},
        ),
        _cc_assistant("2026-03-01T10:00:07.000Z", text="done early"),
    ]
    late = [
        _cc_assistant(
            "2026-03-01T10:00:06.000Z",
            tool_name="Grep",
            tool_id="g2",
            tool_input={"pattern": "y"},
        ),
        _cc_assistant("2026-03-01T10:00:20.000Z", text="done late"),
    ]
    c_early = ChildSpec(records=early, spawn_depth=1, session_id="agent-early")
    c_late = ChildSpec(records=late, spawn_depth=1, session_id="agent-late")

    forward = summarize_subagents(parent, [c_early, c_late], harness="claude-code")
    reverse = summarize_subagents(parent, [c_late, c_early], harness="claude-code")

    assert forward["spawns_parent_kept_working"] == reverse["spawns_parent_kept_working"]
    assert forward["spawns_parent_kept_working"] == 2


def test_summarize_subagents_direct_without_tree() -> None:
    parent = [
        _cc_user("2026-03-01T10:00:00.000Z", "BOB_SESSION_SENTINEL=deadbeef"),
        _cc_assistant(
            "2026-03-01T10:00:01.000Z",
            tool_name="Agent",
            tool_id="t1",
            tool_input={"subagent_type": "general-purpose", "prompt": "x"},
            entrypoint="sdk-cli",
        ),
    ]
    child = [
        _cc_assistant(
            "2026-03-01T10:00:02.000Z",
            tool_name="Write",
            tool_id="w1",
            tool_input={"file_path": "/tmp/out.md", "content": "x"},
            usage={"input_tokens": 4, "output_tokens": 1},
        )
    ]
    summary = summarize_subagents(
        parent,
        [ChildSpec(records=child, spawn_depth=1, session_id="agent-x", tool_use_id="t1")],
        harness="claude-code",
    )
    assert summary["subagents_total"] == 1
    assert summary["subagents_scratch"] == 1
    assert summary["subagents_acting"] == 0
    assert summary["subagent_tokens_total"] == 5
    assert summary["session_kind"] == "autonomous"


def test_result_used_unknown_when_harness_emits_no_notifications() -> None:
    """gptme/codex never write <task-notification> blocks, so a missing
    notification is absence of signal — not evidence the child's result went
    unused. Marking it False would label all such delegation as wasteful."""
    parent = [
        _cc_user("2026-03-01T10:00:00.000Z", "BOB_SESSION_SENTINEL=deadbeef"),
        _cc_assistant(
            "2026-03-01T10:00:01.000Z",
            tool_name="Agent",
            tool_id="t1",
            tool_input={"subagent_type": "general-purpose", "prompt": "x"},
            entrypoint="sdk-cli",
        ),
    ]
    child = [
        _cc_assistant(
            "2026-03-01T10:00:05.000Z",
            tool_name="Write",
            tool_id="w1",
            tool_input={"file_path": "/tmp/out.md", "content": "x"},
        )
    ]
    spec = [ChildSpec(records=child, spawn_depth=1, session_id="agent-x", tool_use_id="t1")]
    summary = summarize_subagents(parent, spec, harness="gptme")
    assert summary["subagents_total"] == 1
    # No notifications in the parent at all → unknown, never False.
    assert summary["subagent_children"][0]["result_used"] is None

    # Contrast: when the parent *does* carry notifications, a child with no
    # matching notification is legitimately False — the annotation is
    # reachable, so the None above is the guard, not a skipped loop.
    parent_with_notif = parent + [
        _cc_user("2026-03-01T10:00:06.000Z", _notif("unrelated", "t-other"))
    ]
    summary2 = summarize_subagents(parent_with_notif, spec, harness="claude-code")
    assert summary2["subagent_children"][0]["result_used"] is False


def test_active_seconds_caps_long_gaps() -> None:
    parent = [
        _cc_user("2026-03-01T10:00:00.000Z", "hello", entrypoint="cli"),
        _cc_assistant("2026-03-01T10:00:10.000Z", text="ok"),
        # 2-hour resume gap should cap at 15 minutes
        _cc_assistant("2026-03-01T12:00:10.000Z", text="back"),
    ]
    summary = summarize_subagents(parent, [], harness="claude-code")
    assert summary["active_seconds"] == 10 + 15 * 60
    assert summary["session_kind"] == "interactive"


def test_read_session_tree_summary_matches_extract(tmp_path: Path) -> None:
    session = tmp_path / "match.jsonl"
    _write_jsonl(
        session,
        [
            _cc_user("2026-03-01T10:00:00.000Z", "x"),
            _cc_assistant(
                "2026-03-01T10:00:01.000Z",
                tool_name="Agent",
                tool_id="tool_z",
                tool_input={"description": "z", "subagent_type": "Explore", "prompt": "z"},
            ),
        ],
    )
    sub = tmp_path / "match" / "subagents"
    _write_jsonl(
        sub / "agent-z.jsonl",
        [_cc_assistant("2026-03-01T10:00:02.000Z", tool_name="Read", tool_id="r", tool_input={})],
    )
    _write_jsonl(sub / "agent-z.meta.json", [_meta("tool_z", "Explore", 1, "z")])
    tree = read_session_tree(session)
    via_extract = extract_from_path(session)["subagent_summary"]
    from gptme_sessions.subagent_summary import summarize_session_tree

    via_tree = summarize_session_tree(tree)
    assert via_extract["subagents_total"] == via_tree["subagents_total"] == 1
    assert via_extract["subagents_readonly"] == 1


def test_max_concurrency_single_record_is_one() -> None:
    # A child with only one timestamp (start == end) must count as 1, not 0.
    assert max_concurrency([(100.0, 100.0)]) == 1
    assert max_concurrency([(100.0, 100.0), (100.0, 100.0)]) == 2


def test_scan_gptme_child_writes_are_seen() -> None:
    from gptme_sessions.subagent_summary import _scan_gptme

    records = [
        {"role": "user", "content": "do the thing", "timestamp": "2026-03-01T10:00:00Z"},
        {
            "role": "assistant",
            "content": [
                {"type": "code", "lang": "save", "content": "/home/bob/repo/out.md\ncontent here"},
                {
                    "type": "code",
                    "lang": "bash",
                    "content": "curl https://example.com > /dev/null",
                },
            ],
            "timestamp": "2026-03-01T10:00:01Z",
        },
        {
            "role": "system",
            "content": [{"type": "console", "content": "ok" * 20}],
            "timestamp": "2026-03-01T10:00:02Z",
        },
    ]
    scan = _scan_gptme(records)
    assert scan.write_paths == ["/home/bob/repo/out.md"]
    assert scan.result_bytes == 40
    assert any("curl" in cmd for cmd in scan.bash_cmds)


def test_scan_gptme_read_tool_path_is_not_a_write() -> None:
    # Production false positive (2026-11-09): a read-only verifier child's
    # ``@read`` calls on conftest.py were counted as writes.
    from gptme_sessions.subagent_summary import _scan_gptme

    records = [
        {
            "role": "assistant",
            "content": '@read(c1): {"path": "/home/alice/repo/conftest.py"}\n'
            '@save(c2): {"path": "/home/alice/repo/out.md", "content": "x"}',
            "timestamp": "2026-03-01T10:00:01Z",
        }
    ]
    scan = _scan_gptme(records)
    assert scan.tools == {"read": 1, "save": 1}
    assert scan.write_paths == ["/home/alice/repo/out.md"]


def test_scan_gptme_reads_calls_from_message_text() -> None:
    from gptme_sessions.subagent_summary import _scan_gptme

    text = (
        "```save /home/alice/repo/out.md\nfirst line\n```\n"
        "```shell\ngit push\n```\n"
        "For example:\n```bash\nrm -rf /srv/x\n```\n"
        '```text\n@save(c1): {"path": "/etc/x"}\n```\n'
    )
    scan = _scan_gptme(
        [{"role": "assistant", "content": text, "timestamp": "2026-03-01T10:00:01Z"}]
    )
    assert scan.tools == {"save": 1, "shell": 1}
    assert scan.write_paths == ["/home/alice/repo/out.md"]
    assert scan.bash_cmds == ["git push"]


@pytest.mark.parametrize(
    "call",
    [
        "```ipython\nopen('/home/alice/repo/x.py', 'w').write('y')\n```\n",
        "```ipython\n%%bash\ngit push origin fix\n```\n",
        "```ipython\n%%bash -e\ngit push origin fix\n```\n",
        "```ipython\n%%script bash --bg\ngit push origin fix\n```\n",
        "```ipython\n%%script --bg /bin/sh\ngit push origin fix\n```\n",
        "```ipython\nx = 1\n!git push origin fix\n```\n",
        # The assignment form runs the same shell command.
        "```ipython\nout = !git push origin fix\n```\n",
        "```ipython\nfiles = %system rm -rf /home/alice/repo/build\n```\n",
        # A writefile cell's body is a file, not Python the heredoc can be read for.
        "```ipython\n%%writefile /home/alice/repo/x.py\nprint(1)\n```\n",
        "```ipython\n%%file -a /home/alice/repo/x.py\nprint(1)\n```\n",
        '@ipython(c1): {"code": "%%sh\\nrm -rf /home/alice/repo/build"}',
        """@ipython(c1): {"code": "open('/home/alice/repo/x.py', 'w').write('y')"}""",
        "```gh pr create --title x --body y\n```\n",
        '@gh(c1): {"command": "pr merge 5"}',
    ],
)
def test_gptme_child_that_writes_from_python_or_gh_is_acting(call: str) -> None:
    from gptme_sessions.subagent_summary import _scan_gptme, classify_agent

    scan = _scan_gptme(
        [{"role": "assistant", "content": call, "timestamp": "2026-03-01T10:00:01Z"}]
    )
    assert classify_agent(scan.tools, scan.bash_cmds, scan.write_paths)[0] == "acting"


@pytest.mark.parametrize("backslashes", range(5))
@pytest.mark.parametrize("expansion", ["$DOC", "$(cat m.graphql)", "`cat m.graphql`"])
def test_gptme_graphql_expansion_respects_backslash_pairs(backslashes: int, expansion: str) -> None:
    from gptme_sessions.subagent_summary import _scan_gptme

    if expansion.startswith("`") and backslashes % 2:
        expansion = expansion[:-1] + "\\`"  # Both literal backticks must be escaped.
    command = 'gh api graphql -f query="query A{a} ' + "\\" * backslashes + expansion + '"'
    scan = _scan_gptme([{"role": "assistant", "content": f"```shell\n{command}\n```\n"}])
    expected = "acting" if backslashes % 2 == 0 else "readonly"
    assert classify_agent(scan.tools, scan.bash_cmds, scan.write_paths)[0] == expected


@pytest.mark.parametrize("magic", ["%%writefile", "%%file -a", "%%writefile --append"])
@pytest.mark.parametrize(
    "body", ["open('out.txt','w').write('x')", "!git push origin fix", "%system git push"]
)
@pytest.mark.parametrize("call_format", ["fence", "native"])
def test_gptme_scratch_writefile_body_is_data(magic: str, body: str, call_format: str) -> None:
    from gptme_sessions.subagent_summary import _scan_gptme

    code = f"{magic} /tmp/scratch/t.py\n{body}"
    call = (
        f"```ipython\n{code}\n```\n"
        if call_format == "fence"
        else "@ipython(c1): " + json.dumps({"code": code})
    )
    scan = _scan_gptme([{"role": "assistant", "content": call}])
    assert scan.write_paths == ["/tmp/scratch/t.py"]
    assert classify_agent(scan.tools, scan.bash_cmds, scan.write_paths)[0] == "scratch"
    assert scan.bash_cmds == []


@pytest.mark.parametrize("magic", ["", "%%script python3\n", "%%script --bg /usr/bin/node\n"])
def test_gptme_child_that_only_compares_in_python_is_readonly(magic: str) -> None:
    from gptme_sessions.subagent_summary import _scan_gptme, classify_agent

    call = f"```ipython\n{magic}if len(rows) > self.limit:\n    print(rows)\n```\n"
    scan = _scan_gptme(
        [{"role": "assistant", "content": call, "timestamp": "2026-03-01T10:00:01Z"}]
    )
    assert classify_agent(scan.tools, scan.bash_cmds, scan.write_paths)[0] == "readonly"


def test_summarize_subagents_gptme_child_not_readonly() -> None:
    parent = [
        {"role": "user", "content": "spawn", "timestamp": "2026-03-01T10:00:00Z"},
        {
            "role": "assistant",
            "content": [{"type": "code", "lang": "bash", "content": "gptme child prompt"}],
            "timestamp": "2026-03-01T10:00:01Z",
        },
    ]
    child = [
        {
            "role": "assistant",
            "content": [
                {"type": "code", "lang": "save", "content": "/home/bob/repo/file.py\nprint('hi')"}
            ],
            "timestamp": "2026-03-01T10:00:02Z",
        }
    ]
    summary = summarize_subagents(
        parent,
        [ChildSpec(records=child, spawn_depth=1, session_id="agent-x")],
        harness="gptme",
    )
    assert summary["subagents_total"] == 1
    assert summary["subagents_acting"] == 1
    assert summary["subagents_readonly"] == 0


def test_scan_generic_child_tool_calls_are_seen() -> None:
    # Unknown-harness children (generic scan) must still expose tool calls,
    # commands, write paths, and tool output bytes — otherwise classify_agent
    # marks a file-writing child ``readonly`` and result_bytes is dropped.
    from gptme_sessions.subagent_summary import _scan_generic

    records = [
        {"role": "user", "content": "go", "timestamp": "2026-03-01T10:00:00Z"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "name": "save",
                    "input": {"path": "/home/bob/repo/out.py", "content": "print(1)"},
                },
                {
                    "type": "tool_use",
                    "name": "shell",
                    "input": {"command": "pytest -q"},
                },
                {"type": "tool_result", "content": "x" * 30},
            ],
            "timestamp": "2026-03-01T10:00:01Z",
        },
    ]
    scan = _scan_generic(records)
    assert scan.write_paths == ["/home/bob/repo/out.py"]
    assert scan.bash_cmds == ["pytest -q"]
    assert scan.result_bytes == 30
    assert scan.tools == {"save": 1, "shell": 1}


def test_scan_cc_tool_result_counts_text_not_json_dump() -> None:
    # Real Claude Code tool_result content is a list of blocks, not a string.
    # Counting json.dumps of that list inflates subagent_tool_output_bytes.
    from gptme_sessions.subagent_summary import _scan_cc

    text = "hello world"
    records = [
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:01.000Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": text}],
                    }
                ],
            },
        }
    ]
    scan = _scan_cc(records)
    assert scan.result_bytes == len(text)
    dumped = json.dumps([{"type": "text", "text": text}])
    assert len(dumped) > len(text)


def test_scan_cc_tool_result_deduplicates_by_tool_use_id() -> None:
    # Resumed CC transcripts replay history — same tool_use_id appears twice.
    # result_bytes must count each tool_use_id only once.
    from gptme_sessions.subagent_summary import _scan_cc

    text = "output text"
    tool_result_block = {
        "type": "tool_result",
        "tool_use_id": "tool-abc",
        "content": [{"type": "text", "text": text}],
    }
    records = [
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:01.000Z",
            "message": {"role": "user", "content": [tool_result_block]},
        },
        # Same tool_use_id replayed in resumed transcript — must NOT double-count.
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:02.000Z",
            "message": {"role": "user", "content": [tool_result_block]},
        },
    ]
    scan = _scan_cc(records)
    assert scan.result_bytes == len(
        text
    ), f"Expected {len(text)}, got {scan.result_bytes} — duplicate tool_use_id double-counted"


def test_scan_generic_tool_result_counts_text_not_json_dump() -> None:
    from gptme_sessions.subagent_summary import _scan_generic

    text = "hello world"
    records = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_result",
                    "content": [{"type": "text", "text": text}],
                }
            ],
            "timestamp": "2026-03-01T10:00:01Z",
        }
    ]
    scan = _scan_generic(records)
    assert scan.result_bytes == len(text)


def test_summarize_subagents_generic_child_not_readonly() -> None:
    parent = [
        {"role": "user", "content": "spawn", "timestamp": "2026-03-01T10:00:00Z"},
        {
            "role": "assistant",
            "content": [{"type": "code", "lang": "bash", "content": "gptme child prompt"}],
            "timestamp": "2026-03-01T10:00:01Z",
        },
    ]
    child = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "name": "save",
                    "input": {"path": "/home/bob/repo/file.py", "content": "print('hi')"},
                }
            ],
            "timestamp": "2026-03-01T10:00:02Z",
        }
    ]
    summary = summarize_subagents(
        parent,
        [ChildSpec(records=child, spawn_depth=1, session_id="agent-x")],
        harness=None,
    )
    assert summary["subagents_acting"] == 1
    assert summary["subagents_readonly"] == 0


def test_child_token_failure_does_not_drop_summary(monkeypatch) -> None:
    # One child's usage extraction raising must not abort the whole
    # summarize_subagents call (it is wrapped best-effort per child).
    import gptme_sessions.subagent_summary as mod

    parent = [
        {"role": "user", "content": "spawn", "timestamp": "2026-03-01T10:00:00Z"},
    ]
    child = [
        {
            "role": "assistant",
            "content": "hi",
            "timestamp": "2026-03-01T10:00:01Z",
        }
    ]

    def boom(records, harness):
        raise ValueError("malformed usage")

    monkeypatch.setattr(mod, "_child_usage", boom)
    summary = mod.summarize_subagents(
        parent,
        [ChildSpec(records=child, spawn_depth=1, session_id="agent-x")],
        harness=None,
    )
    assert summary["subagents_total"] == 1


def test_cmd_mutation_git_add_with_options_is_acting() -> None:
    # `git add -A` / `-p` must count as acting (negative lookahead must not
    # reject the leading `-` of an option).
    for cmd in ("git add -A", "git add -p foo.py", "git add ."):
        label, _ = cmd_mutation(cmd)
        assert label == "acting", cmd


def test_scan_cc_first_prompt_skips_tool_result_payload() -> None:
    from gptme_sessions.subagent_summary import _scan_cc

    records = [
        # Resumed transcript opens with a tool_result payload (queued/resume
        # attachment) — that is tool output, not the user's prompt.
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "content": [{"type": "text", "text": "queued tool output"}],
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:05Z",
            "message": {"content": "the real prompt"},
        },
    ]
    scan = _scan_cc(records)
    assert scan.first_prompt == "the real prompt"


def test_kept_working_populated_for_codex_and_gptme_parents() -> None:
    # Non-Claude harnesses must also get turn_ts, else kept-working is always 0.
    from gptme_sessions.subagent_summary import _scan_codex, _scan_gptme

    codex_records = [
        {
            "type": "response_item",
            "timestamp": "2026-03-01T10:00:00Z",
            "payload": {"type": "message", "role": "user", "content": "go"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-03-01T10:00:10Z",
            "payload": {"type": "message", "role": "assistant", "content": "done"},
        },
    ]
    assert len(_scan_codex(codex_records).turn_ts) == 1

    gptme_records = [
        {"role": "user", "content": "go", "timestamp": "2026-03-01T10:00:00Z"},
        {"role": "assistant", "content": "done", "timestamp": "2026-03-01T10:00:10Z"},
    ]
    assert len(_scan_gptme(gptme_records).turn_ts) == 1


def test_collect_notifications_nonnumeric_duration_ms():
    """A malformed third-party duration_ms must not abort the whole scan."""
    from gptme_sessions.subagent_summary import _collect_notifications

    text = (
        "<task-notification><summary>Agent t: done</summary>"
        "<task-id>a1</task-id><duration_ms>N/A</duration_ms>"
        "<result>ok</result></task-notification>"
        "<task-notification><summary>Agent t: done2</summary>"
        "<task-id>a2</task-id><duration_ms>1200</duration_ms>"
        "<result>ok2</result></task-notification>"
    )
    seen: set[tuple[str, int, int]] = set()
    dest: list[dict] = []
    _collect_notifications(text, 1.0, seen, dest)
    assert [d["task_id"] for d in dest] == ["a1", "a2"]


def test_cd_scratch_regex_excludes_worktrees():
    """cd into /tmp/worktrees/* must NOT set scratch (matches _SCRATCH_PATH_RE)."""
    from gptme_sessions.subagent_summary import _CD_SCRATCH_RE

    assert not _CD_SCRATCH_RE.search("cd /tmp/worktrees/feature && echo hi > out.md")
    assert _CD_SCRATCH_RE.search("cd /tmp && ls")
    assert _CD_SCRATCH_RE.search("cd /tmp/foo")


def test_relative_fileop_outside_scratch_is_acting():
    """Bash fileops with relative paths outside scratch classify as acting,
    consistent with the redirect path's bias."""
    from gptme_sessions.subagent_summary import cmd_mutation

    assert cmd_mutation("mv foo.py bar.py") == ("acting", "mv foo.py bar.py")
    assert cmd_mutation("cd /tmp && rm -f junk.tmp")[0] == "scratch"


def test_scan_cc_first_prompt_keeps_text_in_mixed_record() -> None:
    from gptme_sessions.subagent_summary import _scan_cc

    records = [
        # A user record can mix tool_result blocks with ordinary prompt text —
        # only the tool_result blocks are tool output, the text is the prompt.
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "content": [{"type": "text", "text": "queued tool output"}],
                    },
                    {"type": "text", "text": "BOB_SESSION_SENTINEL=abc autonomous work"},
                ]
            },
        },
    ]
    scan = _scan_cc(records)
    assert scan.first_prompt == "BOB_SESSION_SENTINEL=abc autonomous work"


def _codex_rollout(path, thread_id, *, parent=None, depth=1, spawn=False):
    """Write a minimal Codex rollout; a child names its parent thread."""
    source = (
        {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": depth}}}
        if parent
        else "exec"
    )
    rows = [
        {
            "type": "session_meta",
            "timestamp": "2026-11-12T14:00:00Z",
            "payload": {"id": thread_id, "source": source, "originator": "codex_exec"},
        }
    ]
    if spawn:
        rows.append(
            {
                "type": "response_item",
                "timestamp": "2026-11-12T14:01:00Z",
                "payload": {
                    "type": "function_call",
                    "name": "spawn_agent",
                    "arguments": json.dumps({"task_name": "audit", "message": "go"}),
                },
            }
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_codex_children_are_resolved_into_subagent_summary(tmp_path) -> None:
    """A Codex parent's child rollouts (separate threads) must be counted."""
    from gptme_sessions.signals import extract_from_path

    day = tmp_path / "2026" / "11" / "12"
    parent = _codex_rollout(day / "rollout-parent.jsonl", "p-1", spawn=True)
    _codex_rollout(day / "rollout-child.jsonl", "c-1", parent="p-1")
    _codex_rollout(day / "rollout-nested.jsonl", "c-2", parent="c-1", depth=2)
    _codex_rollout(day / "rollout-other.jsonl", "x-9", parent="someone-else")

    summary = extract_from_path(parent)["subagent_summary"]

    assert summary["subagents_total"] == 2
    assert summary["spawns_total"] == 1  # only the depth-1 child counts as a spawn
    assert summary["subagents_depth_max"] == 2


def test_codex_resumed_parent_finds_later_descendants(tmp_path) -> None:
    """Resumes and nested children may cross arbitrary day/month/year boundaries."""
    from gptme_sessions.transcript import codex_subagent_rollouts

    parent = _codex_rollout(tmp_path / "2026/11/12/rollout-parent.jsonl", "p-1")
    child = _codex_rollout(tmp_path / "2026/11/14/rollout-child.jsonl", "c-1", parent="p-1")
    nested = _codex_rollout(
        tmp_path / "2027/01/02/rollout-nested.jsonl", "c-2", parent="c-1", depth=2
    )
    _codex_rollout(tmp_path / "2027/01/02/rollout-other.jsonl", "x-1", parent="other")

    assert codex_subagent_rollouts(parent) == [
        (child, {"session_id": "c-1"}, 1),
        (nested, {"session_id": "c-2"}, 2),
    ]


@pytest.mark.parametrize("subagent", ["review", ["review"], 42, None, {"thread_spawn": "review"}])
def test_codex_non_spawn_sibling_does_not_hide_valid_children(tmp_path, subagent) -> None:
    """Non-spawn subagent sources must not abort the whole summary scan."""
    from gptme_sessions.signals import extract_from_path

    parent = _codex_rollout(tmp_path / "rollout-parent.jsonl", "p-1", spawn=True)
    _codex_rollout(tmp_path / "rollout-child.jsonl", "c-1", parent="p-1")
    (tmp_path / "rollout-other.jsonl").write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "other", "source": {"subagent": subagent}},
            }
        )
        + "\n"
    )

    summary = extract_from_path(parent)["subagent_summary"]
    assert summary["subagents_total"] == 1
    assert summary["spawns_total"] == 1


@pytest.mark.parametrize("corrupt_name", ["rollout-aaa.jsonl", "rollout-zzz.jsonl"])
def test_codex_invalid_utf8_sibling_does_not_hide_valid_children(tmp_path, corrupt_name) -> None:
    """A corrupt sibling must not discard children scanned before or after it."""
    from gptme_sessions.signals import extract_from_path
    from gptme_sessions.transcript import codex_subagent_rollouts

    parent = _codex_rollout(tmp_path / "rollout-parent.jsonl", "p-1", spawn=True)
    child = _codex_rollout(tmp_path / "rollout-child.jsonl", "c-1", parent="p-1")
    (tmp_path / corrupt_name).write_bytes(b'{"type":"session_meta","payload":\xff}\n')

    summary = extract_from_path(parent)["subagent_summary"]
    assert summary["subagents_total"] == 1
    assert summary["spawns_total"] == 1
    assert codex_subagent_rollouts(parent) == [(child, {"session_id": "c-1"}, 1)]


@pytest.mark.parametrize("reported_depth", [None, 1, 7])
def test_codex_summary_depth_is_relative_to_selected_parent(tmp_path, reported_depth) -> None:
    """Exact parent links define depth, even for a selected child rollout."""
    from gptme_sessions.signals import extract_from_path

    parent = _codex_rollout(tmp_path / "rollout-parent.jsonl", "p", parent="outer", depth=3)
    child = _codex_rollout(tmp_path / "rollout-child.jsonl", "c", parent="p")
    nested = _codex_rollout(tmp_path / "rollout-nested.jsonl", "g", parent="c")
    for path in (child, nested):
        row = json.loads(path.read_text())
        spawn = row["payload"]["source"]["subagent"]["thread_spawn"]
        if reported_depth is None:
            spawn.pop("depth")
        else:
            spawn["depth"] = reported_depth
        path.write_text(json.dumps(row) + "\n")

    summary = extract_from_path(parent)["subagent_summary"]
    assert summary["subagents_total"] == 2
    assert summary["spawns_total"] == 1
    assert summary["subagents_depth_max"] == 2


@pytest.mark.parametrize("bad_name", ["rollout-aaa.jsonl", "rollout-zzz.jsonl"])
def test_codex_unreadable_child_keeps_healthy_siblings(tmp_path, monkeypatch, caplog, bad_name):
    """A child disappearing after header discovery must not abort sibling parsing."""
    import gptme_sessions.signals as signals

    parent = _codex_rollout(tmp_path / "rollout-parent.jsonl", "p", spawn=True)
    bad = _codex_rollout(tmp_path / bad_name, "bad", parent="p")
    _codex_rollout(tmp_path / "rollout-child.jsonl", "c", parent="p")
    original = signals.parse_trajectory

    def parse(path):
        if path == bad:
            raise FileNotFoundError("child disappeared after header scan")
        return original(path)

    monkeypatch.setattr(signals, "parse_trajectory", parse)
    summary = signals.extract_from_path(parent)["subagent_summary"]
    assert summary["subagents_total"] == 1
    assert summary["spawns_total"] == 1
    assert str(bad) in caplog.text


@pytest.mark.parametrize("corrupt_name", ["agent-aaa.jsonl", "agent-zzz.jsonl"])
def test_cc_undecodable_subagent_does_not_abort_tree(tmp_path, corrupt_name) -> None:
    """A child still being appended (partial UTF-8 tail) is skipped, not fatal."""
    from gptme_sessions.subagent_summary import summarize_session_tree

    parent = _write_jsonl(
        tmp_path / "sess.jsonl",
        [_cc_user("2026-01-01T00:00:00Z", "go"), _cc_assistant("2026-01-01T00:00:01Z", text="ok")],
    )
    sub_dir = tmp_path / "sess" / "subagents"
    _write_jsonl(
        sub_dir / "agent-good.jsonl",
        [
            _cc_user("2026-01-01T00:00:02Z", "child"),
            _cc_assistant("2026-01-01T00:00:03Z", text="done"),
        ],
    )
    (sub_dir / corrupt_name).write_bytes(b'{"type":"user","message":"\xe2\x82')

    tree = read_session_tree(parent)
    assert [Path(n.trajectory_path).name for n in tree.subagents] == ["agent-good.jsonl"]
    # Same answer as the extract_from_path path, which already skipped the child.
    assert summarize_session_tree(tree) == extract_from_path(parent)["subagent_summary"]
    assert summarize_session_tree(tree)["subagents_total"] == 1


@pytest.mark.parametrize("corrupt_name", ["agent-aaa", "agent-zzz"])
@pytest.mark.parametrize("bad_depth", [1, "unknown"])
def test_cc_undecodable_parent_keeps_mapped_descendants(tmp_path, corrupt_name, bad_depth) -> None:
    """Unreadable spawn records must not hide independently discoverable children."""
    from gptme_sessions.subagent_summary import summarize_session_tree

    parent = _write_jsonl(
        tmp_path / "sess.jsonl",
        [_cc_assistant("2026-01-01T00:00:01Z", tool_name="Agent", tool_id="bad")],
    )
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    (sub / f"{corrupt_name}.jsonl").write_bytes(b'{"type":"user","message":"\xe2\x82')
    _write_jsonl(sub / f"{corrupt_name}.meta.json", [_meta("bad", "Explore", bad_depth, "bad")])
    _write_jsonl(
        sub / "agent-grandchild.jsonl",
        [_cc_assistant("2026-01-01T00:00:03Z", text="healthy descendant")],
    )
    _write_jsonl(sub / "agent-grandchild.meta.json", [_meta("nested", "Explore", 2, "nested")])

    tree = read_session_tree(parent)
    assert [Path(n.trajectory_path).stem for n in tree.subagents] == ["agent-grandchild"]
    assert tree.subagents[0].spawn_depth == 2
    assert summarize_session_tree(tree) == extract_from_path(parent)["subagent_summary"]
