"""Review regressions checked against real Bash, through the signals caller."""

import shutil
import subprocess

import pytest

from gptme_sessions import shell_parse
from gptme_sessions.signals import extract_signals_cc


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("command", "written"),
    [
        (
            'python3 - <<\'PY\'\nimport os\nos.system("""cat > tracked.md <<X\nhi\nX\n""")\nPY',
            ["tracked.md"],
        ),
        (
            'python - <<\'PY\'\nimport subprocess\nsubprocess.run("""cat > tracked.md <<X\nhi\nX\n""", shell=True, check=True)\nPY',
            ["tracked.md"],
        ),
        ("python3 - <<'PY'\ncmd = '''cat > b.md <<X\nhi\nX'''\nPY", []),
        (
            "awk -f - <<'EOF'\nBEGIN { system(\"cat > b.md <<X\\nhi\\nX\\n\") }\nEOF",
            ["b.md"],
        ),
        ("sed e <<'EOF'\ncat > b.md <<X\nEOF", ["b.md"]),
        ("BODY=$(cat <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)", []),
        ("BODY=\"$(cat <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)\"", []),
        ('echo "$(cat <<EOF\ncat > b.md <<X\nhi\nX\nEOF\n)"', []),
        ("printf '%s' \"$(cat <<EOF\ncat > b.md <<X\nhi\nX\nEOF\n)\"", []),
        ("bash -c \"$(cat <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)\"", ["b.md"]),
    ],
)
def test_heredoc_consumers_match_execution(tmp_path, monkeypatch, tree_sitter, command, written):
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, written)


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("later", "runs"),
    [
        ("cat a.sh > run.sh && bash run.sh", True),
        ('cat "a.sh" > "run.sh" && bash run.sh', True),
        ("cat < a.sh > run.sh && bash run.sh", True),
        ("cat a.sh 1> run.sh && bash run.sh", True),
        ("cat a.sh >> run.sh && bash run.sh", True),
        ("tee run.sh < a.sh; bash run.sh", True),
        ("cat a.sh | tee run.sh; bash run.sh", True),
        ("cat a.sh | tee run.sh | tee other.sh; bash other.sh", True),
        ("cat a.sh | tee run.sh; echo copied; bash run.sh", True),
        ("cat a.sh > run.sh; cat run.sh", False),
        ("tee run.sh < a.sh; cat run.sh", False),
        ("cat a.sh | tee run.sh; cat run.sh", False),
        ("cat a.sh; bash -c true", False),
        ("cat a.sh && bash -c true", False),
        ("cat a.sh\nbash -c true", False),
        ("cat a.sh | bash", True),
        ("cat < a.sh | bash", True),
        ("cat <a.sh | bash", True),
        ("cat -- a.sh | bash", True),
        ("/bin/cat a.sh | bash", True),
        ("cat a.sh | cat | bash", True),
        ("bash a.sh -o noexec", True),
        ("bash a.sh -n", True),
        ("bash -- a.sh -o noexec", True),
        ("bash -o noexec a.sh", False),
        ("bash -o pipefail -n a.sh", False),
        ("cat a.sh | head -n 100 | bash", True),
        ("cat a.sh | head | bash", True),
        ("cat a.sh | head -c 100 | bash", True),
        ("cat a.sh | head -n 100 | tee run.sh; bash run.sh", True),
        ("cat a.sh | head -n 0 | bash", False),
        ("cat a.sh | head -c 0 | bash", False),
        ("cat a.sh | head -n 100 | wc -l | bash -n", False),
        ("cat a.sh | tail -n 1 | bash -n", False),
        ("cat a.sh | cat > run.sh; bash run.sh", True),
        ("cat a.sh > run.sh | bash", False),
        ("cat a.sh | bash -c true", False),
        ("cat a.sh | bash -n", False),
        ("cat a.sh | tee run.sh; bash -c true", False),
        ("cat a.sh | tee run.sh | bash", True),
    ],
)
def test_redirected_script_copies(tmp_path, monkeypatch, tree_sitter, later, runs):
    command = "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n" + later
    _check_execution(
        tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"] if runs else ["a.sh"]
    )


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "header",
    ["cat > 'a b.sh' <<'EOF'", "cat <<'EOF' > 'a b.sh'", "tee 'a b.sh' <<'EOF'"],
)
@pytest.mark.parametrize(
    "later",
    [
        "bash 'a b.sh'",
        'bash "a b.sh"',
        r"bash a\ b.sh",
        "BODY=$(bash 'a b.sh')",
        "BODY=\"$(bash 'a b.sh')\"",
        "BODY=`bash 'a b.sh'`",
        "cat 'a b.sh' > 'run script.sh'; bash 'run script.sh'",
        "cat < 'a b.sh' | bash",
        "mv 'a b.sh' 'run script.sh'; bash 'run script.sh'",
        "cat 'a b.sh' | tee 'run script.sh'; echo copied; bash 'run script.sh'",
    ],
)
def test_quoted_script_path(tmp_path, monkeypatch, tree_sitter, header, later):
    command = header + "\ncat > b.md <<X\nhi\nX\nEOF\n" + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a b.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("quoted", [True, False])
def test_data_heredoc_in_expanding_substitution(tmp_path, monkeypatch, tree_sitter, quoted):
    delimiter = "'TEXT'" if quoted else "TEXT"
    command = "cat > a.md <<EOF\n$(cat <<" + delimiter + "\ncat > b.md <<X\nhi\nX\nTEXT\n)\nEOF"
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("count", [1, 3])
def test_head_retained_prefix_can_execute(tmp_path, monkeypatch, tree_sitter, count):
    command = (
        "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\n# trailing comment\nEOF\n"
        f"cat a.sh | head -n {count} | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("prefix_lines", [1, 5])
@pytest.mark.parametrize("how", ["append", "concatenate"])
def test_head_after_text_of_unknown_length_keeps_the_write(
    tmp_path, monkeypatch, tree_sitter, prefix_lines, how
):
    # How long the earlier text is can't be told from the command. With one earlier
    # line Bash runs the script's write; with five it does not. The write is reported
    # for both, as a lost write is worse than a false one.
    setup = f"printf '# prefix\\n%.0s' {{1..{prefix_lines}}} > x.sh\n"
    script = "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n"
    if how == "append":
        command = setup.replace("x.sh", "a.sh") + script.replace("> a.sh", ">> a.sh")
        command += "cat a.sh | head -n 4 | bash"
    else:
        command = setup + script + "cat x.sh a.sh | head -n 4 | bash"
    _check_execution(
        tmp_path,
        monkeypatch,
        tree_sitter,
        command,
        ["a.sh", "b.md"],
        executed=prefix_lines == 1,
    )


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_head_of_exact_copy_preserves_prefix_provenance(tmp_path, monkeypatch, tree_sitter):
    command = (
        "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\n# trailing comment\nEOF\n"
        "cat a.sh > run.sh\n"
        "cat run.sh | head -n 3 | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("delimiter", ["'E'", "E"])
@pytest.mark.parametrize(
    "later", ["bash s.sh", "cat s.sh | bash", "cat s.sh > run.sh; bash run.sh"]
)
def test_substitution_script_runs_after_outer_heredoc(
    tmp_path, monkeypatch, tree_sitter, delimiter, later
):
    command = (
        "cat > a.md <<EOF\n$(cat > s.sh <<"
        + delimiter
        + "\ncat > b.md <<X\nhi\nX\nE\n)\nEOF\n"
        + later
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.md", "b.md", "s.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("reader", "runs"),
    [
        ("head -c 3 | bash", False),
        ("head -c 3 | tee run.sh; bash run.sh", False),
        ("head -c 3 | cat > run.sh; bash run.sh", False),
        ("head -c 3 | tee run.sh; cp run.sh copy.sh; bash copy.sh", False),
        ("head -c 3 | cat > run.sh; cat run.sh | head -n 100 | bash", False),
        ("head -c 0 | bash", False),
        ("head -n 0 | bash", False),
        ("head -c 3 | head -n 100 | bash", False),
        ("head -n 100 | head -c 3 | bash", False),
        ("head -c 17 | bash", True),
        ("head -c 3 | bash; bash a.sh", True),
    ],
)
def test_head_executes_only_retained_bytes(tmp_path, monkeypatch, tree_sitter, reader, runs):
    command = "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\ncat a.sh | " + reader
    _check_execution(
        tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"] if runs else ["a.sh"]
    )


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_head_does_not_execute_later_commands(tmp_path, monkeypatch, tree_sitter):
    command = (
        "cat > a.sh <<'EOF'\n# first line\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("reader", ["head -n 1", "head -c 11", "head -c 12"])
def test_head_counts_script_bytes_after_tab_stripping(tmp_path, monkeypatch, tree_sitter, reader):
    command = (
        "cat > a.sh <<-'EOF'\n\t# café\n\tcat > b.md <<X\n\thi\n\tX\nEOF\n"
        "cat a.sh | " + reader + " | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "append", ["cat a.sh >> run.sh", "cat a.sh | tee -a run.sh", "cat a.sh | tee --append run.sh"]
)
def test_appending_invalidates_a_short_copy_bound(tmp_path, monkeypatch, tree_sitter, append):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 | tee run.sh; " + append + "; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("later", "runs"),
    [
        ("cat short.sh a.sh > run.sh; bash run.sh", True),
        ("cat short.sh a.sh | bash", True),
        ("cat short.sh a.sh | tee run.sh; bash run.sh", True),
        ("cat short.sh x.sh a.sh > run.sh; bash run.sh", True),
        ("cat short.sh - < a.sh > run.sh; bash run.sh", True),
        ("cat short.sh | cat - a.sh > run.sh; bash run.sh", True),
        ("cat short.sh | cat - a.sh | bash", True),
        ("cat a.sh | cat short.sh - | bash", True),
        ("cat short.sh | cat - x.sh 1> run.sh; bash run.sh", False),
        ("cat short.sh a.sh > run.sh; cat run.sh | head -n 5 | bash", True),
        ("cat short.sh a.sh > run.sh; cat run.sh | head -n 2 | bash", False),
        ("cat short.sh a.sh > run.sh; cp run.sh copy.sh; bash copy.sh", True),
        ("cat short.sh x.sh > run.sh; bash run.sh", False),
        ("cat short.sh short.sh > run.sh; bash run.sh", False),
        ("cat short.sh | cat x.sh > run.sh; bash run.sh", False),
        ("cat short.sh | cat 1> run.sh; bash run.sh", False),
        ("cat a.sh | cat 1> run.sh; bash run.sh", True),
        ("cat a.sh x.sh a.sh > run.sh; cat run.sh | head -n 4 | bash", True),
        ("cat a.sh | head -n 6 > run.sh; bash run.sh", True),
        ("cat a.sh | head -n 1 > run.sh; bash run.sh", False),
        ("cat a.sh | head -n 6 >> run.sh; bash run.sh", True),
        ("head -n 6 a.sh > run.sh; bash run.sh", True),
        ("head -6 < a.sh | bash", True),
        ("head -c 8 a.sh > run.sh; bash run.sh", False),
        ("head -n 1 a.sh | bash", False),
        ("head -n -1 a.sh > run.sh; bash run.sh", True),
        ("cat short.sh >> run.sh; bash run.sh", False),
        ("cat short.sh > run.sh; cat a.sh >> run.sh; bash run.sh", True),
        ("cat x.sh short.sh > run.sh; bash run.sh", False),
        ("cat short.sh | cat x.sh - | bash", False),
        ("cat a.sh | cat x.sh - | bash", True),
        ("cat a.sh | head -n -1 | bash", True),
        ("cat - < a.sh | head -n 2 | bash", True),
        ("cat - < a.sh | head -n 1 | bash", False),
        ("cat short.sh < a.sh | bash", False),
        ("cat a.sh | cat < short.sh | bash", False),
        ("cat a.sh | head -c 21 | bash; true", False),
        ("cat a.sh | head -c 22 | bash", True),
        ("head -n -1 a.sh | bash", True),
        ("head -n -1 a.sh > full.sh; cp short.sh run.sh; cp full.sh run.sh; bash run.sh", True),
        ("head -n -1 a.sh > full.sh; cp short.sh run.sh; mv full.sh run.sh; bash run.sh", True),
        ("cp short.sh run.sh; sed s/first/1/ a.sh > run.sh; bash run.sh", True),
        ("cp short.sh run.sh; { cat x.sh; cat a.sh; } > run.sh; bash run.sh", True),
    ],
)
def test_concatenated_copy_after_a_short_prefix(tmp_path, monkeypatch, tree_sitter, later, runs):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "echo true > x.sh; cat a.sh | head -n 1 | tee short.sh; " + later
    )
    # The reader tracker does not interpret echo's output. An untracked input
    # concatenated with a short copy may alias a.sh, so these keep a possible write.
    may_alias = later in {
        "cat short.sh | cat - x.sh 1> run.sh; bash run.sh",
        "cat short.sh x.sh > run.sh; bash run.sh",
        "cat x.sh short.sh > run.sh; bash run.sh",
        "cat short.sh | cat x.sh - | bash",
    }
    _check_execution(
        tmp_path,
        monkeypatch,
        tree_sitter,
        command,
        ["a.sh", "b.md"] if runs or may_alias else ["a.sh"],
        executed=runs,
    )


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "operand",
    ['"$PWD/a.sh"', '"${PWD}/a.sh"', "a.s?", "a.[s]h", '"$(pwd)/a.sh"', '"`pwd`/a.sh"', "absolute"],
)
def test_concatenated_alias_after_a_short_prefix(tmp_path, monkeypatch, tree_sitter, operand):
    if operand == "absolute":
        operand = f"'{tmp_path}/a.sh'"
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 | tee short.sh; "
        f"cat short.sh {operand} > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_concatenated_symlink_after_a_short_prefix(tmp_path, monkeypatch, tree_sitter):
    (tmp_path / "alias.sh").symlink_to("a.sh")
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 | tee short.sh; "
        "cat short.sh alias.sh > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("redirect", ["< a.sh", "0< a.sh", "< ./a.sh"])
@pytest.mark.parametrize("consumer", ["tee run.sh", "tee -a run.sh", "tee > run.sh"])
@pytest.mark.parametrize("producer", ["cat short.sh", "cat a.sh | head -n 1"])
def test_tee_redirect_replaces_a_short_pipe(
    tmp_path, monkeypatch, tree_sitter, redirect, consumer, producer
):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 | tee short.sh; "
        f"{producer} | {consumer} {redirect}; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_tee_short_redirect_replaces_a_full_pipe(tmp_path, monkeypatch, tree_sitter):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 | tee short.sh; "
        "cat a.sh | tee run.sh < short.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("option", ["-s", "-us", "--squeeze-blank"])
def test_head_after_squeezed_blank_lines(tmp_path, monkeypatch, tree_sitter, option):
    command = (
        "cat > a.sh <<'EOF'\n\n\n\n\ncat > b.md <<X\nhi\nX\nEOF\n"
        f"cat {option} a.sh | head -n 2 | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_head_retains_only_first_write(tmp_path, monkeypatch, tree_sitter):
    command = (
        "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\ncat > c.md <<Y\nbye\nY\nEOF\n"
        "cat a.sh | head -n 3 | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


def _check_execution(tmp_path, monkeypatch, tree_sitter, command, written, *, executed=None):
    if not shutil.which("bash"):
        pytest.skip("Bash is required for the execution oracle")
    program = command.split()[0]
    if program in ("python", "python3", "awk", "sed") and not shutil.which(program):
        pytest.skip(f"{program} is required for this execution oracle")
    if (
        program == "sed"
        and b"GNU sed"
        not in subprocess.run(["sed", "--version"], capture_output=True, check=False).stdout
    ):
        pytest.skip("The sed e-command regression requires GNU sed")
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    # Copy destinations are not heredoc writes. Check the nested write against
    # execution separately, then the parser and the actual transcript caller.
    nested = "tracked.md" if "tracked.md" in command else "b.md"
    assert (tmp_path / nested).exists() is (nested in written if executed is None else executed)
    messages = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}],
            },
        }
    ]
    assert sorted(extract_signals_cc(messages)["file_writes"]) == written
    assert sorted(shell_parse.bash_heredoc_write_paths(command)) == written


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
def test_multi_source_copy_keeps_each_prefix(tmp_path, monkeypatch, tree_sitter, copier):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "head -n 2 a.sh > short.sh; head -n 1 a.sh > comment.sh; "
        "cat comment.sh a.sh > long.sh; mkdir copies; "
        f"{copier} short.sh long.sh copies; head -n 2 copies/short.sh | bash"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("operand", ["'>'", '"<"', r"\>"])
def test_quoted_redirect_operand_keeps_following_script(
    tmp_path, monkeypatch, tree_sitter, operand
):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "head -n 1 a.sh > short.sh; "
        f"cat short.sh {operand} a.sh > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("reader", ["head -n 1", "head -c 8", "head -n 4"])
def test_head_header_tracks_only_its_output(tmp_path, monkeypatch, tree_sitter, reader):
    command = f"{reader} > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\nbash a.sh"
    _check_execution(
        tmp_path,
        monkeypatch,
        tree_sitter,
        command,
        ["a.sh", "b.md"] if reader == "head -n 4" else ["a.sh"],
    )


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("guard", ["false &&", "true ||"])
def test_skipped_reader_does_not_replace_a_full_copy(tmp_path, monkeypatch, tree_sitter, guard):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        f"cat a.sh > run.sh; {guard} head -n 1 a.sh > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("reader", ["cat short.sh 1", "cat short.sh | head -n 4 1"])
def test_numeric_filename_before_a_redirect_is_an_operand(
    tmp_path, monkeypatch, tree_sitter, reader
):
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        f"cp a.sh 1; head -n 1 a.sh > short.sh; {reader} > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("option", ["-n", "-b"])
def test_numbered_cat_still_performs_output_redirection(tmp_path, monkeypatch, tree_sitter, option):
    command = "cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n" f"cat {option} a.sh | bash; true"
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])
    assert (tmp_path / "b.md").read_bytes() == b""


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize("source", ['"$PWD/a.sh"', "alias.sh"])
def test_untracked_copy_overwrites_a_short_prefix(
    tmp_path, monkeypatch, tree_sitter, copier, source
):
    (tmp_path / "alias.sh").symlink_to("a.sh")
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "cat a.sh | head -n 1 > run.sh; "
        f"{copier} {source} run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize("extra_source", ["", "short.sh "])
@pytest.mark.parametrize("redirect", ["", "2>/dev/null", ">/dev/null", "< /dev/null", "2>&1"])
def test_untracked_directory_copy_overwrites_a_short_prefix(
    tmp_path, monkeypatch, tree_sitter, copier, extra_source, redirect
):
    (tmp_path / "inputs").mkdir()
    (tmp_path / "copies").mkdir()
    (tmp_path / "inputs" / "run.sh").symlink_to("../a.sh")
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        "head -n 1 a.sh > short.sh; head -n 1 a.sh > copies/run.sh; "
        f"{copier} {extra_source}inputs/run.sh copies {redirect}; bash copies/run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize(("source", "dest"), [("alias.sh", "1"), ("'>'", "run.sh")])
def test_copy_with_ambiguous_operator_or_numeric_operand(
    tmp_path, monkeypatch, tree_sitter, copier, source, dest
):
    (tmp_path / "alias.sh").symlink_to("a.sh")
    (tmp_path / ">").symlink_to("a.sh")
    command = (
        "cat > a.sh <<'EOF'\n# first\ncat > b.md <<X\nhi\nX\nEOF\n"
        f"head -n 1 a.sh > {dest}; {copier} {source} {dest} > /dev/null; bash {dest}"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("command", "written"),
    [
        ("head -c $((1<<20)) /dev/null > sample.txt", []),
        ("head -c $(((1+1)<<2)) /dev/null > sample.txt", []),
        ('head > out.md <<< "$x"', []),
        ("head > out.md <<< 'hi'", []),
        ("head /dev/null > out.md # <<EOF", []),
        ("head -n 1 > ./notes.md <<'EOF'\nhi\nEOF", ["./notes.md"]),
        ('head -n 1 > ./notes.md <<"EOF"\nhi\nEOF', ["./notes.md"]),
        ("head -n 1 > ./notes.md <<EOF\nhi\nEOF", ["./notes.md"]),
    ],
)
def test_head_only_reports_real_heredocs_without_normalizing_paths(
    tmp_path, monkeypatch, tree_sitter, command, written
):
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, written)


_SCRIPT = "cat > a.sh <<'EOF'\n{}\nEOF\n"
_WRITES_B = "cat > b.md <<X\nhi\nX"


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("setup", "body", "later", "written"),
    [
        # Overwriting a bounded copy from a file that is not a known copy: any of it may run.
        (
            "ln -s a.sh alias.sh\n",
            "# first\n" + _WRITES_B,
            "head -n 1 a.sh > run.sh; cp alias.sh run.sh; bash run.sh",
            ["a.sh", "b.md"],
        ),
        (
            "ln -s a.sh alias.sh\n",
            "# first\n" + _WRITES_B,
            "head -n 1 a.sh > run.sh; mv alias.sh run.sh; bash run.sh",
            ["a.sh", "b.md"],
        ),
        (
            "ln -s a.sh alias.sh\nmkdir d\n",
            "# first\n" + _WRITES_B,
            "head -n 1 a.sh > d/alias.sh; cp alias.sh d; bash d/alias.sh",
            ["a.sh", "b.md"],
        ),
        (
            "ln -s a.sh alias.sh\nmkdir d\n",
            "# first\n" + _WRITES_B,
            "head -n 1 a.sh > d/alias.sh; cp -t d alias.sh; bash d/alias.sh",
            ["a.sh", "b.md"],
        ),
        # Without the overwrite the bounded copy stays bounded.
        (
            "ln -s a.sh alias.sh\n",
            "# first\n" + _WRITES_B,
            "head -n 1 a.sh > run.sh; cp alias.sh other.sh; bash run.sh",
            ["a.sh"],
        ),
        (
            "",
            "# first\n" + _WRITES_B,
            "head -n 1 a.sh > run.sh; cp a.sh other.sh; bash run.sh",
            ["a.sh"],
        ),
        # Numbered output is not the script's bytes: a cut can end inside the number.
        ("", _WRITES_B, "cat -n a.sh | head -c 16 | bash; true", ["a.sh"]),
        ("", _WRITES_B, "cat -b a.sh | head -c 16 | bash; true", ["a.sh"]),
        ("", _WRITES_B, "cat -nb a.sh | head -c 16 | bash; true", ["a.sh"]),
        ("", _WRITES_B, "cat --number a.sh | head -c 16 | bash; true", ["a.sh"]),
        ("", _WRITES_B, "cat --number-nonblank a.sh | head -c 16 | bash; true", ["a.sh"]),
        # The numbered line is complete, so its redirect runs (as the command ``1``).
        ("", _WRITES_B, "cat -n a.sh | head -c 25 | bash; true", ["a.sh", "b.md"]),
        ("", _WRITES_B, "cat -n a.sh | bash; true", ["a.sh", "b.md"]),
        ("", "# c\n\n" + _WRITES_B, "cat -b a.sh | head -c 20 | bash; true", ["a.sh"]),
        # A later reader of a numbered copy.
        ("", _WRITES_B, "cat -n a.sh > n.sh; head -c 16 n.sh | bash; true", ["a.sh"]),
        ("", _WRITES_B, "cat -n a.sh > n.sh; bash n.sh; true", ["a.sh", "b.md"]),
        (
            "",
            _WRITES_B,
            "cat -n a.sh > n.sh; head -n 1 n.sh > m.sh; bash m.sh; true",
            ["a.sh", "b.md"],
        ),
        # Other transformations are not modelled: the whole script may run.
        ("", _WRITES_B, "cat -E a.sh | head -c 16 | bash; true", ["a.sh", "b.md"]),
    ],
)
def test_copy_overwrites_and_numbered_readers(
    tmp_path, monkeypatch, tree_sitter, setup, body, later, written
):
    command = setup + _SCRIPT.format(body) + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, written)


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("later", "written"),
    [
        # An unrelated redirect after ``&&`` consumes nothing.
        ("cat a.sh && echo done > log.txt", ["a.sh"]),
        ("cat a.sh || echo done > log.txt", ["a.sh"]),
        ("cat a.sh && echo done | tee log.txt", ["a.sh"]),
        ("touch log.txt; cat a.sh && cp log.txt other.txt", ["a.sh"]),
        # A conditional write that mentions the script or a copy of it keeps the whole script.
        ("cat a.sh > run.sh; false && head -n 1 a.sh > run.sh; bash run.sh", ["a.sh", "b.md"]),
        (
            "cat a.sh > r1.sh; cat a.sh > r2.sh; false && head -n 1 r1.sh > r2.sh; bash r2.sh",
            ["a.sh", "b.md"],
        ),
        ("cat a.sh && cat a.sh > run.sh; bash run.sh", ["a.sh", "b.md"]),
        ("cat a.sh > run.sh && echo done > log.txt; bash run.sh", ["a.sh", "b.md"]),
    ],
)
def test_conditional_write_needs_a_script_consumer(
    tmp_path, monkeypatch, tree_sitter, later, written
):
    command = _SCRIPT.format(_WRITES_B) + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, written)


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "later",
    [
        # Numbers go on across inputs and the unmodelled options change the bytes: any of
        # the script may run, which keeps a write that Bash does not make (cheaper than a lost one).
        "cat -n a.sh a.sh | head -c 16 | bash; true",
        "cat -n -s a.sh | head -c 16 | bash; true",
        "cat -T a.sh | head -c 16 | bash; true",
    ],
)
def test_unmodelled_cat_output_keeps_the_write(monkeypatch, tree_sitter, later):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    command = _SCRIPT.format(_WRITES_B) + later
    assert sorted(shell_parse.bash_heredoc_write_paths(command)) == ["a.sh", "b.md"]


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize(
    "option",
    [
        "--target-directory=d",
        "--target-directory d",
        "--target d",
        "--t=d",
        "-td",
        "-ftd",
        "-t d",
    ],
)
@pytest.mark.parametrize("after_source", [False, True])
def test_target_directory_option_invalidates_short_copy(
    tmp_path, monkeypatch, tree_sitter, copier, option, after_source
):
    (tmp_path / "d").mkdir()
    (tmp_path / "alias.sh").symlink_to(tmp_path / "a.sh")
    args = f"alias.sh {option}" if after_source else f"{option} alias.sh"
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + f"head -n 1 a.sh > d/alias.sh; {copier} {args}; bash d/alias.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("boundary", [";", "\n"])
@pytest.mark.parametrize("guard", ["true && echo ok", "false || echo ok"])
def test_conditional_state_ends_at_command_list_boundary(
    tmp_path, monkeypatch, tree_sitter, boundary, guard
):
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + f"{guard}{boundary} head -n 1 a.sh > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("guard", ["false &&", "true ||"])
@pytest.mark.parametrize("continuation", ["\n", "\n# continued list\n", "printf x | "])
def test_conditional_state_survives_continuations(
    tmp_path, monkeypatch, tree_sitter, guard, continuation
):
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + f"cat a.sh > run.sh; {guard} {continuation}head -n 1 a.sh > run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("first", ["-n", "-b"])
@pytest.mark.parametrize("second", ["-n", "-b"])
@pytest.mark.parametrize("via_copy", [False, True])
def test_repeated_numbering_keeps_executed_write(
    tmp_path, monkeypatch, tree_sitter, first, second, via_copy
):
    later = (
        f"cat {first} a.sh > numbered.sh; cat {second} numbered.sh | bash; true"
        if via_copy
        else f"cat {first} a.sh | cat {second} | bash; true"
    )
    command = _SCRIPT.format("# first\n" + _WRITES_B) + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "option", ["--target-directory=d", "--target-directory d", "-td", "-ftd", "-t d"]
)
@pytest.mark.parametrize("after_source", [False, True])
@pytest.mark.parametrize("trailing", ["", " -p", " --suffix=target", " -Starget"])
@pytest.mark.parametrize("script", ["short.sh", "d/short.sh"])
def test_target_directory_copy_preserves_unchanged_bound(
    tmp_path, monkeypatch, tree_sitter, option, after_source, trailing, script
):
    (tmp_path / "d").mkdir()
    args = f"short.sh {option}" if after_source else f"{option} short.sh"
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + f"head -n 1 a.sh > short.sh; cp {args}{trailing}; bash {script}"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize(
    "option", ["--target-directory=d", "--target-directory d", "-td", "-ftd", "-t d"]
)
def test_target_directory_tracks_a_new_script_copy(
    tmp_path, monkeypatch, tree_sitter, copier, option
):
    (tmp_path / "d").mkdir()
    command = _SCRIPT.format(_WRITES_B) + f"{copier} {option} a.sh; bash d/a.sh"
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize(
    "option", ["-n", "-fn", "--no-clobber", "--no-clob", "-i", "--interactive", "-u", "--update"]
)
@pytest.mark.parametrize(
    "form", ["{0} short.sh run.sh", "short.sh run.sh {0}", "{0} -T short.sh run.sh"]
)
def test_skipped_replacement_keeps_the_old_script(
    tmp_path, monkeypatch, tree_sitter, copier, option, form
):
    # ``touch`` makes the destination newer, so that an update skips it too.
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + "head -n 1 a.sh > short.sh; cat a.sh > run.sh; touch -d 2001-01-01 short.sh; "
        + f"{copier} {form.format(option)} < /dev/null; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("copier", ["cp", "mv"])
@pytest.mark.parametrize("option", ["-n -t d", "-nt d", "-ntd", "-n --target-directory=d"])
def test_skipped_replacement_in_a_target_directory(
    tmp_path, monkeypatch, tree_sitter, copier, option
):
    (tmp_path / "d").mkdir()
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + "cat a.sh > d/run.sh; head -n 1 a.sh > run.sh; "
        + f"{copier} {option} run.sh; bash d/run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("option", ["-f", "-Snew", "--suffix -n", "--suf -n", "--suffix=-u", "--"])
def test_certain_replacement_keeps_the_short_bound(tmp_path, monkeypatch, tree_sitter, option):
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + "cat a.sh > run.sh; head -n 1 a.sh > short.sh; "
        + f"cp {option} short.sh run.sh; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


_CUT = "head -n 1 a.sh > run.sh"


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "compound",
    [
        f"false && {{ echo x; {_CUT}; }}",
        f"true || ( cd .; {_CUT} )",
        f"true || {{\necho x\n{_CUT}\n}}",
        f"false && {{ (echo x); {_CUT}; }}",
        f"false && {{ echo x; }} | {_CUT}",
        f"if false; then {_CUT}; fi",
        f"if true; then echo done; else {_CUT}; fi",
        f"if false; then echo fi; {_CUT}; fi",
        f"if false; then echo $(echo x) fi; {_CUT}; fi",
        f"if false; then if true; then echo x; fi; {_CUT}; fi",
        f"while false; do echo x; {_CUT}; done",
        f"until true; do {_CUT}; done",
        f"for f in; do echo x; {_CUT}; done",
        f"case x in y) echo q; {_CUT};; esac",
        f"case x in (y) echo q; {_CUT};; esac",
        f"f() {{ echo q; {_CUT}; }}",
        f"f()\n{{\necho q\n{_CUT}\n}}",
        f"function f {{ echo q; {_CUT}; }}",
        f"function f() {{ {_CUT}; }}",
        f"function f () {{ echo q; {_CUT}; }}",
    ],
)
def test_skipped_compound_keeps_the_old_script(tmp_path, monkeypatch, tree_sitter, compound):
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B) + f"cat a.sh > run.sh; {compound}; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "before",
    [
        "cd . && (echo y)",
        "true && { echo x; }",
        "true && { if true; then echo x; fi }",
        "for i in 1; do echo x; done",
        "if true; then echo x; fi",
        "case x in x) echo y;; esac",
        "f() { echo x; }",
        "opts=(); { true; }",
        "echo $(); { true; }",
        "true && echo ${HOME} $(echo y) if for",
        "{ echo x",
    ],
)
def test_finished_compound_keeps_the_short_bound(tmp_path, monkeypatch, tree_sitter, before):
    end = "; }" if before == "{ echo x" else ""
    command = _SCRIPT.format("# first\n" + _WRITES_B) + f"{before}; {_CUT}{end}; bash run.sh"
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "later",
    [
        "cat a.sh && wc -l a.sh > count.txt",
        "cat a.sh && head -n 1 a.sh > first.txt; cat first.txt",
        "true && cp a.sh copy.sh; cat copy.sh",
        "if true; then cp a.sh backup.sh; fi",
        f"{_CUT}; bash run.sh; if true; then cp a.sh run.sh; fi",
        f"{_CUT}; bash run.sh; for i in 1; do cp a.sh run.sh; done",
        "for i in 1 2; do cat a.sh > /dev/null; done",
        "true && { cat a.sh > copy.sh; wc -l copy.sh; }",
        f"v=$(if true; then echo y; fi); {_CUT}; bash run.sh",
        f"v=$(for i in 1; do\necho y\ndone); {_CUT}; bash run.sh",
        f"opts=(); {{ {_CUT}; }}; bash run.sh",
        f"echo $(); {{ {_CUT}; }}; bash run.sh",
    ],
)
def test_script_that_is_not_run_in_full_has_no_nested_write(
    tmp_path, monkeypatch, tree_sitter, later
):
    command = _SCRIPT.format("# first\n" + _WRITES_B) + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "later",
    [
        f"cat a.sh > run.sh; true || {_CUT}; bash run.sh",
        "cat a.sh > run.sh; true || echo hi > run.sh; bash run.sh",
        "cat a.sh > run.sh; true || head -n 1 a.sh | tee run.sh; bash run.sh",
        "ln -s a.sh new.sh; true || head -n 1 a.sh > new.sh; bash new.sh",
        "ln -s a.sh new.sh; true || head -n 1 a.sh | tee new.sh; bash new.sh",
        "ln -s a.sh new.sh; true || head -n 1 a.sh | cat > new.sh; bash new.sh",
        "ln -s a.sh new.sh; if false; then head -n 1 a.sh | tee new.sh; fi; bash new.sh",
        f"{_CUT}; true && cp a.sh run.sh; bash run.sh",
        f"{_CUT}; true && cp a.sh run.sh && bash run.sh",
        "( cp a.sh run.sh ); bash run.sh",
        "(cd . && cp a.sh run.sh) > log.txt; bash run.sh",
        "( (cp a.sh run.sh) ); bash run.sh",
        "cp a.sh ')'; bash ')'",
        # Bodies that run after a later segment, or again after their own first segments.
        f"{_CUT}; for i in 1 2; do bash run.sh; cp a.sh run.sh; done",
        "for i in 1 2; do test -f run.sh && bash run.sh; cp a.sh run.sh; done",
        f"f() {{ cp a.sh run.sh; }}; {_CUT}; f; bash run.sh",
        f"f() {{ if true; then cp a.sh run.sh; fi; }}; {_CUT}; f; bash run.sh",
        f"f()\n(\ncp a.sh run.sh\n)\n{_CUT}; f; bash run.sh",
        f"{_CUT}; if true; then for i in 1 2; do bash run.sh; cp a.sh run.sh; done; fi",
        f"cat a.sh > run.sh; if false; then echo x 2>&1; {_CUT}; fi; bash run.sh",
    ],
)
def test_possible_write_keeps_what_a_later_run_executes(tmp_path, monkeypatch, tree_sitter, later):
    command = _SCRIPT.format("# first\n" + _WRITES_B) + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("guard", ["&&", "; true &&", "; false ||"])
@pytest.mark.parametrize(
    "writer",
    [
        'cat alias.sh > "$PWD/run.sh"',
        'cat alias.sh >& "$PWD/run.sh"',
        "cat alias.sh >& run.sh",
        'cat alias.sh &> "$PWD/run.sh"',
        'cat alias.sh >> "$PWD/run.sh"',
        'cp alias.sh "$PWD/run.sh"',
        'mv alias.sh "$PWD/run.sh"',
        'tee "$PWD/run.sh" < alias.sh',
        'cat alias.sh | tee "$PWD/run.sh"',
        'cat alias.sh > "${PWD}/run.sh"',
        'cat alias.sh > "$(pwd)/run.sh"',
        'cp -t "$PWD" inputs/run.sh',
    ],
)
def test_conditional_unresolved_destination_invalidates_a_short_copy(
    tmp_path, monkeypatch, tree_sitter, guard, writer
):
    (tmp_path / "alias.sh").symlink_to("a.sh")
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "run.sh").symlink_to("../a.sh")
    command = _SCRIPT.format("# first\n" + _WRITES_B) + f"{_CUT} {guard} {writer}; bash run.sh"
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("guard", ["true &&", "false ||", "if true; then"])
@pytest.mark.parametrize(
    "redirect", ["2>/dev/null", "2>>/dev/null", "2>&1", "2>&-", "2>errors.log", "3>errors.log"]
)
def test_conditional_descriptor_redirect_keeps_a_short_copy(
    tmp_path, monkeypatch, tree_sitter, guard, redirect
):
    end = "; fi" if guard.startswith("if") else ""
    command = (
        _SCRIPT.format("# first\n" + _WRITES_B)
        + f"{_CUT}; {guard} wc -l run.sh {redirect}{end}; bash run.sh"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("destination", ["run.sh", '"$PWD/run.sh"'])
@pytest.mark.parametrize("descriptor", [2, 3, 10])
def test_conditional_descriptor_can_overwrite_a_script(
    tmp_path, monkeypatch, tree_sitter, destination, descriptor
):
    (tmp_path / "alias.sh").symlink_to("a.sh")
    writer = f"bash -c 'cat alias.sh >&{descriptor}' {descriptor}>{destination}"
    command = _SCRIPT.format("# first\n" + _WRITES_B) + f"{_CUT} && {writer}; bash run.sh"
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


_FIRST = "# first\n" + _WRITES_B


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("setup", "later", "written"),
    [
        # Replacing a bounded copy with a link to the script: the whole script can run.
        ("", 'head -n 1 a.sh > run.sh; ln -sf "$PWD/a.sh" run.sh; bash run.sh', ["a.sh", "b.md"]),
        ("", "head -n 1 a.sh > run.sh; ln -sf a.sh run.sh; bash run.sh", ["a.sh", "b.md"]),
        ("", 'head -n 1 a.sh > run.sh; ln -s --force "$PWD/a.sh" run.sh; bash run.sh', None),
        ("", 'head -n 1 a.sh > run.sh; ln -sfT "$PWD/a.sh" run.sh; bash run.sh', None),
        ("", 'head -n 1 a.sh > run.sh; ln -sb "$PWD/a.sh" run.sh; bash run.sh', None),
        ("", 'head -n 1 a.sh > run.sh; ln -f "$PWD/a.sh" run.sh; bash run.sh', None),
        (
            "mkdir d\n",
            'head -n 1 a.sh > d/a.sh; ln -sf -t d "$PWD/a.sh"; bash d/a.sh',
            None,
        ),
        ("mkdir d\n", "head -n 1 a.sh > d/a.sh; ln -sf -t d ../a.sh; bash d/a.sh", None),
        (
            "mkdir d\n",
            "head -n 1 a.sh > d/a.sh; ln -sf --target-directory=d ../a.sh; bash d/a.sh",
            None,
        ),
        ("mkdir d\n", "head -n 1 a.sh > d/run.sh; ln -sf ../a.sh d/run.sh; bash d/run.sh", None),
        # Without -f ln leaves an existing destination as it was, so the cut copy stays cut.
        ("", 'head -n 1 a.sh > run.sh; ln -s "$PWD/a.sh" run.sh; bash run.sh', ["a.sh"]),
        # A link to a cut copy is as cut as the copy.
        ("", "head -n 1 a.sh > run.sh; ln -sf run.sh x.sh; bash x.sh", ["a.sh"]),
        ("", "head -n 1 a.sh > run.sh; ln run.sh x.sh; bash x.sh", ["a.sh"]),
        # dd replaces its output file like a copy.
        ("", "head -n 1 a.sh > run.sh; dd if=a.sh of=run.sh 2>/dev/null; bash run.sh", None),
        ("", 'head -n 1 a.sh > run.sh; dd if="$PWD/a.sh" of=run.sh 2>/dev/null; bash run.sh', None),
        ("", "head -n 1 a.sh > run.sh; dd if=run.sh of=x.sh 2>/dev/null; bash x.sh", ["a.sh"]),
    ],
)
def test_link_and_dd_replacements_invalidate_a_cut_copy(
    tmp_path, monkeypatch, tree_sitter, setup, later, written
):
    command = setup + _SCRIPT.format(_FIRST) + later
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, written or ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "link",
    [
        "ln -sf short.sh d/run.sh",
        "ln --symbolic --force short.sh d/run.sh",
        "ln -s -f short.sh d/run.sh",
        "ln -fsT short.sh d/run.sh",
        "ln short.sh d/run.sh -sf",
        "ln -sf -t d inputs/short.sh",
        "ln -sftd inputs/short.sh",
        "ln --symbolic --force --target-directory=d inputs/short.sh",
        "ln inputs/short.sh --symbolic --force --target-directory d",
    ],
)
def test_relative_symlink_does_not_inherit_current_directory_cut(
    tmp_path, monkeypatch, tree_sitter, link
):
    # The same relative name is cut in cwd but full in the link's directory.
    script = "d/short.sh" if "run.sh" not in link else "d/run.sh"
    command = (
        _SCRIPT.format(_FIRST)
        + "head -n 1 a.sh > short.sh; mkdir -p d/inputs inputs; cp a.sh d/short.sh; "
        + "cp short.sh inputs/short.sh; cp a.sh d/inputs/short.sh; "
        + f"{link}; bash {script}"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh", "b.md"])


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "link",
    [
        "ln -f short.sh d/run.sh",
        "ln -f -Ss short.sh d/run.sh",
        "ln -f --suffix --symbolic short.sh d/run.sh",
        "ln -ftds short.sh",
    ],
)
def test_hard_link_option_values_do_not_enable_symlink_mode(
    tmp_path, monkeypatch, tree_sitter, link
):
    script = "d/run.sh" if "run.sh" in link else "ds/short.sh"
    command = (
        _SCRIPT.format(_FIRST)
        + "head -n 1 a.sh > short.sh; mkdir d ds; cp a.sh ds/short.sh; "
        + f"{link}; bash {script}"
    )
    _check_execution(tmp_path, monkeypatch, tree_sitter, command, ["a.sh"])
