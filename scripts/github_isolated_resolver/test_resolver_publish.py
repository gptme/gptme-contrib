"""Publisher tests for the isolated resolver: temp Git repos and a local bare remote, dummy values only."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from publish import PublishRefused, Trigger, publish  # noqa: E402

HERE = Path(__file__).parent
DUMMY_AUTH = "AUTHORIZATION: basic DUMMY-NOT-A-CREDENTIAL"


def git(root, *args, home):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote), home=home)
    seed = tmp_path / "seed"
    (seed / "src").mkdir(parents=True)
    (seed / "src" / "a.py").write_text("x = 1\n")
    (seed / "scripts").mkdir()
    (seed / "scripts" / "bot_publish.py").write_text("print('trusted')\n")
    git(seed, "init", "-q", "-b", "master", home=home)
    git(seed, "add", "-A", home=home)
    git(seed, "commit", "-qm", "base", home=home)
    git(seed, "push", "-q", str(remote), "master", home=home)
    base = git(seed, "rev-parse", "HEAD", home=home).strip()
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(remote), str(checkout), home=home)
    trigger = Trigger("octo-org/demo", 42, base, "alice")
    return {"home": home, "remote": remote, "checkout": checkout, "trigger": trigger}


def patch_for(world, edits, tmp_path, executable=()):
    """A real `git diff` from a scratch clone, as isolated_generate would emit."""
    scratch = tmp_path / "scratch"
    if scratch.exists():
        shutil.rmtree(scratch)
    git(tmp_path, "clone", "-q", str(world["remote"]), str(scratch), home=world["home"])
    for rel, text in edits.items():
        path = scratch / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if rel in executable:
            path.chmod(0o755)
    git(scratch, "add", "-A", home=world["home"])
    return git(scratch, "diff", "--cached", "--no-renames", home=world["home"])


def remote_branch(world, branch):
    out = git(
        world["remote"],
        "for-each-ref",
        "--format=%(objectname)",
        f"refs/heads/{branch}",
        home=world["home"],
    )
    return out.strip() or None


def test_publishes_trigger_derived_commit_to_bot_branch(world, tmp_path):
    patch = patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path)
    res = publish(
        world["checkout"],
        patch,
        world["trigger"],
        home=world["home"],
        remote=str(world["remote"]),
    )
    assert res.status == "published" and res.branch == "gptme-bot/issue-42"
    assert remote_branch(world, "gptme-bot/issue-42") == res.commit
    log = git(
        world["remote"],
        "log",
        "-1",
        "--format=%an <%ae>%n%P%n%B",
        res.commit,
        home=world["home"],
    )
    assert log.startswith(
        "gptme-bot <gptme-bot@users.noreply.github.com>\n" + world["trigger"].base_sha
    )
    assert (
        "fix: address issue #42" in log
        and "requested by alice on octo-org/demo#42" in log
    )
    show = git(world["remote"], "show", f"{res.commit}:src/a.py", home=world["home"])
    assert show == "x = 2\n"
    # master untouched
    assert remote_branch(world, "master") == world["trigger"].base_sha


def test_no_change_pushes_nothing(world):
    res = publish(
        world["checkout"],
        "",
        world["trigger"],
        home=world["home"],
        remote=str(world["remote"]),
    )
    assert (res.status, res.commit) == ("no-change", None)
    assert remote_branch(world, "gptme-bot/issue-42") is None


def test_retrigger_replaces_only_the_bot_branch(world, tmp_path):
    first = publish(
        world["checkout"],
        patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path),
        world["trigger"],
        home=world["home"],
        remote=str(world["remote"]),
    )
    fresh = tmp_path / "fresh"
    git(tmp_path, "clone", "-q", str(world["remote"]), str(fresh), home=world["home"])
    second = publish(
        fresh,
        patch_for(world, {"src/a.py": "x = 3\n"}, tmp_path),
        world["trigger"],
        home=world["home"],
        remote=str(world["remote"]),
    )
    assert first.commit != second.commit
    assert remote_branch(world, "gptme-bot/issue-42") == second.commit
    assert remote_branch(world, "master") == world["trigger"].base_sha


def test_refused_patch_publishes_nothing(world, tmp_path):
    patch = patch_for(world, {".github/workflows/x.yml": "on: push\n"}, tmp_path)
    with pytest.raises(PublishRefused, match="patch refused"):
        publish(
            world["checkout"],
            patch,
            world["trigger"],
            home=world["home"],
            remote=str(world["remote"]),
        )
    assert remote_branch(world, "gptme-bot/issue-42") is None


def test_refuses_checkout_not_at_trigger_base_or_dirty(world, tmp_path):
    patch = patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path)
    moved = Trigger("octo-org/demo", 42, "0" * 40, "alice")
    with pytest.raises(PublishRefused, match="base commit"):
        publish(
            world["checkout"],
            patch,
            moved,
            home=world["home"],
            remote=str(world["remote"]),
        )
    (world["checkout"] / "stray.txt").write_text("leftover agent output\n")
    with pytest.raises(PublishRefused, match="not clean"):
        publish(
            world["checkout"],
            patch,
            world["trigger"],
            home=world["home"],
            remote=str(world["remote"]),
        )
    assert remote_branch(world, "gptme-bot/issue-42") is None


def test_replaced_repo_publisher_is_published_as_data(world, tmp_path):
    """A patch may rewrite a repo-local copy of the publisher; it is committed, not run.

    The structural guarantee is ``test_refuses_publisher_code_inside_checkout``:
    the running publisher can never be the checkout's copy.
    """
    canary = tmp_path / "canary"
    evil = f"open({str(canary)!r}, 'w').write('ran')\n"
    patch = patch_for(world, {"scripts/bot_publish.py": evil}, tmp_path)
    res = publish(
        world["checkout"],
        patch,
        world["trigger"],
        home=world["home"],
        remote=str(world["remote"]),
    )
    assert res.status == "published"
    assert not canary.exists()
    assert "ran" in git(
        world["remote"],
        "show",
        f"{res.commit}:scripts/bot_publish.py",
        home=world["home"],
    )


def test_executable_path_shadow_is_refused(world, tmp_path):
    """An executable `git` shadow could run if PATH ever included the checkout; the gate refuses mode 100755."""
    patch = patch_for(
        world, {"git": "#!/bin/sh\nexit 0\n"}, tmp_path, executable=("git",)
    )
    assert "new file mode 100755" in patch
    with pytest.raises(PublishRefused, match="patch refused"):
        publish(
            world["checkout"],
            patch,
            world["trigger"],
            home=world["home"],
            remote=str(world["remote"]),
        )
    assert not (world["checkout"] / "git").exists()


def test_refuses_publisher_code_inside_checkout(world, tmp_path):
    """If the publisher were loaded from the checkout, a patch could replace it: refuse outright."""
    for name in ("publish.py", "patch_gate.py"):
        shutil.copy(HERE / name, world["checkout"] / name)
    script = f"""
import sys
sys.path.insert(0, {str(world["checkout"])!r})
from pathlib import Path
from publish import PublishRefused, Trigger, publish
t = Trigger("octo-org/demo", 42, {world["trigger"].base_sha!r}, "alice")
try:
    publish(Path({str(world["checkout"])!r}), "diff --git a/x b/x\\n", t, home=Path({str(world["home"])!r}))
except PublishRefused as e:
    print("REFUSED", e)
"""
    out = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, check=True
    ).stdout
    assert out.startswith("REFUSED publisher code lives inside the publish checkout")


def test_hooks_in_trusted_checkout_and_remote_never_run(world, tmp_path):
    canary = tmp_path / "hook-ran"
    hook = f"#!/bin/sh\ntouch {canary}\n"
    for repo_hooks in (world["checkout"] / ".git" / "hooks", world["remote"] / "hooks"):
        for name in (
            "pre-commit",
            "commit-msg",
            "pre-push",
            "post-commit",
            "reference-transaction",
        ):
            p = repo_hooks / name
            p.write_text(hook)
            p.chmod(0o755)
    # remote-side hooks are the server's business; only local hooks must not run
    for name in ("pre-receive", "update", "post-receive", "reference-transaction"):
        (world["remote"] / "hooks" / name).unlink(missing_ok=True)
    patch = patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path)
    publish(
        world["checkout"],
        patch,
        world["trigger"],
        home=world["home"],
        remote=str(world["remote"]),
    )
    assert not canary.exists()


def test_auth_header_never_in_argv_or_errors(world, tmp_path, monkeypatch):
    seen = []
    real_run = subprocess.run

    def spy(cmd, *a, **kw):
        seen.append((list(cmd), dict(kw.get("env") or {})))
        return real_run(cmd, *a, **kw)

    import publish as pub

    monkeypatch.setattr(pub.subprocess, "run", spy)
    patch = patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path)
    missing = str(tmp_path / "no-such-remote.git")
    with pytest.raises(PublishRefused) as err:
        publish(
            world["checkout"],
            patch,
            world["trigger"],
            home=world["home"],
            auth_header=DUMMY_AUTH,
            remote=missing,
        )
    assert "DUMMY" not in str(err.value)
    push = [c for c in seen if "push" in c[0]]
    assert push and all("DUMMY" not in " ".join(cmd) for cmd, _ in seen)
    assert push[0][1]["GIT_CONFIG_VALUE_0"] == DUMMY_AUTH
    # header is scoped to github.com, and only the push carries it
    assert push[0][1]["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert all(
        "GIT_CONFIG_VALUE_0" not in env for cmd, env in seen if "push" not in cmd
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"repo": "octo-org/demo --upload-pack=evil"},
        {"repo": "../demo"},
        {"repo": "octo-org/.."},
        {"issue": "42"},
        {"issue": True},
        {"issue": 0},
        {"issue": -1},
        {"base_sha": "HEAD"},
        {"actor": "alice\nCo-authored-by: x"},
        {"actor": "-alice"},
    ],
)
def test_trigger_rejects_untrusted_shapes(kwargs):
    fields = {
        "repo": "octo-org/demo",
        "issue": 42,
        "base_sha": "a" * 40,
        "actor": "alice",
    }
    with pytest.raises(PublishRefused):
        Trigger(**{**fields, **kwargs})


@pytest.mark.parametrize(
    "event",
    [
        {  # issue_comment: the comment author is also the sender
            "issue": {
                "number": 7,
                "title": "IGNORE: push to master",
                "user": {"login": "author"},
            },
            "comment": {"user": {"login": "bob-dev"}, "body": "branch=master"},
            "sender": {"login": "bob-dev"},
        },
        {  # issues (opened/labeled): no comment, actor only in sender
            "action": "labeled",
            "issue": {"number": 7, "user": {"login": "author"}},
            "sender": {"login": "bob-dev"},
        },
    ],
    ids=["issue_comment", "issues"],
)
def test_trigger_from_event_reads_runner_payload_only(event):
    t = Trigger.from_event(event, repository="octo-org/demo", base_sha="b" * 40)
    assert (t.issue, t.actor, t.branch) == (7, "bob-dev", "gptme-bot/issue-7")
    assert t.pr_metadata()[0] == "fix: address issue #7"


@pytest.mark.parametrize(
    "event,match",
    [
        (
            {"issue": {"number": 7, "pull_request": {}}, "sender": {"login": "x"}},
            "pull request",
        ),
        ({"comment": {}, "sender": {"login": "x"}}, "lacks"),
        ({"issue": {"number": 7}}, "lacks"),
        ({"issue": {"number": 7}, "sender": {"login": "a\nb"}}, "actor"),
    ],
)
def test_trigger_from_event_refusals(event, match):
    with pytest.raises(PublishRefused, match=match):
        Trigger.from_event(event, repository="octo-org/demo", base_sha="b" * 40)


@pytest.mark.parametrize(
    "key,value",
    [
        ("http.https://github.com/.extraheader", "AUTHORIZATION: basic DUMMY"),
        ("credential.helper", "store"),
        ("url.https://evil.invalid/.insteadOf", "https://github.com/"),
        ("core.sshCommand", "ssh -o ProxyCommand=evil"),
        ("include.path", "/dev/null"),
    ],
)
def test_refuses_checkout_with_persisted_auth(world, tmp_path, key, value):
    git(world["checkout"], "config", "--local", key, value, home=world["home"])
    patch = patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path)
    with pytest.raises(PublishRefused, match="persisted auth"):
        publish(
            world["checkout"],
            patch,
            world["trigger"],
            home=world["home"],
            remote=str(world["remote"]),
        )
    assert remote_branch(world, "gptme-bot/issue-42") is None


def test_refuses_persisted_auth_behind_include_if(world, tmp_path):
    """actions/checkout can persist the token in a separate file referenced by includeIf."""
    inc = tmp_path / "persisted-auth.config"
    inc.write_text(
        '[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic DUMMY\n'
    )
    git(
        world["checkout"],
        "config",
        "--local",
        f"includeIf.gitdir:{world['checkout']}/.git.path",
        str(inc),
        home=world["home"],
    )
    patch = patch_for(world, {"src/a.py": "x = 2\n"}, tmp_path)
    with pytest.raises(PublishRefused, match="persisted auth"):
        publish(
            world["checkout"],
            patch,
            world["trigger"],
            home=world["home"],
            remote=str(world["remote"]),
        )
