"""Journal writes route to journal_paths however the harness spells the path.

gptme/gptme-contrib#3565: a relative ``journal/...`` path was counted as a code
write in the gptme, Claude Code, Copilot and Grok extractors, while the absolute
spelling of the same file was routed to ``journal_paths``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from gptme_sessions.signals import (
    extract_signals,
    extract_signals_cc,
    extract_signals_copilot,
    extract_signals_grok,
)


def _gptme(path: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": f'@save(c0): {{"path": "{path}"}}',
            "timestamp": "2026-03-01T10:00:00+00:00",
        }
    ]


def _cc(path: str) -> list[dict]:
    return [
        {
            "type": "assistant",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Write", "input": {"file_path": path}}],
            },
        }
    ]


def _copilot(path: str) -> list[dict]:
    return [
        {
            "type": "assistant.message",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "data": {
                "toolRequests": [
                    {"name": "write", "toolCallId": "tc1", "arguments": {"path": path}}
                ]
            },
        }
    ]


def _grok(path: str) -> list[dict]:
    return [
        {"type": "available_commands", "commands": ["write"]},
        {
            "type": "tool_call",
            "toolName": "write",
            "toolCallId": "tc1",
            "rawInput": {"path": path, "content": "# Session"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "tc1",
            "status": "completed",
            "rawOutput": {"exit_code": 0, "output_for_prompt": "Written."},
        },
    ]


HARNESSES: list[tuple[str, Callable[[str], list[dict]], Callable[[list[dict]], dict]]] = [
    ("gptme", _gptme, extract_signals),
    ("claude-code", _cc, extract_signals_cc),
    ("copilot", _copilot, extract_signals_copilot),
    ("grok", _grok, extract_signals_grok),
]


@pytest.mark.parametrize("path", ["journal/2026-03-01/a.md", "/w/journal/2026-03-01/a.md"])
@pytest.mark.parametrize("name,build,extract", HARNESSES, ids=[h[0] for h in HARNESSES])
def test_journal_write_routes_to_journal_paths(name, build, extract, path):
    sigs = extract(build(path))
    assert path not in sigs["file_writes"]
    assert sigs["journal_paths"] == [path]


def test_extract_signals_cc_bash_heredoc_relative_journal_resolved_against_session_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A relative heredoc journal path resolves against the session's cwd.

    The analyzer runs post-session from an unrelated directory, so a relative
    ``journal/...`` path must not be resolved against the analyzer process cwd.
    """
    journal_file = tmp_path / "journal" / "2026-03-18" / "session.md"
    journal_file.parent.mkdir(parents=True)
    journal_file.write_text("entry")
    # Analyzer cwd is elsewhere: nothing here should be used for resolution.
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": "cat >> journal/2026-03-18/session.md << 'EOF'\n## Entry\nEOF"
                        },
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    # Recorded with the spelling the harness used, like every other extractor;
    # what the fix guarantees is that the write is not dropped.
    assert sigs["journal_paths"] == ["journal/2026-03-18/session.md"]
    assert sigs["file_writes"] == []


@pytest.mark.parametrize(
    "writer", ["cat >>", "tee -a", "sudo tee", "command tee", "env tee", "timeout 5 tee"]
)
def test_extract_signals_cc_bash_heredoc_relative_journal_after_cd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
):
    """A ``cd worktree && cat >> journal/...`` heredoc resolves against the cd target.

    The redirect runs after the ``cd``, so the file lives in the worktree, not in
    the session's starting directory. Resolving against the session cwd dropped
    the write entirely (the isfile guard failed and the path was not a
    file_write either), so the journal entry vanished from ``journal_paths``.
    """
    worktree = tmp_path / "worktree"
    journal_file = worktree / "journal" / "2026-03-18" / "session.md"
    journal_file.parent.mkdir(parents=True)
    journal_file.write_text("entry")
    start = tmp_path / "start"
    start.mkdir()
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(start),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": (
                                f"cd {worktree} && {writer} journal/2026-03-18/session.md"
                                " << 'EOF'\n## Entry\nEOF"
                            )
                        },
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["journal/2026-03-18/session.md"]
    assert sigs["file_writes"] == []


@pytest.mark.parametrize(
    "prefix",
    [
        "echo journal/2026-03-18/session.md;",
        # The earlier statement redirects too, but to /dev/null: not the write.
        "echo journal/2026-03-18/session.md > /dev/null;",
    ],
)
def test_extract_signals_cc_bash_heredoc_earlier_path_mention_keeps_the_cd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
):
    """An earlier mention of the path must not swallow the ``cd``.

    ``echo journal/x; cd sub; cat > journal/x <<EOF``: the write lands in
    ``sub/``, so the offset used to resolve the path must be the redirect's, not
    the echo argument's.
    """
    sub = tmp_path / "sub"
    journal_file = sub / "journal" / "2026-03-18" / "session.md"
    journal_file.parent.mkdir(parents=True)
    journal_file.write_text("entry")
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": (
                                f"{prefix} cd {sub} &&"
                                " cat > journal/2026-03-18/session.md << 'EOF'\n## Entry\nEOF"
                            )
                        },
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["journal/2026-03-18/session.md"]
    assert sigs["file_writes"] == []


@pytest.mark.parametrize(
    "command",
    [
        "cat >> journal\\2026-03-18\\session.md << 'EOF'\n## Entry\nEOF",
        "cd . && cat >> journal\\2026-03-18\\session.md << 'EOF'\n## Entry\nEOF",
    ],
)
def test_extract_signals_cc_bash_heredoc_windows_journal_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
):
    """A backslash-spelled heredoc journal path is not a code write.

    The heredoc pre-filter and the file-write loop used ``"/journal/"``, so a
    Windows-spelled journal heredoc was credited as a code write and never
    reached ``journal_paths``.
    """
    journal_file = tmp_path / "journal" / "2026-03-18" / "session.md"
    journal_file.parent.mkdir(parents=True)
    journal_file.write_text("entry")
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["journal\\2026-03-18\\session.md"]
    assert sigs["file_writes"] == []


def test_extract_signals_cc_bash_heredoc_cd_inside_a_body_is_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A ``cd`` line inside an earlier heredoc body must not move the shell.

    ``cat >> journal/a.md <<EOF1 ... cd /tmp ... EOF1`` feeds that line as data;
    the following journal write still resolves against the session cwd.
    """
    journal_a = tmp_path / "journal" / "a.md"
    journal_b = tmp_path / "journal" / "b.md"
    journal_a.parent.mkdir(parents=True)
    journal_a.write_text("a")
    journal_b.write_text("b")
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    command = (
        "cat >> journal/a.md <<'EOF1'\ncd /tmp\nEOF1\n"
        "cat >> journal/b.md <<'EOF2'\n## Entry\nEOF2"
    )
    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["journal/a.md", "journal/b.md"]
    assert sigs["file_writes"] == []


def test_extract_signals_cc_bash_heredoc_home_journal_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A ``~/journal/...`` heredoc path is expanded before the existence check."""
    journal_file = tmp_path / "journal" / "2026-03-18" / "session.md"
    journal_file.parent.mkdir(parents=True)
    journal_file.write_text("entry")
    monkeypatch.setenv("HOME", str(tmp_path))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(elsewhere),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": "cat >> ~/journal/2026-03-18/session.md << 'EOF'\n## Entry\nEOF"
                        },
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["~/journal/2026-03-18/session.md"]
    assert sigs["file_writes"] == []


def test_grok_journal_write_is_not_a_deliverable():
    """Grok records deliverable details only for non-journal writes."""
    sigs = extract_signals_grok(_grok("journal/2026-03-01/a.md"))
    assert sigs["journal_paths"] == ["journal/2026-03-01/a.md"]
    assert sigs["file_writes"] == []
    assert sigs["deliverables"] == []
    assert sigs["deliverable_details"] == []


@pytest.mark.parametrize(
    "path", ["C:\\work\\journal\\2026-03-01\\a.md", "journal\\2026-03-01\\a.md"]
)
@pytest.mark.parametrize("name,build,extract", HARNESSES, ids=[h[0] for h in HARNESSES])
def test_windows_journal_write_routes_to_journal_paths(name, build, extract, path):
    """A backslash-spelled journal path is a journal write in every extractor."""
    sigs = extract(build(path))
    assert path not in sigs["file_writes"]
    assert sigs["journal_paths"] == [path]


@pytest.mark.parametrize(
    "cd",
    [
        'cd "$(git rev-parse --show-toplevel)"',
        "cd $(git rev-parse --show-toplevel)",
        "cd $WT",
        'cd "${WT}"',
        "cd `pwd`",
        # An unknown directory stays unknown through a relative step.
        "cd $WT && cd sub",
    ],
)
def test_extract_signals_cc_bash_heredoc_after_cd_to_unexpanded_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cd: str
):
    """A journal heredoc after ``cd "$(...)"`` or ``cd $VAR`` is still a journal write.

    gptme/gptme-contrib#3722: the analyzer cannot expand the ``cd`` target, so the
    directory at the redirect is unknown. Joining the literal ``$(...)`` onto the
    session cwd dropped the write; the relative ``journal/`` rule applies instead.
    """
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": (
                                f"{cd} && cat >> journal/2026-03-18/session.md"
                                " << 'EOF'\n## Entry\nEOF"
                            )
                        },
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["journal/2026-03-18/session.md"]
    assert sigs["file_writes"] == []


@pytest.mark.parametrize("target", ["journal/${DATE}/session.md", "journal/$DATE/session.md"])
def test_extract_signals_cc_bash_heredoc_unexpanded_journal_path_after_unknown_cd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
):
    """``cd $WT && cat >> journal/${DATE}/x.md`` must not match the analyzer's journal/.

    Both the directory and the file name are unknown, so the write is not
    recorded; globbing the relative pattern would pick an unrelated journal file
    from whatever workspace the analyzer runs in.
    """
    decoy = tmp_path / "analyzer" / "journal" / "2026-03-17" / "session.md"
    decoy.parent.mkdir(parents=True)
    decoy.write_text("other session")
    monkeypatch.chdir(tmp_path / "analyzer")

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": f"cd $WT && cat >> {target} << 'EOF'\n## Entry\nEOF"},
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == []


@pytest.mark.parametrize("target", ["journal/${DATE}/session.md", "journal/$DATE/session.md"])
def test_extract_signals_cc_bash_heredoc_unexpanded_journal_path_after_unknown_cd_no_session_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
):
    """The same decoy case when the session recorded no cwd at all."""
    decoy = tmp_path / "analyzer" / "journal" / "2026-03-17" / "session.md"
    decoy.parent.mkdir(parents=True)
    decoy.write_text("other session")
    monkeypatch.chdir(tmp_path / "analyzer")

    msgs = [
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": f"cd $WT && cat >> {target} << 'EOF'\n## Entry\nEOF"},
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == []


@pytest.mark.parametrize(
    "target", ["journal/2026-03-18/session.md", "journal/$(date +%Y-%m-%d)/session.md"]
)
def test_extract_signals_cc_bash_heredoc_journal_after_unknown_cd_no_session_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
):
    """``cd $WT`` with no recorded session cwd keeps the relative journal/ path.

    The ``$(date ...)`` spelling is rewritten before the check, so the redirect's
    position in the command must be found from the original spelling.
    """
    monkeypatch.chdir(tmp_path)
    msgs = [
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": f"cd $WT && cat >> {target} << 'EOF'\n## Entry\nEOF"},
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == ["journal/2026-03-18/session.md"]
