"""Deny-first tests for the publisher patch gate (no network, no model)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from patch_gate import PatchRefused, apply_patch, check_tree, parse_patch  # noqa: E402

GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def git(root, *args, input=None):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        env=GIT_ENV,
        input=input,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "trusted"
    root.mkdir()
    git(root, "init", "-q")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x = 1\ny = 2\n")
    (root / "README.md").write_text("hello\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def diff_of(root, mutate):
    """Produce a real git diff in a scratch clone (the 'agent' side)."""
    work = root.parent / "agent"
    subprocess.run(
        ["git", "clone", "-q", str(root), str(work)], env=GIT_ENV, check=True
    )
    mutate(work)
    git(work, "add", "-A")
    return git(work, "diff", "--cached", "--no-color", "--no-ext-diff")


def test_accepts_and_applies_modify_add_delete(repo, tmp_path):
    def mutate(w):
        (w / "src" / "a.py").write_text("x = 1\ny = 3\n")
        (w / "src" / "new.py").write_text("z = 1\n")
        (w / "README.md").unlink()

    patch = diff_of(repo, mutate)
    changes = apply_patch(repo, patch, home=tmp_path)
    assert {(c.path, c.kind) for c in changes} == {
        ("src/a.py", "modify"),
        ("src/new.py", "add"),
        ("README.md", "delete"),
    }
    assert (repo / "src" / "a.py").read_text() == "x = 1\ny = 3\n"
    assert (repo / "src" / "new.py").read_text() == "z = 1\n"
    assert not (repo / "README.md").exists()


def test_accepts_no_trailing_newline(repo):
    patch = diff_of(repo, lambda w: (w / "src" / "a.py").write_text("x = 1\ny = 9"))
    assert "\\ No newline" in patch
    assert [c.kind for c in parse_patch(patch)] == ["modify"]


def _add_executable(w: Path) -> None:
    (w / "src" / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(w / "src" / "run.sh", 0o755)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda w: (w / ".github" / "workflows").mkdir(parents=True)
        or (w / ".github/workflows/x.yml").write_text("on: push\n"),
        lambda w: (w / ".gitattributes").write_text("*.py filter=evil\n"),
        lambda w: (w / ".gitmodules").write_text('[submodule "x"]\n'),
        lambda w: os.chmod(w / "src" / "a.py", 0o755),
        lambda w: os.symlink("/etc/passwd", w / "src" / "link"),
        lambda w: (w / "src" / "bin.dat").write_bytes(b"\x00\x01\x02"),
        lambda w: (w / "src" / "a.py").rename(w / "src" / "b.py"),
        _add_executable,
    ],
    ids=[
        "workflow",
        "gitattributes",
        "gitmodules",
        "mode-change",
        "symlink",
        "binary",
        "rename",
        "executable-add",
    ],
)
def test_refuses_real_git_diffs_outside_subset(repo, mutate):
    patch = diff_of(repo, mutate)
    with pytest.raises(PatchRefused):
        parse_patch(patch)


def _add(path, body="+x\n"):
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n{body}"


@pytest.mark.parametrize(
    "path",
    [
        "../escape.py",
        "src/../../x",
        "/abs.py",
        ".git/hooks/pre-commit",
        ".GIT/config",
        "src/.git/config",
        "git~1/config",
        ".git./config",
        "src//a.py",
        "./a.py",
        "a\\b.py",
        ".GitHub/workflows/x.yml",
    ],
)
def test_refuses_unsafe_paths(path):
    with pytest.raises(PatchRefused):
        parse_patch(_add(path))


def test_refuses_quoted_paths():
    patch = 'diff --git "a/x\\tb" "b/x\\tb"\nnew file mode 100644\n--- /dev/null\n+++ "b/x\\tb"\n@@ -0,0 +1 @@\n+x\n'
    with pytest.raises(PatchRefused):
        parse_patch(patch)


def test_refuses_traditional_patch_smuggled_after_counted_hunk():
    """Lines past a hunk's declared count must not reach git apply as a second patch."""
    smuggled = "--- a/.git/hooks/post-checkout\n+++ b/.git/hooks/post-checkout\n@@ -0,0 +1 @@\n+evil\n"
    patch = _add("ok.py", "+x\n" + smuggled)
    with pytest.raises(PatchRefused):
        parse_patch(patch)


def test_refuses_header_and_names_disagreeing():
    patch = "diff --git a/ok.py b/ok.py\nnew file mode 100644\n--- /dev/null\n+++ b/.git/config\n@@ -0,0 +1 @@\n+x\n"
    with pytest.raises(PatchRefused):
        parse_patch(patch)


def test_refuses_duplicate_path_and_case_alias():
    with pytest.raises(PatchRefused):
        parse_patch(_add("A.py") + _add("a.py"))


def test_refuses_lone_surrogate():
    with pytest.raises(PatchRefused):
        parse_patch(_add("a.py", "+\udcff\n"))


def test_refuses_empty_file_add_fail_closed(repo):
    patch = diff_of(repo, lambda w: (w / "src" / "empty.py").write_text(""))
    with pytest.raises(PatchRefused):
        parse_patch(patch)


def test_refuses_nul_cr_empty_and_oversize():
    for bad in [
        _add("a.py").replace("+x", "+\x00"),
        _add("a.py").replace("\n", "\r\n"),
        "",
    ]:
        with pytest.raises(PatchRefused):
            parse_patch(bad)
    with pytest.raises(PatchRefused):
        parse_patch(_add("a.py"), max_bytes=10)


def test_check_tree_refuses_symlinked_parent_and_existing_add(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, repo / "linked")
    with pytest.raises(PatchRefused):
        check_tree(repo, parse_patch(_add("linked/x.py")))
    with pytest.raises(PatchRefused):
        check_tree(repo, parse_patch(_add("README.md")))
    os.chmod(repo / "src" / "a.py", 0o755)
    patch = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    with pytest.raises(PatchRefused):
        check_tree(repo, parse_patch(patch))


def test_apply_does_not_run_trusted_repo_hooks(repo, tmp_path):
    marker = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    patch = diff_of(repo, lambda w: (w / "src" / "a.py").write_text("x = 5\ny = 2\n"))
    apply_patch(repo, patch, home=tmp_path)
    assert not marker.exists()
