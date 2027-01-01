"""Source discovery: deleted, untracked and non-ASCII files (git ls-files)."""

import os
import subprocess
from pathlib import Path

import pytest
from gptme_codegraph import core
from gptme_codegraph.core import SqliteIndexCache, build_index


@pytest.fixture(autouse=True)
def _isolate_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_CODEGRAPH_STATE_DIR", tmp_path / "state")


def _git(d: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(d), *args],
        check=True,
        capture_output=True,
    )


def _repo(d: Path) -> Path:
    d.mkdir()
    _git(d, "init", "-q")
    return d


# --- Finding 1: tracked-but-deleted file (unstaged rm) crashes build_index ---
def test_build_index_survives_tracked_file_deleted_from_worktree(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    (d / "b.py").write_text("def b():\n    pass\n")
    _git(d, "add", ".")
    (d / "b.py").unlink()  # user deleted the file, not yet `git rm`-ed
    index = build_index(d)
    assert index.has("a")
    assert not index.has("b")


# --- Finding 1b: broken symlink crashes build_index (non-git dir) ---
def test_build_index_survives_dangling_symlink(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "a.py").write_text("def a():\n    pass\n")
    os.symlink(d / "gone.py", d / "link.py")
    index = build_index(d)
    assert index.has("a")


# --- Finding 2: non-ASCII file names come back C-quoted from git ls-files ---
def test_iter_source_files_handles_non_ascii_names(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "café.py").write_text("def cafe():\n    pass\n")
    _git(d, "add", ".")
    files = core._iter_source_files(d)
    assert files == [d / "café.py"]
    assert build_index(d).has("cafe")


# A name that is not valid UTF-8 must not crash discovery (-z emits raw bytes).
def test_iter_source_files_survives_undecodable_name(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    bad = os.fsdecode(b"bad\xff.py")
    try:
        (d / bad).write_text("def bad():\n    pass\n")
    except (OSError, UnicodeEncodeError):
        pytest.skip("filesystem rejects non-UTF-8 names")
    _git(d, "add", ".")
    files = core._iter_source_files(d)
    assert d / "a.py" in files
    assert d / bad in files
    assert build_index(d).has("a")


# Deleting the last tracked source must not fall back to rglob and pick up
# files git ignores.
def test_deleting_last_tracked_source_does_not_index_ignored_files(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / ".gitignore").write_text("generated.py\n")
    (d / "a.py").write_text("def a():\n    pass\n")
    _git(d, "add", ".")
    (d / "generated.py").write_text("def generated():\n    pass\n")
    (d / "a.py").unlink()
    assert core._iter_source_files(d) == []


# --- Finding 3: untracked (not ignored) files are invisible, cache never invalidates ---
def test_untracked_new_file_is_indexed(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    _git(d, "add", ".")
    (d / "new.py").write_text("def brand_new():\n    pass\n")
    assert build_index(d).has("brand_new")


def test_sqlite_cache_goes_stale_when_untracked_file_added(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    _git(d, "add", ".")
    cache = SqliteIndexCache(str(d))
    cache.save(build_index(d))
    assert cache.is_fresh()
    (d / "new.py").write_text("def brand_new():\n    pass\n")
    assert not cache.is_fresh(), "new source file must invalidate the cache"
    cache.close()


def test_sqlite_cache_goes_stale_when_untracked_file_becomes_ignored(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    _git(d, "add", ".")
    (d / "draft.py").write_text("def draft():\n    pass\n")
    cache = SqliteIndexCache(str(d))
    try:
        cache.save(build_index(d))
        assert cache.is_fresh()
        (d / ".gitignore").write_text("draft.py\n")
        assert not build_index(d).has("draft")
        assert not cache.is_fresh(), "newly ignored sources must invalidate the cache"
        cache.save(build_index(d))
        loaded = cache.load()
        assert loaded is not None
        assert not loaded.has("draft")
    finally:
        cache.close()


def test_sqlite_cache_stays_fresh_with_source_symlink(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    (d / "b.py").symlink_to("a.py")
    cache = SqliteIndexCache(str(d))
    try:
        cache.save(build_index(d))
        assert cache.is_fresh()
        assert cache.load() is not None
    finally:
        cache.close()


def test_sqlite_cache_stays_fresh_with_relative_directory(tmp_path, monkeypatch):
    d = _repo(tmp_path / "repo")
    (d / "a.py").write_text("def a():\n    pass\n")
    monkeypatch.chdir(d)
    cache = SqliteIndexCache(".")
    try:
        cache.save(build_index(Path(".")))
        assert cache.is_fresh()
        assert cache.load() is not None
    finally:
        cache.close()


# --- Finding 2 (#3406): git layout detection must not require a .git directory ---
def test_iter_source_files_respects_gitignore_in_subdirectory(tmp_path):
    root = _repo(tmp_path / "repo")
    pkg = root / "pkg"
    pkg.mkdir()
    (root / ".gitignore").write_text("pkg/ignored.py\n")
    (pkg / "keep.py").write_text("def keep():\n    pass\n")
    (pkg / "ignored.py").write_text("def ignored():\n    pass\n")
    _git(root, "add", "pkg/keep.py", ".gitignore")
    listed = {p.name for p in core._iter_source_files(pkg)}
    assert listed == {"keep.py"}, listed


def test_iter_source_files_respects_gitignore_in_linked_worktree(tmp_path):
    main = _repo(tmp_path / "main")
    (main / "keep.py").write_text("def keep():\n    pass\n")
    (main / ".gitignore").write_text("ignored.py\n")
    _git(main, "add", "keep.py", ".gitignore")
    _git(main, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", str(linked))
    # .git is a file in a linked worktree.
    assert (linked / ".git").is_file()
    (linked / "ignored.py").write_text("def ignored():\n    pass\n")
    listed = {p.name for p in core._iter_source_files(linked)}
    assert listed == {"keep.py"}, listed


def test_iter_source_files_on_a_file_does_not_raise(tmp_path):
    # ``--directory a.py`` passes a regular file as cwd: NotADirectoryError.
    f = tmp_path / "a.py"
    f.write_text("def a():\n    pass\n")
    assert core._iter_source_files(f) == []


def test_iter_source_files_indexes_gitignored_directory(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("vendor/\n")
    (repo / "vendor").mkdir()
    (repo / "vendor" / "lib.py").write_text("def lib():\n    pass\n")
    _git(repo, "add", ".gitignore")
    # Asking about the ignored directory itself: git lists nothing there, but
    # the sources are what the user pointed at.
    listed = {p.name for p in core._iter_source_files(repo / "vendor")}
    assert listed == {"lib.py"}, listed
    # The repo root still honours the ignore rule.
    assert {p.name for p in core._iter_source_files(repo)} == set()


def test_iter_source_files_self_ignoring_directory_matches_its_children(tmp_path):
    # A `.gitignore` of `*` (as .venv and tool caches ship) ignores the
    # contents but not the directory: targeting it must not return [] while
    # targeting a child gets the rglob fallback (gptme/gptme-contrib#3585).
    repo = _repo(tmp_path / "repo")
    venv = repo / "env"
    child = venv / "lib" / "site"
    child.mkdir(parents=True)
    (venv / ".gitignore").write_text("*\n")
    (child / "mod.py").write_text("def f():\n    pass\n")
    assert [p.name for p in core._iter_source_files(child)] == ["mod.py"]
    assert [p.name for p in core._iter_source_files(venv)] == ["mod.py"]
    # The repo root still honours the ignore rule.
    assert core._iter_source_files(repo) == []


def test_iter_source_files_self_ignoring_dir_keeping_its_gitignore(tmp_path):
    # `*` plus `!.gitignore` keeps the .gitignore tracked and is the same
    # self-ignoring directory as a bare `*`; the re-included file is not a
    # source and must not change the answer (gptme/gptme-contrib#3616 review).
    repo = _repo(tmp_path / "repo")
    env = repo / "env"
    (env / "lib").mkdir(parents=True)
    (env / ".gitignore").write_text("*\n!.gitignore\n")
    (env / "lib" / "mod.py").write_text("def f():\n    pass\n")
    _git(repo, "add", "-f", "env/.gitignore")
    assert [p.name for p in core._iter_source_files(env / "lib")] == ["mod.py"]
    assert [p.name for p in core._iter_source_files(env)] == ["mod.py"]


def test_iter_source_files_self_ignoring_dir_with_force_added_file(tmp_path):
    # `git add -f env/lib/a.py` makes ls-files list one file in a self-ignoring
    # directory. It must keep the rglob fallback an ignored directory gets, or
    # b.py disappears from discovery until the file is force-added too
    # (gptme/gptme-contrib#3616 review).
    repo = _repo(tmp_path / "repo")
    env = repo / "env"
    (env / "lib").mkdir(parents=True)
    (env / ".gitignore").write_text("*\n")
    (env / "lib" / "a.py").write_text("def a():\n    pass\n")
    (env / "lib" / "b.py").write_text("def b():\n    pass\n")
    _git(repo, "add", "-f", "env/.gitignore", "env/lib/a.py")
    assert [p.name for p in core._iter_source_files(env)] == ["a.py", "b.py"]


def test_iter_source_files_allowlist_with_absent_negated_file(tmp_path):
    # `*` plus `!keep.py` is an allowlist, not a self-ignoring directory. It
    # stays one whether or not keep.py exists yet, so the ignored file must
    # never be indexed just because the negated one is absent
    # (gptme/gptme-contrib#3616 review).
    repo = _repo(tmp_path / "repo")
    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / ".gitignore").write_text("*\n!.gitignore\n!keep.py\n")
    (pkg / "ignored.py").write_text("def ignored():\n    pass\n")
    _git(repo, "add", "-f", "pkg/.gitignore")
    assert core._iter_source_files(pkg) == []


def test_iter_source_files_local_source_rule_not_self_ignoring(tmp_path):
    # A local `*.py` rule ignores every child present today, but it excludes
    # Python files only: the directory does not ignore its contents. The empty
    # git listing stays authoritative, and discovery must not flip when an
    # unignored sibling appears (gptme/gptme-contrib#3616 review).
    repo = _repo(tmp_path / "repo")
    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / ".gitignore").write_text("*.py\n")
    (pkg / "generated.py").write_text("def f():\n    pass\n")
    assert core._iter_source_files(pkg) == []
    (pkg / "README.md").write_text("# notes\n")
    assert core._iter_source_files(pkg) == []


def test_iter_source_files_parent_ignored_sources_stay_unindexed(tmp_path):
    # A parent rule that ignores a directory's sources (`gen/*.py`) is not the
    # directory ignoring itself. The empty git listing stays authoritative, and
    # the answer must not depend on unrelated non-source siblings
    # (gptme/gptme-contrib#3616 review).
    repo = _repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("gen/*.py\n")
    gen = repo / "gen"
    gen.mkdir()
    (gen / "out.py").write_text("def f():\n    pass\n")
    assert core._iter_source_files(gen) == []
    # An untracked non-source sibling leaves it alone ...
    (gen / "README.md").write_text("# notes\n")
    assert core._iter_source_files(gen) == []
    # ... and so does a tracked one.
    _git(repo, "add", "-f", "gen/README.md")
    assert core._iter_source_files(gen) == []
    # The repo root is never treated as self-ignoring either.
    assert core._iter_source_files(repo) == []


def test_iter_source_files_ignored_directory_with_force_added_file(tmp_path):
    # ``git add -f vendor/a.py`` makes ``ls-files`` list one file in an ignored
    # directory; discovery must not flip between "one file" and "all files".
    repo = _repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("vendor/\n")
    (repo / "vendor").mkdir()
    (repo / "vendor" / "a.py").write_text("def a():\n    pass\n")
    (repo / "vendor" / "b.py").write_text("def b():\n    pass\n")
    _git(repo, "add", ".gitignore")
    before = {p.name for p in core._iter_source_files(repo / "vendor")}
    _git(repo, "add", "-f", "vendor/a.py")
    after = {p.name for p in core._iter_source_files(repo / "vendor")}
    assert before == after == {"a.py", "b.py"}, (before, after)


def test_iter_source_files_probe_error_falls_back_to_rglob(tmp_path, monkeypatch):
    # ``git check-ignore`` exits 128 on a fatal error, not 1 ("not ignored").
    # A 128 must not be read as "not ignored" and route discovery into the
    # ``git ls-files`` fast path, whose empty answer would drop every source
    # file; an errored probe must fall back to rglob instead.
    d = tmp_path / "proj"
    d.mkdir()
    (d / "keep.py").write_text("def keep():\n    pass\n")
    # A ``.git`` marker gets past the stat-only pre-check to the faked probes.
    (tmp_path / ".git").mkdir()

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        # Answer with a non-empty prefix: an empty one would make
        # ``_is_git_ignored`` treat the directory as the work-tree root and
        # return False through that special case instead of reaching the 128
        # this test is about.
        if "--is-inside-work-tree" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "true\nproj/\n", "")
        if "check-ignore" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: bad")
        if "ls-files" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    listed = {p.name for p in core._iter_source_files(d)}
    assert listed == {"keep.py"}, listed


# --- #3486: discovery runs on every cache check, so its git probes must stay cheap ---
def _count_git_calls(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real_run = subprocess.run

    def counting_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git":
            calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting_run)
    return calls


def test_iter_source_files_non_git_directory_spawns_no_git(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    real = Path(os.path.realpath(tmp_path))
    if any(os.path.lexists(p / ".git") for p in (real, *real.parents)):
        pytest.skip("pytest's temp dir is inside a git work tree here")
    d = tmp_path / "proj"
    d.mkdir()
    (d / "keep.py").write_text("def keep():\n    pass\n")
    calls = _count_git_calls(monkeypatch)
    assert core._iter_source_files(d) == [d / "keep.py"]
    assert calls == []


def test_iter_source_files_probes_work_tree_once(tmp_path, monkeypatch):
    root = _repo(tmp_path / "repo")
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "keep.py").write_text("def keep():\n    pass\n")
    calls = _count_git_calls(monkeypatch)
    assert core._iter_source_files(pkg) == [pkg / "keep.py"]
    assert sum("rev-parse" in c for c in calls) == 1, calls


def test_iter_source_files_follows_symlink_into_work_tree(tmp_path):
    # git sees the resolved cwd, so the ``.git`` pre-check must walk the
    # physical path: the symlink's own parents hold no ``.git``.
    root = _repo(tmp_path / "repo")
    pkg = root / "pkg"
    pkg.mkdir()
    (root / ".gitignore").write_text("pkg/ignored.py\n")
    (pkg / "keep.py").write_text("def keep():\n    pass\n")
    (pkg / "ignored.py").write_text("def ignored():\n    pass\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = elsewhere / "pkg"
    link.symlink_to(pkg, target_is_directory=True)
    listed = {p.name for p in core._iter_source_files(link)}
    assert listed == {"keep.py"}, listed


_IDENTITY = (
    "-c",
    "user.name=codegraph-test",
    "-c",
    "user.email=codegraph@example.invalid",
)


def _commit(d: Path, message: str = "test") -> None:
    _git(d, *_IDENTITY, "commit", "-q", "-m", message)


# An allowlist .gitignore (``*`` plus negations) matches the empty path that
# ``git check-ignore .`` normalises to, so the work-tree root itself looked
# ignored and discovery fell back to rglob over the whole tree.
def test_iter_source_files_allowlist_root_is_not_ignored(tmp_path):
    d = _repo(tmp_path / "repo")
    (d / ".gitignore").write_text("*\n!.gitignore\n!keep.py\n")
    (d / "keep.py").write_text("def keep():\n    pass\n")
    _git(d, "add", "-f", ".gitignore", "keep.py")
    (d / "ignored.py").write_text("def ignored():\n    pass\n")
    assert core._iter_source_files(d) == [d / "keep.py"]


# The same allowlist one level down: ``.`` normalises to ``pkg/``, whose empty
# basename a bare ``*`` matched, so ``pkg`` itself looked ignored and discovery
# fell back to rglob, indexing ``ignored.py`` for the package layout this PR
# sets out to fix.
def test_iter_source_files_allowlist_subdirectory_is_not_ignored(tmp_path):
    d = _repo(tmp_path / "repo")
    pkg = d / "pkg"
    pkg.mkdir()
    (pkg / ".gitignore").write_text("*\n!.gitignore\n!keep.py\n")
    (pkg / "keep.py").write_text("def keep():\n    pass\n")
    _git(d, "add", "-f", "pkg/.gitignore", "pkg/keep.py")
    (pkg / "ignored.py").write_text("def ignored():\n    pass\n")
    assert core._iter_source_files(pkg) == [pkg / "keep.py"]


# git lists a submodule as a single gitlink, so ``ls-files`` returned nothing
# for its sources; discovery must descend into populated submodules.
def test_iter_source_files_descends_into_submodule(tmp_path):
    sub = _repo(tmp_path / "sub")
    (sub / "mod.py").write_text("def mod():\n    pass\n")
    _git(sub, "add", ".")
    _commit(sub)

    repo = _repo(tmp_path / "repo")
    (repo / "app.py").write_text("def app():\n    pass\n")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub),
        "libs/mod",
    )
    _git(repo, "add", ".")
    _commit(repo)

    listed = {p.relative_to(repo).as_posix() for p in core._iter_source_files(repo)}
    assert "app.py" in listed, listed
    assert "libs/mod/mod.py" in listed, listed

    # ``--others`` does not descend into a submodule either: a file added in
    # the submodule work tree but not committed there must still be indexed.
    (repo / "libs" / "mod" / "new.py").write_text("def new():\n    pass\n")
    listed = {p.relative_to(repo).as_posix() for p in core._iter_source_files(repo)}
    assert "libs/mod/new.py" in listed, listed


def test_iter_source_files_skips_a_submodule_that_was_never_fetched(tmp_path):
    repo = _repo(tmp_path / "repo")
    (repo / "app.py").write_text("def app():\n    pass\n")
    _git(repo, "add", ".")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},libs/mod")
    _commit(repo)
    (repo / "libs" / "mod").mkdir(parents=True)  # what a plain clone leaves

    listed = {p.relative_to(repo).as_posix() for p in core._iter_source_files(repo)}
    assert listed == {"app.py"}


def test_non_utf8_subdirectory_prefix_does_not_raise(tmp_path, monkeypatch):
    # ``git rev-parse --show-prefix`` prints the raw bytes of the prefix, so a
    # strict text decode raised UnicodeDecodeError for a non-UTF-8 directory
    # name below the repo root and indexing that directory failed outright
    # (gptme/gptme-contrib#3582).
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    d = _repo(tmp_path / "repo")
    sub = Path(os.fsdecode(bytes(d) + b"/caf\xe9"))
    try:
        sub.mkdir()
    except (OSError, UnicodeEncodeError):
        pytest.skip("filesystem rejects non-UTF-8 names")
    (sub / "a.py").write_text("def f():\n    pass\n")
    assert [p.name for p in core._iter_source_files(sub)] == ["a.py"]
