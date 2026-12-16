"""Git-Session-Id prepare-commit-msg hook: add, preserve, recover.

This hook already works in live agent core.hooksPath trees. The contrib
dotfiles copy is the source of truth.

Tests invoke the hook against temporary commit-message files. They do not
create commits or mutate repository history.
"""

from __future__ import annotations

import os
import runpy
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "dotfiles"
    / ".config"
    / "git"
    / "hooks"
    / "prepare-commit-msg"
)
resolve_session_id = runpy.run_path(str(HOOK))["resolve_session_id"]

SCRUBBED = (
    "GIT_COMMITTER_SESSION_ID",
    "AGENT_SESSION_ID",
    "BOB_SESSION_ID",
    "GIT_SAFE_COMMIT_SESSION_ID",
    "CC_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
)


def _clean_env(**extra: str) -> dict[str, str]:
    """Strip inherited GIT_* vars so the hook cannot touch the host repo.

    Autonomous sessions often export GIT_DIR / GIT_COMMITTER_SESSION_ID.
    Tests that need a session id pass it back explicitly. Session-identity
    keys are dropped unless the caller sets them.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for key in (*SCRUBBED, "AGENT_SESSION_TRAILER"):
        env.pop(key, None)
    env.update(extra)
    return env


def _run_hook(msg_file: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(HOOK), str(msg_file)],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )


def test_hook_is_executable() -> None:
    assert HOOK.is_file()
    mode = HOOK.stat().st_mode
    assert mode & stat.S_IXUSR


def test_adds_trailer_when_session_id_present(tmp_path: Path) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("feat: add widget\n")

    result = _run_hook(msg, _clean_env(GIT_COMMITTER_SESSION_ID="f05eabcd"))

    assert result.returncode == 0, result.stderr
    body = msg.read_text()
    assert "feat: add widget" in body
    assert "Git-Session-Id: f05eabcd" in body


def test_agent_session_id_is_used_when_git_env_missing(tmp_path: Path) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("feat: add widget\n")

    result = _run_hook(msg, _clean_env(AGENT_SESSION_ID="agent42"))

    assert result.returncode == 0, result.stderr
    assert "Git-Session-Id: agent42" in msg.read_text()


def test_bob_session_id_remains_a_compatibility_fallback(tmp_path: Path) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("feat: add widget\n")

    result = _run_hook(msg, _clean_env(BOB_SESSION_ID="fallback42"))

    assert result.returncode == 0, result.stderr
    assert "Git-Session-Id: fallback42" in msg.read_text()


def test_preserves_existing_trailer(tmp_path: Path) -> None:
    original = "feat: add widget\n\nGit-Session-Id: already-there\n"
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(original)

    result = _run_hook(msg, _clean_env(GIT_COMMITTER_SESSION_ID="should-not-win"))

    assert result.returncode == 0, result.stderr
    assert msg.read_text() == original


def test_preserves_plural_trailers_without_claiming_pusher(tmp_path: Path) -> None:
    original = "sync: source sessions\n\nGit-Session-Ids: first, second\n"
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(original)

    result = _run_hook(msg, _clean_env(GIT_COMMITTER_SESSION_ID="pusher"))

    assert result.returncode == 0, result.stderr
    assert msg.read_text() == original


def test_opt_out_env_skips_even_when_session_id_is_set(tmp_path: Path) -> None:
    original = "feat: add widget\n"
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(original)

    result = _run_hook(
        msg,
        _clean_env(
            GIT_COMMITTER_SESSION_ID="f05eabcd",
            AGENT_SESSION_TRAILER="0",
        ),
    )

    assert result.returncode == 0, result.stderr
    assert msg.read_text() == original


def test_missing_message_file_is_a_noop() -> None:
    result = subprocess.run(
        [str(HOOK), "/nonexistent/COMMIT_EDITMSG"],
        capture_output=True,
        text=True,
        timeout=10,
        env=_clean_env(),
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    not Path("/proc/self/cgroup").is_file(),
    reason="real ancestor recovery requires Linux procfs cgroup data",
)
def test_hook_recovers_identity_from_parent_after_env_is_scrubbed(
    tmp_path: Path,
) -> None:
    message = tmp_path / "message"
    message.write_text("fix: parent identity\n")
    env = _clean_env(GIT_COMMITTER_SESSION_ID="parent42", AGENT_SESSION_ID="parent42")
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, subprocess, sys; "
            "env = {k: v for k, v in os.environ.items() if k not in "
            "sys.argv[3].split(',')}; "
            "subprocess.run([sys.argv[1], sys.argv[2]], env=env, check=True)",
            str(HOOK),
            str(message),
            ",".join(SCRUBBED),
        ],
        env=env,
        check=True,
    )
    assert "Git-Session-Id: parent42" in message.read_text()


def _process(
    proc: Path,
    pid: int,
    parent: int,
    env: str = "",
    cgroup: str = "0::/user.slice/agent-autonomous.service\n",
) -> None:
    directory = proc / str(pid)
    directory.mkdir(parents=True)
    (directory / "stat").write_text(f"{pid} (a command (with) spaces) S {parent} 0 0\n")
    (directory / "cgroup").write_text(cgroup)
    (directory / "environ").write_text(env)


def test_unknown_unit_does_not_become_session_identity(tmp_path: Path) -> None:
    _process(tmp_path, 20, 1)
    assert resolve_session_id({}, proc_root=tmp_path, pid=20) is None


def test_recovery_stops_at_cgroup_boundary(tmp_path: Path) -> None:
    _process(tmp_path, 20, 10)
    _process(tmp_path, 10, 1, "AGENT_SESSION_ID=unrelated\0", "0::/other.service\n")
    assert resolve_session_id({}, proc_root=tmp_path, pid=20) is None


def test_nearest_ancestor_wins_over_outer_session(tmp_path: Path) -> None:
    _process(tmp_path, 30, 20)
    _process(tmp_path, 20, 10, "AGENT_SESSION_ID=inner\0")
    _process(tmp_path, 10, 1, "AGENT_SESSION_ID=outer\0")
    assert resolve_session_id({}, proc_root=tmp_path, pid=30) == "inner"
    assert (
        resolve_session_id(
            {"AGENT_SESSION_ID": "explicit"},
            proc_root=tmp_path,
            pid=30,
        )
        == "explicit"
    )


def test_harness_state_maps_exact_session_id(tmp_path: Path) -> None:
    (tmp_path / "native-uuid.json").write_text('{"agent_session_id": "mapped42"}')
    assert (
        resolve_session_id(
            {"CC_SESSION_ID": "native-uuid"},
            state_dir=tmp_path,
            proc_root=tmp_path,
        )
        == "mapped42"
    )
    # Unmapped: the harness-native id itself is the trailer.
    assert (
        resolve_session_id(
            {"CC_SESSION_ID": "other-uuid"},
            state_dir=tmp_path,
            proc_root=tmp_path,
        )
        == "other-uuid"
    )


def test_harness_state_reads_bob_session_id_compat_field(tmp_path: Path) -> None:
    (tmp_path / "native-uuid.json").write_text('{"bob_session_id": "mapped-bob"}')
    assert (
        resolve_session_id(
            {"CC_SESSION_ID": "native-uuid"},
            state_dir=tmp_path,
            proc_root=tmp_path,
        )
        == "mapped-bob"
    )


def test_invalid_identity_and_broken_proc_are_unknown(tmp_path: Path) -> None:
    assert (
        resolve_session_id(
            {"AGENT_SESSION_ID": "a\nForged: trailer"},
            proc_root=tmp_path,
        )
        is None
    )
    _process(tmp_path, 20, 1)
    (tmp_path / "20/stat").write_text("malformed")
    assert resolve_session_id({}, proc_root=tmp_path, pid=20) is None


def _parsed_trailers(msg_file: Path) -> str:
    return subprocess.run(
        ["git", "interpret-trailers", "--parse", str(msg_file)],
        capture_output=True,
        text=True,
        timeout=10,
        env=_clean_env(),
        check=True,
    ).stdout


def test_merge_message_without_trailing_newline_gets_parseable_trailer(
    tmp_path: Path,
) -> None:
    """`git merge --no-edit` writes the message with no trailing newline.

    Without the fix the trailer lands on the subject's paragraph and git does
    not parse it, so session-lineage joins silently miss merge commits.
    """
    msg = tmp_path / "MERGE_MSG"
    msg.write_text("Merge commit 'd7426755' into alice/branch")

    result = _run_hook(msg, _clean_env(GIT_COMMITTER_SESSION_ID="f05eabcd"))

    assert result.returncode == 0, result.stderr
    assert msg.read_text().startswith("Merge commit 'd7426755' into alice/branch\n\n")
    assert _parsed_trailers(msg).strip() == "Git-Session-Id: f05eabcd"


def test_trailer_is_parseable_for_normal_commit(tmp_path: Path) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("feat: add widget\n")

    result = _run_hook(msg, _clean_env(GIT_COMMITTER_SESSION_ID="f05eabcd"))

    assert result.returncode == 0, result.stderr
    assert _parsed_trailers(msg).strip() == "Git-Session-Id: f05eabcd"


def test_non_utf8_trailer_does_not_block_or_corrupt_message(tmp_path: Path) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    original = b"feat: encoding\n\nSigned-off-by: Ren\xe9 <rene@example.com>\n"
    msg.write_bytes(original)
    result = _run_hook(msg, _clean_env(GIT_COMMITTER_SESSION_ID="encoding42"))
    assert result.returncode == 0, result.stderr
    assert b"Signed-off-by: Ren\xe9 <rene@example.com>" in msg.read_bytes()
    assert b"Git-Session-Id: encoding42" in msg.read_bytes()


def test_parent_mapping_uses_parents_tmpdir(tmp_path: Path) -> None:
    state = tmp_path / "parent-tmp/agent-provenance-state"
    state.mkdir(parents=True)
    (state / "native42.json").write_text('{"agent_session_id": "parent-mapped42"}')
    proc = tmp_path / "proc"
    _process(proc, 30, 20)
    _process(proc, 20, 1, f"CC_SESSION_ID=native42\0TMPDIR={state.parent}\0")
    assert resolve_session_id({}, proc_root=proc, pid=30) == "parent-mapped42"


def test_clean_test_env_does_not_inherit_opt_out(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SESSION_TRAILER", "0")
    inherited = "AGENT_SESSION_TRAILER" in _clean_env()
    assert not inherited


@pytest.mark.parametrize("same_cgroup", [False, True])
def test_pid_one_can_own_the_session_only_in_same_cgroup(
    tmp_path: Path, same_cgroup: bool
) -> None:
    _process(tmp_path, 30, 20)
    _process(tmp_path, 20, 1)
    _process(
        tmp_path,
        1,
        0,
        "AGENT_SESSION_ID=container42\0",
        "0::/user.slice/agent-autonomous.service\n"
        if same_cgroup
        else "0::/other.service\n",
    )
    assert resolve_session_id({}, proc_root=tmp_path, pid=30) == (
        "container42" if same_cgroup else None
    )


def _run_hook_with_source(
    msg_file: Path, source: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(HOOK), str(msg_file), source],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )


@pytest.mark.parametrize("body_prefix", ["Re-pins onto", "Re-pins: onto"])
def test_hash_body_line_from_dash_m_is_not_treated_as_comment(
    tmp_path: Path, body_prefix: str
) -> None:
    """`git commit -m` body ending in '#2077 ...' must keep the trailer last.

    Regression: interpret-trailers read the '#' line as a comment and spliced
    the trailer above it, into the middle of the body.
    """
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(f"feat: x\n\n{body_prefix} the still-open\n#2077 branch.\n")
    # git exports GIT_EDITOR=: to the hook when no editor will run.
    env = _clean_env(GIT_COMMITTER_SESSION_ID="s1", GIT_EDITOR=":")

    result = _run_hook_with_source(msg, "message", env)

    assert result.returncode == 0, result.stderr
    assert msg.read_text() == (
        f"feat: x\n\n{body_prefix} the still-open\n#2077 branch.\n\nGit-Session-Id: s1\n"
    )


def test_editor_template_comments_still_stripped_cleanly(tmp_path: Path) -> None:
    """-m -e: template '#' lines precede the trailer; strip leaves it last."""
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(
        "feat: x\n\n# Please enter the commit message.\n# Lines starting with '#'\n"
    )
    env = _clean_env(GIT_COMMITTER_SESSION_ID="s2")

    result = _run_hook_with_source(msg, "message", env)
    assert result.returncode == 0, result.stderr
    stripped = subprocess.run(
        ["git", "stripspace", "--strip-comments"],
        input=msg.read_text(),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout

    assert stripped == "feat: x\n\nGit-Session-Id: s2\n"


def test_existing_trailer_above_editor_comments_is_preserved(
    tmp_path: Path,
) -> None:
    """-m ... -e with an existing trailer: don't append a second, split trailer."""
    msg = tmp_path / "COMMIT_EDITMSG"
    original = (
        "feat: x\n\nGit-Session-Ids: first, second\n\n"
        "# Please enter the commit message.\n"
    )
    msg.write_text(original)
    env = _clean_env(GIT_COMMITTER_SESSION_ID="s9")

    result = _run_hook_with_source(msg, "message", env)

    assert result.returncode == 0, result.stderr
    assert msg.read_text() == original


def test_template_source_keeps_trailer_above_comments(tmp_path: Path) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("feat: x\n\n# Please enter the commit message.\n")
    env = _clean_env(GIT_COMMITTER_SESSION_ID="s3")

    result = _run_hook_with_source(msg, "template", env)

    assert result.returncode == 0, result.stderr
    assert msg.read_text().index("Git-Session-Id: s3") < msg.read_text().index(
        "# Please"
    )
    assert "Git-Session-Id: s3" in _parsed_trailers(msg)


def test_scissors_keeps_trailer_above_diff(tmp_path: Path) -> None:
    """-m -v: the trailer must stay above the scissors line or it is cut."""
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(
        "feat: x\n\n"
        "# ------------------------ >8 ------------------------\n"
        "diff --git a/f b/f\n"
    )
    env = _clean_env(GIT_COMMITTER_SESSION_ID="s4")

    result = _run_hook_with_source(msg, "message", env)

    body = msg.read_text()
    assert result.returncode == 0, result.stderr
    assert body.index("Git-Session-Id: s4") < body.index(">8")


def _real_commit(tmp_path: Path, *args: str, editor: str = "true") -> str:
    repo = tmp_path / "repo"
    env = _clean_env(
        GIT_COMMITTER_SESSION_ID="s10",
        GIT_EDITOR=editor,
        GIT_AUTHOR_NAME="T",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="T",
        GIT_COMMITTER_EMAIL="t@example.com",
        HOME=str(tmp_path),
        GIT_CONFIG_NOSYSTEM="1",
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    # Only prepare-commit-msg matters here; other dotfiles hooks are exercised
    # elsewhere and may need a configured workspace.
    hooks = repo / ".git/hooks-only"
    hooks.mkdir()
    (hooks / "prepare-commit-msg").symlink_to(HOOK)
    subprocess.run(
        ["git", "-C", str(repo), "config", "core.hooksPath", str(hooks)],
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--allow-empty", *args],
        check=True,
        env=env,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%(trailers:only,unfold)"],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    ).stdout


@pytest.mark.parametrize("editor", ["true", ":"])
@pytest.mark.parametrize("edit", [False, True])
def test_signoff_and_session_trailer_share_one_block(
    tmp_path: Path, edit: bool, editor: str
) -> None:
    """`git commit -s -m x -e` must keep Signed-off-by in the parsed trailers.

    Regression (#2346 item 10): with the comment-char override applied under
    -e, git's '#' editor block became the last paragraph, so the session
    trailer landed in a new paragraph after cleanup and Signed-off-by dropped
    out of the trailer block.
    """
    trailers = _real_commit(
        tmp_path, "-s", "-m", "feat: x", *(["-e"] if edit else []), editor=editor
    )
    assert "Signed-off-by: T <t@example.com>" in trailers
    assert "Git-Session-Id: s10" in trailers


def test_literal_hash_paragraph_stays_before_session_trailer(tmp_path: Path) -> None:
    trailers = _real_commit(
        tmp_path,
        "-m",
        "feat: x\n\nSigned-off-by: T <t@example.com>\n\n#2077 follow-up",
    )
    assert "Git-Session-Id: s10" in trailers


def test_editor_runs_unless_git_exports_noop_editor() -> None:
    ns = runpy.run_path(str(HOOK))
    assert ns["editor_will_run"]({}) is True
    assert ns["editor_will_run"]({"GIT_EDITOR": "vim"}) is True
    assert ns["editor_will_run"]({"GIT_EDITOR": ":"}) is False


def test_unmapped_harness_ids_fall_back_to_native_id(tmp_path: Path) -> None:
    """Interactive sessions have no launcher mapping; the native id still names them."""
    for key in ("CLAUDE_CODE_SESSION_ID", "CC_SESSION_ID", "CODEX_THREAD_ID"):
        assert (
            resolve_session_id(
                {key: "native-1"}, state_dir=tmp_path, proc_root=tmp_path
            )
            == "native-1"
        )
    assert (
        resolve_session_id(
            {"CODEX_THREAD_ID": "a\nForged: trailer"},
            state_dir=tmp_path,
            proc_root=tmp_path,
        )
        is None
    )


def test_ancestor_mapped_identity_beats_own_native_id(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    _process(tmp_path, 20, 10)
    _process(tmp_path, 10, 1, "AGENT_SESSION_ID=launcher42\0")
    assert (
        resolve_session_id(
            {"CLAUDE_CODE_SESSION_ID": "native-1"},
            state_dir=state,
            proc_root=tmp_path,
            pid=20,
        )
        == "launcher42"
    )


def test_own_native_id_beats_ancestor_native_id(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    _process(tmp_path, 20, 10)
    _process(tmp_path, 10, 1, "CODEX_THREAD_ID=outer\0")
    env = {"CLAUDE_CODE_SESSION_ID": "inner"}
    assert (
        resolve_session_id(env, state_dir=state, proc_root=tmp_path, pid=20) == "inner"
    )
    # A scrubbed child recovers the nearest ancestor's native id.
    assert (
        resolve_session_id({}, state_dir=state, proc_root=tmp_path, pid=20) == "outer"
    )


def test_conflicting_native_ids_give_no_trailer(tmp_path: Path) -> None:
    """A Codex worker inside a Claude Code shell must not get the outer UUID."""
    nested = {"CLAUDE_CODE_SESSION_ID": "outer-cc", "CODEX_THREAD_ID": "inner-codex"}
    assert resolve_session_id(nested, state_dir=tmp_path, proc_root=tmp_path) is None
    nested_cc = {"CC_SESSION_ID": "launcher-cc", "CLAUDE_CODE_SESSION_ID": "inner-cc"}
    assert resolve_session_id(nested_cc, state_dir=tmp_path, proc_root=tmp_path) is None
    same = {"CC_SESSION_ID": "cc-1", "CLAUDE_CODE_SESSION_ID": "cc-1"}
    assert resolve_session_id(same, state_dir=tmp_path, proc_root=tmp_path) == "cc-1"
    # The conflict is final: an outer ancestor's single id must not win
    # (codex's own initial environ carries only the outer Claude Code id).
    state = tmp_path / "state"
    state.mkdir()
    _process(tmp_path, 30, 20)
    _process(
        tmp_path, 20, 10, "CLAUDE_CODE_SESSION_ID=outer-cc\0CODEX_THREAD_ID=inner\0"
    )
    _process(tmp_path, 10, 1, "CLAUDE_CODE_SESSION_ID=outer-cc\0")
    assert (
        resolve_session_id(nested, state_dir=state, proc_root=tmp_path, pid=30) is None
    )
    assert resolve_session_id({}, state_dir=state, proc_root=tmp_path, pid=30) is None
    # One mapped agent id covers workers that session spawned (unchanged).
    (tmp_path / "outer-cc.json").write_text('{"agent_session_id": "mapped42"}')
    assert (
        resolve_session_id(nested, state_dir=tmp_path, proc_root=tmp_path) == "mapped42"
    )
    # Two different mapped ids: no guess, and no outer ancestor either.
    (tmp_path / "inner-codex.json").write_text('{"agent_session_id": "codex7"}')
    assert resolve_session_id(nested, state_dir=tmp_path, proc_root=tmp_path) is None
    (state / "outer-cc.json").write_text('{"agent_session_id": "mapped42"}')
    (state / "inner.json").write_text('{"agent_session_id": "codex7"}')
    assert resolve_session_id({}, state_dir=state, proc_root=tmp_path, pid=30) is None


def test_hook_writes_native_id_for_unmapped_interactive_session(tmp_path: Path) -> None:
    # The real hook also walks this process's same-cgroup ancestors, where an
    # agent session's explicit or mapped id outranks the native id by design
    # (test_ancestor_mapped_identity_beats_own_native_id).
    hook = runpy.run_path(str(HOOK))
    env_now = dict(os.environ)
    try:
        mapped = (
            hook["identity_from_env"](env_now, hook["_default_state_dirs"](env_now))
            or (hook["_from_ancestors"](Path("/proc"), None, None)[0])
        )
    except hook["Ambiguous"]:
        # e.g. a Codex worker inside a mapped Claude Code session: still mapped.
        mapped = True
    if mapped:
        pytest.skip(
            "running inside a mapped agent session; unit tests cover precedence"
        )
    message = tmp_path / "message"
    message.write_text("fix: interactive\n")
    env = _clean_env(
        CLAUDE_CODE_SESSION_ID="0f2c9a1e-1111-4222-8333-944455556666",
        TMPDIR=str(tmp_path),
    )
    result = _run_hook(message, env)
    assert result.returncode == 0, result.stderr
    assert message.read_text().endswith(
        "\n\nGit-Session-Id: 0f2c9a1e-1111-4222-8333-944455556666\n"
    )
