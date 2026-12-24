"""Regression: a push that never returns must not hold ``.git/commit.lock`` forever.

``git-safe-push-master`` bounded its flock *wait* but imposed no bound on
``git push`` itself. A push that loses its TCP connection mid-transfer sleeps on
a peer that will never answer while still holding fd 9 on ``.git/commit.lock``,
so every cooperating ``git-safe-commit`` in the workspace blocks behind a single
dead network call (observed 2026-11-05: three sessions contended from ~02:15
with zero progress; the holder was a ``git push`` at 8m10s, state ``Sl``, with no
socket).

These tests use a ``git`` shim on PATH that hangs only on ``push`` and delegates
everything else to the real binary, so the wrapper runs its real logic against a
real repository while the transfer never completes.
"""

import os
import pty
import select
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "git" / "git-safe-push-master"
)

TIMEOUT_BIN = shutil.which("timeout") or shutil.which("gtimeout")
# Resolved once, before the fixture prepends its hanging shim to PATH.
REAL_GIT = shutil.which("git") or "git"

pytestmark = pytest.mark.skipif(
    TIMEOUT_BIN is None, reason="no timeout/gtimeout binary to enforce the bound"
)


def _git(cwd: Path, *args: str, env: dict[str, str]) -> str:
    completed = subprocess.run(
        [REAL_GIT, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return str(completed.stdout)


def _base_env(tmp_path: Path) -> dict[str, str]:
    # Never mutate os.environ: sibling tests and the parent agent share it.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    home = tmp_path / "home"
    home.mkdir()
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / "config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="file",
        GIT_SAFE_PUSH_LOCK_TIMEOUT="10",
        GIT_SAFE_PUSH_RETRY_SLEEP="0",
        # The clone's refs/remotes/origin/HEAD may be absent in a fixture; the
        # trunk derivation is covered by test_git_safe_push_trunk.py.
        GIT_SAFE_TRUNK="main",
    )
    config = {
        "user.name": "Push Timeout Test",
        "user.email": "test@example.invalid",
        "core.hooksPath": os.devnull,
        "commit.gpgsign": "false",
        "tag.gpgsign": "false",
        "protocol.allow": "never",
        "protocol.file.allow": "always",
    }
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for i, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


@pytest.fixture
def repo(tmp_path: Path):
    """Bare ``main`` remote + a clone whose commit is not yet published."""
    env = _base_env(tmp_path)

    remote = tmp_path / "remote.git"
    local = tmp_path / "local"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote), env=env)
    _git(tmp_path, "clone", str(remote), str(local), env=env)
    (local / "base.txt").write_text("base\n")
    _git(local, "add", "-A", env=env)
    _git(local, "commit", "-m", "base", env=env)
    _git(local, "push", "-u", "origin", "main", env=env)
    # A second, unpublished local commit so the wrapper has something to publish.
    (local / "local.txt").write_text("local\n")
    _git(local, "add", "-A", env=env)
    _git(local, "commit", "-m", "local work", env=env)

    # PATH shim: hang on `push`, delegate everything else to the real git.
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    push_log = tmp_path / "push-invocations.log"
    shim = shim_dir / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "push" ]; then\n'
        '    echo "push" >> "$TEST_PUSH_LOG"\n'
        "    exec sleep 60\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)

    env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
    env["TEST_PUSH_LOG"] = str(push_log)
    env["GIT_SAFE_PUSH_TIMEOUT"] = "2"
    return {
        "env": env,
        "local": local,
        "remote": remote,
        "push_log": push_log,
    }


def _run(repo, **overrides) -> subprocess.CompletedProcess[str]:
    env = dict(repo["env"])
    env.update(overrides)
    return subprocess.run(
        [str(SCRIPT)],
        cwd=repo["local"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _assert_locks_free(repo) -> None:
    for name in ("push.lock", "commit.lock"):
        taken = subprocess.run(
            ["flock", "--nonblock", str(repo["local"] / ".git" / name), "true"],
            capture_output=True,
            timeout=30,
        )
        assert taken.returncode == 0, f"{name} still held after the wrapper exited"


def test_hung_push_times_out_and_reports_no_progress(repo):
    local_head = _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]).strip()
    remote_head = _git(repo["remote"], "rev-parse", "main", env=repo["env"]).strip()

    result = _run(repo)

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode != 0, diagnostic
    assert "exceeded 2s" in result.stderr, diagnostic
    assert "Local commits are preserved" in result.stderr, diagnostic
    assert "Remote publication status is unknown" in result.stderr, diagnostic
    assert "was not advanced" not in result.stderr, diagnostic
    # This shim never publishes; a real timed-out push may have published already.
    assert (
        _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]).strip() == local_head
    )
    assert (
        _git(repo["remote"], "rev-parse", "main", env=repo["env"]).strip()
        == remote_head
    )


def test_hung_push_is_not_retried_as_a_remote_race(repo):
    """One dead push must not become three dead pushes (fast-forward + squash)."""
    result = _run(repo)

    assert result.returncode != 0
    invocations = repo["push_log"].read_text().split().count("push")
    assert invocations == 1, f"push ran {invocations} times:\n{result.stderr}"
    assert "remote advanced during" not in result.stderr
    assert "did not advance\n" not in result.stderr


def test_hung_squash_path_push_exits_without_squash_retry_loop(repo):
    """A divergent remote routes through the squash path; the bound still holds."""
    upstream = repo["local"].parent / "upstream"
    _git(
        repo["local"].parent,
        "clone",
        str(repo["remote"]),
        str(upstream),
        env=repo["env"],
    )
    (upstream / "remote.txt").write_text("remote\n")
    _git(upstream, "add", "-A", env=repo["env"])
    _git(upstream, "commit", "-m", "remote work", env=repo["env"])
    _git(upstream, "push", "origin", "main", env=repo["env"])

    result = _run(repo)

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode != 0, diagnostic
    assert "exceeded 2s" in result.stderr, diagnostic
    assert repo["push_log"].read_text().split().count("push") == 1, diagnostic
    assert (
        _git(repo["remote"], "rev-parse", "main", env=repo["env"]).strip()
        == _git(upstream, "rev-parse", "HEAD", env=repo["env"]).strip()
    )


def test_zero_disables_the_bound(repo):
    """GIT_SAFE_PUSH_TIMEOUT=0 must not wrap the push at all."""
    env = dict(repo["env"])
    env["GIT_SAFE_PUSH_TIMEOUT"] = "0"
    # Fail observably if either timeout executable is invoked, even with duration 0.
    shim_dir = Path(env["PATH"].split(os.pathsep)[0])
    for name in ("timeout", "gtimeout"):
        timeout_shim = shim_dir / name
        timeout_shim.write_text("#!/bin/sh\necho unexpected-timeout >&2\nexit 99\n")
        timeout_shim.chmod(0o755)
    shim = Path(env["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "push" ]; then\n'
        '    echo "push" >> "$TEST_PUSH_LOG"\n'
        "    exit 0\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)

    result = subprocess.run(
        [str(SCRIPT)],
        cwd=repo["local"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert "no progress within" not in result.stderr, diagnostic


@pytest.mark.parametrize("redirect_stdio", [False, True])
def test_interactive_push_can_read_controlling_terminal(repo, redirect_stdio):
    """The timeout must not move an interactive credential prompt off the TTY."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "push" ]; then\n'
        "    echo credential-prompt >/dev/tty\n"
        "    IFS= read -r answer </dev/tty || exit 98\n"
        '    [ "$answer" = "synthetic-response" ] || exit 99\n'
        "    exit 0\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(repo["local"])
        if redirect_stdio:
            # A real interactive shell keeps its terminal open while the child
            # redirects stdio. Retain a slave descriptor to model that shell;
            # otherwise closing 0/1/2 hangs up this synthetic terminal entirely.
            terminal_fd = os.dup(0)
            os.set_inheritable(terminal_fd, True)
            null_fd = os.open(os.devnull, os.O_RDWR)
            for target in (0, 1, 2):
                os.dup2(null_fd, target)
            if null_fd > 2:
                os.close(null_fd)
        os.execve(str(SCRIPT), [str(SCRIPT)], repo["env"])
    output = b""
    status = None
    try:
        deadline = time.monotonic() + 12
        answered = False
        terminal_closed = False
        ready: list[int]
        while time.monotonic() < deadline:
            if terminal_closed:
                time.sleep(0.01)
                ready = []
            else:
                ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                    output += chunk
                    terminal_closed = not chunk
                except OSError:
                    # EIO/EOF can precede the child becoming waitable. Continue
                    # bounded waitpid polling instead of assuming it exited.
                    terminal_closed = True
                if b"credential-prompt" in output and not answered:
                    os.write(fd, b"synthetic-response\n")
                    answered = True
            done, status_now = os.waitpid(pid, os.WNOHANG)
            if done:
                status = status_now
                break
        if status is None:
            done, status_now = os.waitpid(pid, os.WNOHANG)
            if done:
                status = status_now
        assert status is not None, output.decode(errors="replace")
        assert os.waitstatus_to_exitcode(status) == 0, output.decode(errors="replace")
    finally:
        os.close(fd)
        if status is None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def test_term_resistant_push_is_killed_and_releases_lock(repo):
    """Even a push ignoring TERM cannot keep the wrapper or flock alive."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    pid_file = repo["local"].parent / "push.pid"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "push" ]; then\n'
        "    trap '' TERM\n"
        f'    echo $$ > "{pid_file}"\n'
        "    exec sleep 60\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    proc = subprocess.Popen(
        [str(SCRIPT)],
        cwd=repo["local"],
        env=repo["env"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        try:
            rc = proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            pytest.fail("TERM-resistant push exceeded timeout plus kill grace")
        assert rc == 2
        _assert_locks_free(repo)
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.mark.parametrize("command", ["fetch", "push"])
def test_network_children_do_not_inherit_lock_fds(repo, command):
    """A hook/transport must not retain the parent's flocks if it outlives Git."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    leak = repo["local"].parent / "leaked"
    shim.write_text(
        "#!/bin/bash\n"
        f'if [ "${{1:-}}" = "{command}" ]; then\n'
        "    if { true >&8; } 2>/dev/null || { true >&9; } 2>/dev/null; then\n"
        f'        touch "{leak}"\n'
        "    fi\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30")
    assert result.returncode == 0, result.stderr
    assert not leak.exists(), f"git {command} inherited a lock fd"


def test_timeout_after_publication_reports_uncertainty(repo):
    """A lost acknowledgement does not roll back a completed remote update."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "push" ]; then\n'
        f'    "{REAL_GIT}" "$@" || exit $?\n'
        "    exec sleep 60\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    result = _run(repo)
    assert result.returncode == 2, result.stderr
    assert "Remote publication status is unknown" in result.stderr
    assert "nothing was published" not in result.stderr
    assert "was not advanced" not in result.stderr
    assert _git(repo["remote"], "rev-parse", "main", env=repo["env"]) == _git(
        repo["local"], "rev-parse", "HEAD", env=repo["env"]
    )


@pytest.mark.parametrize("value", ["-1", "abc", "1.5"])
def test_invalid_timeout_is_rejected(repo, value):
    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT=value)

    assert result.returncode == 2
    assert "GIT_SAFE_PUSH_TIMEOUT must be a non-negative integer" in result.stderr
    assert not repo["push_log"].exists()


def _hang_on_fetch_shim(repo) -> Path:
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "fetch" ]; then\n'
        '    echo "fetch" >> "$TEST_PUSH_LOG"\n'
        "    exec sleep 60\n"
        "fi\n"
        'if [ "${1:-}" = "push" ]; then\n'
        '    echo "push" >> "$TEST_PUSH_LOG"\n'
        "    exit 0\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)
    return shim


def test_hung_fetch_under_lock_times_out_before_any_push(repo):
    """The fetch runs while the push lock is held; a dead one must not freeze it."""
    _hang_on_fetch_shim(repo)
    local_head = _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]).strip()

    started = time.monotonic()
    result = _run(repo, GIT_SAFE_FETCH_TIMEOUT="2")
    elapsed = time.monotonic() - started

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 2, diagnostic
    assert (
        "git fetch origin main made no progress within 2s" in result.stderr
    ), diagnostic
    assert "local main and the working tree are unchanged" in result.stderr, diagnostic
    assert "timed out waiting for" not in result.stderr, diagnostic
    assert "git fetch origin main failed" not in result.stderr, diagnostic
    assert elapsed < 30, diagnostic
    invocations = repo["push_log"].read_text().split()
    assert invocations == ["fetch"], f"no push may follow a dead fetch: {invocations}"
    assert (
        _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]).strip() == local_head
    )


def test_hung_fetch_releases_the_locks(repo):
    """After the abort a cooperating process can take either lock immediately."""
    _hang_on_fetch_shim(repo)
    result = _run(repo, GIT_SAFE_FETCH_TIMEOUT="2")
    assert result.returncode == 2, result.stderr

    _assert_locks_free(repo)


def test_fetch_that_loses_the_tracking_ref_lock_is_retried_once(repo):
    """An unlocked fetch can race a dry-run or git-safe-pull on origin/main."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "fetch" ]; then\n'
        '    echo "fetch" >> "$TEST_PUSH_LOG"\n'
        '    if [ "$(grep -c fetch "$TEST_PUSH_LOG")" -eq 1 ]; then\n'
        '        echo "fatal: cannot lock ref" >&2\n'
        "        exit 1\n"
        "    fi\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)

    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30", GIT_SAFE_FETCH_RETRY_DELAY="0")

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert repo["push_log"].read_text().split().count("fetch") == 2, diagnostic
    assert _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]) == _git(
        repo["remote"], "rev-parse", "main", env=repo["env"]
    )


def test_checkout_leaving_trunk_during_the_unlocked_fetch_is_not_published(repo):
    """The branch is rechecked under the commit lock, before HEAD is read."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "fetch" ]; then\n'
        f'    "{REAL_GIT}" checkout -q -b feature\n'
        "fi\n"
        'if [ "${1:-}" = "push" ]; then\n'
        '    echo "push" >> "$TEST_PUSH_LOG"\n'
        "    exit 0\n"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)

    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30")

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 2, diagnostic
    assert "checkout left 'main' before the push" in result.stderr, diagnostic
    assert not repo["push_log"].exists() or "push" not in repo["push_log"].read_text()


def test_fetch_bound_defaults_to_push_bound(repo):
    """With no dedicated knob, GIT_SAFE_PUSH_TIMEOUT also bounds the fetch."""
    _hang_on_fetch_shim(repo)
    result = _run(repo)  # GIT_SAFE_PUSH_TIMEOUT=2 from the fixture
    assert result.returncode == 2, result.stderr
    assert "made no progress within 2s" in result.stderr, result.stderr


def test_invalid_fetch_timeout_is_rejected(repo):
    result = _run(repo, GIT_SAFE_FETCH_TIMEOUT="soon")
    assert result.returncode == 2
    assert "GIT_SAFE_FETCH_TIMEOUT must be a non-negative integer" in result.stderr
    assert repo["push_log"].exists() is False


def _push_shim(repo, body: str) -> None:
    """Replace the hanging shim: run BODY on push, then delegate to the real git."""
    shim = Path(repo["env"]["PATH"].split(os.pathsep)[0]) / "git"
    shim.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-}" = "push" ]; then\n'
        '    echo "push" >> "$TEST_PUSH_LOG"\n'
        f"{body}"
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)


# What git-safe-commit does while a push is in flight: take the lock, commit.
COMMIT_DURING_PUSH = (
    f'    flock --nonblock .git/commit.lock "{REAL_GIT}" commit -q --allow-empty '
    "-m 'during push' || exit 97\n"
)


def test_commits_can_land_during_a_fast_forward_push(repo):
    """The push publishes the commit it read; a commit made meanwhile stays local."""
    before = _git(repo["local"], "rev-parse", "HEAD", env=repo["env"])
    _push_shim(repo, COMMIT_DURING_PUSH)

    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30")

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert _git(repo["remote"], "rev-parse", "main", env=repo["env"]) == before
    assert _git(repo["local"], "rev-parse", "HEAD^", env=repo["env"]) == before
    assert "1 newer local commit(s) landed during the push" in result.stdout, diagnostic


def test_fast_forward_push_publishes_the_commit_it_read_not_the_rewritten_tip(repo):
    """Only the commit read under the lock goes out, never what the branch becomes.

    Pins that the push names the SHA read under commit.lock (the remote ends at
    `before`), so a commit the branch holds only transiently, such as the one
    git-safe-commit reverts inside its own lock hold, cannot be published by a
    push that resolved the branch name later.
    """
    before = _git(repo["local"], "rev-parse", "HEAD", env=repo["env"])
    _push_shim(
        repo,
        f'    flock --nonblock .git/commit.lock "{REAL_GIT}" commit -q --amend '
        "-m 'rewritten during push' || exit 97\n",
    )

    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30")

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert _git(repo["remote"], "rev-parse", "main", env=repo["env"]) == before
    assert _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]) != before
    assert "no longer contains the published commit" in result.stderr, diagnostic


def test_checking_out_another_branch_during_a_fast_forward_push_is_not_reported(repo):
    """The post-push report follows the trunk ref, not whatever HEAD is by then."""
    before = _git(repo["local"], "rev-parse", "HEAD", env=repo["env"])
    _push_shim(
        repo,
        f'    flock --nonblock .git/commit.lock "{REAL_GIT}" checkout -q --orphan other || exit 97\n'
        f'    flock --nonblock .git/commit.lock "{REAL_GIT}" commit -q --allow-empty '
        "-m 'unrelated' || exit 97\n",
    )

    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30")

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert _git(repo["remote"], "rev-parse", "main", env=repo["env"]) == before
    assert "newer local commit" not in result.stdout, diagnostic
    assert "no longer contains" not in result.stderr, diagnostic


def test_pre_push_hook_sees_the_commit_and_the_trunk_ref_on_the_fast_path(repo):
    """Hooks key on remote_ref and local_sha; local_ref is a SHA, not a branch name."""
    hooks = repo["local"].parent / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text("#!/bin/bash\n" 'cat >> "$TEST_HOOK_LOG"\n')
    hook.chmod(0o755)
    env = dict(repo["env"])
    for key, value in list(env.items()):
        if value == os.devnull and key.startswith("GIT_CONFIG_VALUE_"):
            if env[key.replace("VALUE", "KEY")] == "core.hooksPath":
                env[key] = str(hooks)
    hook_log = repo["local"].parent / "hook.log"
    env["TEST_HOOK_LOG"] = str(hook_log)
    _push_shim(repo, "")
    before = _git(repo["local"], "rev-parse", "HEAD", env=env).strip()

    result = subprocess.run(
        [str(SCRIPT)],
        cwd=repo["local"],
        env={**env, "GIT_SAFE_PUSH_TIMEOUT": "30"},
        capture_output=True,
        text=True,
        timeout=120,
    )

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    local_ref, local_sha, remote_ref, _remote_sha = hook_log.read_text().split()
    assert (local_ref, local_sha, remote_ref) == (before, before, "refs/heads/main")


def test_lost_race_publishes_commits_made_during_the_push(repo):
    """The fallback rereads trunk under the lock and keeps that lock to the end."""
    upstream = repo["local"].parent / "upstream"
    _git(upstream.parent, "clone", str(repo["remote"]), str(upstream), env=repo["env"])
    (upstream / "remote.txt").write_text("remote\n")
    _git(upstream, "add", "-A", env=repo["env"])
    _git(upstream, "commit", "-m", "remote work", env=repo["env"])
    _push_shim(
        repo,
        '    if [ "$(wc -l < "$TEST_PUSH_LOG")" -eq 1 ]; then\n'
        f'        "{REAL_GIT}" -C "{upstream}" push -q origin main || exit 96\n'
        "        echo during > during.txt\n"
        f'        "{REAL_GIT}" add during.txt\n'
        f"    {COMMIT_DURING_PUSH}"
        "    elif flock --nonblock .git/commit.lock true; then\n"
        "        exit 95\n"
        "    fi\n",
    )

    result = _run(repo, GIT_SAFE_PUSH_TIMEOUT="30")

    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert repo["push_log"].read_text().split().count("push") == 2, diagnostic
    files = _git(repo["remote"], "ls-tree", "--name-only", "main", env=repo["env"])
    assert {"local.txt", "remote.txt", "during.txt"} <= set(files.split()), diagnostic
    assert _git(repo["local"], "rev-parse", "HEAD", env=repo["env"]) == _git(
        repo["remote"], "rev-parse", "main", env=repo["env"]
    )
    assert not _git(repo["local"], "status", "--porcelain", env=repo["env"])


def test_concurrent_publishers_are_serialized(repo):
    """A second publisher waits on push.lock instead of racing the first."""
    _push_shim(repo, "    sleep 1\n")
    env = {**repo["env"], "GIT_SAFE_PUSH_TIMEOUT": "30"}
    procs = [
        subprocess.Popen(
            [str(SCRIPT)],
            cwd=repo["local"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(2)
    ]
    outputs = [proc.communicate(timeout=60)[0] for proc in procs]

    assert [proc.returncode for proc in procs] == [0, 0], outputs
    assert repo["push_log"].read_text().split().count("push") == 1, outputs
    assert any("Already in sync" in output for output in outputs), outputs
