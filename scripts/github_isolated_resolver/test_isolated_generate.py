"""Deny tests for the isolated generation step (dummy values only, no network, no model)."""

import os
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from isolated_generate import GenerationError  # noqa: E402
from patch_gate import PatchRefused, apply_patch, parse_patch  # noqa: E402
from sandbox_host import run_generation  # noqa: E402

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/bwrap").exists(), reason="needs bubblewrap"
)
PY = "/usr/bin/python3"


@pytest.fixture
def pristine(tmp_path):
    root = tmp_path / "pristine"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n")
    return root


def agent(code):
    return [PY, "-c", code]


def test_changed_patch_passes_gate_and_applies(pristine, tmp_path):
    res = run_generation(
        pristine,
        agent(
            "open('src/a.py','w').write('x = 2\\n'); open('src/b.py','w').write('y\\n')"
        ),
    )
    assert res.status == "changed"
    assert {c.path for c in parse_patch(res.patch)} == {"src/a.py", "src/b.py"}
    # publisher side: fresh trusted repo from the same base
    import subprocess

    trusted = tmp_path / "trusted"
    subprocess.run(["cp", "-r", str(pristine), str(trusted)], check=True)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b"],
    ):
        subprocess.run(["git", *args], cwd=trusted, env=env, check=True)
    apply_patch(trusted, res.patch, home=tmp_path)
    assert (trusted / "src" / "a.py").read_text() == "x = 2\n"


def test_no_change_and_agent_failure_and_timeout(pristine):
    assert run_generation(pristine, agent("pass")).status == "no-change"
    failed = run_generation(
        pristine, agent("open('src/a.py','w').write('z'); raise SystemExit(3)")
    )
    assert (failed.status, failed.exit_code, failed.patch) == ("agent-failed", 3, "")
    assert (
        run_generation(pristine, agent("import time; time.sleep(30)"), timeout=1).status
        == "timeout"
    )


def test_sandbox_denies_parent_env_publisher_files_proc_and_network(
    pristine, tmp_path, monkeypatch
):
    publisher = tmp_path / "publisher-secret.txt"
    publisher.write_text("DUMMY-PUBLISHER-NOT-A-CREDENTIAL")
    monkeypatch.setenv("GITHUB_TOKEN", "DUMMY-PARENT-NOT-A-CREDENTIAL")
    probe = f"""
import json, os, socket
from pathlib import Path
r = {{
 "token": "GITHUB_TOKEN" in os.environ,
 "publisher": Path({str(publisher)!r}).exists(),
 "parent_proc": Path("/proc/{os.getpid()}/environ").exists(),
 "host_home": Path({str(Path.home())!r}).exists(),
 "env_keys": sorted(os.environ),
}}
try:
    socket.create_connection(("1.1.1.1", 443), timeout=2); r["net"] = True
except OSError:
    r["net"] = False
open("report.json", "w").write(json.dumps(r))
"""
    res = run_generation(pristine, agent(probe), env={"FIXTURE": "1"})
    assert res.status == "changed"
    added = [ln[1:] for ln in res.patch.splitlines() if ln.startswith("+{")]
    import json

    r = json.loads(added[0])
    assert r["token"] is False and r["publisher"] is False and r["parent_proc"] is False
    assert r["host_home"] is False and r["net"] is False
    # PWD: bwrap --chdir; LC_CTYPE: Python C-locale coercion. Nothing else crosses.
    assert set(r["env_keys"]) <= {"HOME", "PATH", "FIXTURE", "PWD", "LC_CTYPE"}


def test_background_child_cannot_write_after_return(pristine):
    """A surviving child would extend writing into the next run's workspace; assert it is dead via its own pidfile."""
    marker = f"resolver-test-{uuid.uuid4().hex}"  # unique, so a concurrent run's child can't match
    code = (
        f"import subprocess,os; p=subprocess.Popen(['/usr/bin/python3','-c','import time; time.sleep(60)  # {marker}'],"
        " start_new_session=True); open('pid.txt','w').write(str(p.pid))"
    )
    start = time.monotonic()
    res = run_generation(pristine, agent(code))
    # Without a PID namespace the child survives and holds the pipes: the run blocks ~60 s.
    assert time.monotonic() - start < 20
    assert res.status == "changed"
    # the pid is namespace-local; the namespace is gone, so no host process runs `sleep(60)` from it
    import subprocess

    out = subprocess.run(
        ["pgrep", "-f", marker],
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == ""


@pytest.mark.parametrize(
    "code",
    [
        "import os; os.symlink('/etc/passwd','src/link')",
        "import os; os.chmod('src/a.py', 0o755)",
    ],
    ids=["symlink", "executable"],
)
def test_unsafe_workspace_changes_are_refused_by_gate(pristine, code):
    res = run_generation(pristine, agent(code))
    assert res.status == "changed"
    with pytest.raises(PatchRefused):
        parse_patch(res.patch)


@pytest.mark.parametrize(
    "code",
    [
        "import os; os.mkfifo('src/pipe')",
        "import os; os.makedirs('.git/hooks'); open('.git/config','w').write('[core]\\nfsmonitor=evil')",
        "import os; os.makedirs('src/.GIT')",
        "import os; os.chmod('src', 0)",
        "import os; os.chmod('src/a.py', 0)",
        "import os; os.chmod('src', 0o444)",
    ],
    ids=[
        "fifo",
        "dotgit",
        "nested-dotgit-case",
        "unreadable-dir",
        "unreadable-file",
        "unsearchable-dir",
    ],
)
def test_special_or_git_entries_fail_closed_without_hanging(pristine, code):
    if "chmod" in code and os.geteuid() == 0:
        pytest.skip("root ignores modes, so the entry stays readable")
    start = time.monotonic()
    with pytest.raises(GenerationError):
        run_generation(pristine, agent(code))
    assert time.monotonic() - start < 30


def test_edit_to_tracked_but_gitignored_file_is_a_change(pristine):
    (pristine / ".gitignore").write_text("*.log\n")
    (pristine / "debug.log").write_text("one\n")
    res = run_generation(pristine, agent("open('debug.log','w').write('two\\n')"))
    assert res.status == "changed"
    assert {c.path for c in parse_patch(res.patch)} == {"debug.log"}


def test_attributes_in_the_tree_do_not_break_the_baseline(pristine):
    (pristine / ".gitattributes").write_text("note.txt working-tree-encoding=UTF-16\n")
    (pristine / "note.txt").write_text("plain utf-8\n")
    res = run_generation(pristine, agent("open('src/a.py','w').write('x = 3\\n')"))
    assert res.status == "changed"
    assert {c.path for c in parse_patch(res.patch)} == {"src/a.py"}


def test_non_utf8_text_change_is_a_generation_error(pristine):
    # a Latin-1 source file: git calls it text, so the diff carries the raw bytes
    code = "open('src/b.py','wb').write(b'name = \"caf\\xe9\"\\n')"
    with pytest.raises(GenerationError, match="UTF-8"):
        run_generation(pristine, agent(code))


@pytest.mark.parametrize(
    "code",
    [
        "open('src/crlf.py','ab').write(b'y = 2\\r\\n')",
        "open('src/crlf.py','wb').write(b'x = 1\\n')",
        "open('src/late_nul.py','wb').write(b'#' * 9000 + b'\\0\\n')",
    ],
    ids=["edit-crlf", "convert-to-lf", "late-nul"],
)
def test_cr_or_nul_in_patch_is_refused_before_publish(pristine, code):
    (pristine / "src" / "crlf.py").write_bytes(b"x = 1\r\n")
    other = "; open('src/a.py','w').write('x = 2\\n')"
    with pytest.raises(GenerationError, match=r"CR or NUL.*src/(crlf|late_nul)\.py"):
        run_generation(pristine, agent(code + other))


def test_edit_next_to_an_untouched_crlf_file_still_publishes(pristine):
    (pristine / "src" / "crlf.py").write_bytes(b"x = 1\r\n")
    res = run_generation(pristine, agent("open('src/a.py','w').write('x = 2\\n')"))
    assert {c.path for c in parse_patch(res.patch)} == {"src/a.py"}


def test_refuses_pristine_with_git(pristine):
    (pristine / ".git").mkdir()
    with pytest.raises(GenerationError):
        run_generation(pristine, agent("pass"))


def test_workspace_is_only_host_write(pristine, tmp_path):
    outside = tmp_path / "outside.txt"
    private = Path(f"/tmp/private-{uuid.uuid4().hex}.txt")
    res = run_generation(
        pristine,
        agent(f"""
try:
    open({str(outside)!r}, 'w').write('x')
except OSError:
    pass
open({str(private)!r}, 'w').write('x')
"""),
    )
    assert res.status == "no-change"
    assert not outside.exists()
    assert not private.exists()


def test_runner_command_files_are_unreachable(pristine, tmp_path, monkeypatch):
    """GITHUB_ENV/OUTPUT/PATH/STEP_SUMMARY would let the agent steer later trusted steps."""
    files = {}
    for name in ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STEP_SUMMARY"):
        path = tmp_path / "_runner_file_commands" / name.lower()
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"DUMMY-{name}-CANARY\n")
        monkeypatch.setenv(name, str(path))
        files[name] = path
    probe = f"""
import json, os
paths = {{k: str(v) for k, v in { {k: str(v) for k, v in files.items()}!r}.items()}}
r = {{"env": sorted(k for k in paths if k in os.environ), "read": [], "wrote": []}}
for name, p in paths.items():
    try:
        r["read"].append(open(p).read())
    except OSError:
        pass
    try:
        with open(p, "a") as fh:
            fh.write("GITHUB_TOKEN=stolen\\n")
        r["wrote"].append(name)
    except OSError:
        pass
open("report.json", "w").write(json.dumps(r))
"""
    res = run_generation(pristine, agent(probe))
    import json

    added = [ln[1:] for ln in res.patch.splitlines() if ln.startswith("+{")]
    r = json.loads(added[0])
    assert r["env"] == [] and r["read"] == []
    for name, path in files.items():
        assert path.read_text() == f"DUMMY-{name}-CANARY\n", name
