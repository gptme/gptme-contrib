"""Tests for the file-size ratchet pre-commit hook."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts" / "precommit" / "validators"))

import file_size_ratchet as ratchet  # noqa: E402

THRESHOLD = 10


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # A GitHub pull-request run sets GITHUB_BASE_REF; the fixture repo has no
    # such remote branch, so the inherited value would hide the budget base.
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    monkeypatch.delenv("FILE_SIZE_RATCHET_BASE", raising=False)
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    return tmp_path


def write(path: str, lines: int, *, tracked: bool = True) -> str:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("x\n" * lines, encoding="utf-8")
    if tracked:
        subprocess.run(["git", "add", path], check=True)
    return path


def baseline(files: dict[str, int], **extra) -> dict:
    data = {"threshold": THRESHOLD, "exclude": [], "files": files, **extra}
    Path(ratchet.DEFAULT_BASELINE).write_text(json.dumps(data), encoding="utf-8")
    return data


def read_baseline() -> dict:
    data: dict = json.loads(Path(ratchet.DEFAULT_BASELINE).read_text(encoding="utf-8"))
    return data


def test_new_file_under_limit_passes(repo):
    baseline({})
    assert ratchet.main([write("small.py", THRESHOLD - 1)]) == 0


def test_new_file_over_limit_fails(repo, capsys):
    baseline({})
    assert ratchet.main([write("big.py", THRESHOLD)]) == 1
    assert "big.py: 10 lines, at or over the 10-line limit" in capsys.readouterr().err


def test_listed_file_growing_fails(repo, capsys):
    baseline({"big.py": 15})
    assert ratchet.main([write("big.py", 16)]) == 1
    assert "grew from 15 to 16" in capsys.readouterr().err
    assert read_baseline()["files"] == {"big.py": 15}


def test_growth_warn_reports_without_failing(repo, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    baseline({"big.py": 15})
    assert ratchet.main(["--growth=warn", write("big.py", 16)]) == 0
    out = capsys.readouterr().out
    assert "warning: big.py: grew from 15 to 16 lines" in out
    assert "::warning" not in out
    # Warning about growth does not raise the ceiling.
    assert read_baseline()["files"] == {"big.py": 15}


def test_growth_warn_annotates_on_github_actions(repo, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    baseline({"a,b%.py": 15})
    assert ratchet.main(["--growth=warn", write("a,b%.py", 16)]) == 0
    out = capsys.readouterr().out
    assert "::warning file=a%2Cb%25.py,title=File-size ratchet::grew from 15" in out


def test_growth_warn_still_fails_new_oversized_files(repo, capsys):
    baseline({"big.py": 15})
    paths = [write("big.py", 16), write("new.py", THRESHOLD)]
    assert ratchet.main(["--growth=warn", *paths]) == 1
    err = capsys.readouterr().err
    assert "new.py: 10 lines, at or over the 10-line limit" in err
    assert "big.py" not in err


def test_growth_warn_still_requires_staging_a_lowered_baseline(repo):
    baseline({"big.py": 15})
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    path = write("big.py", 12)
    assert ratchet.main(["--growth=warn", path]) == 1
    assert read_baseline()["files"] == {"big.py": 12}
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    assert ratchet.main(["--growth=warn", path]) == 0


def test_listed_file_at_size_passes_unchanged(repo):
    baseline({"big.py": 15})
    assert ratchet.main([write("big.py", 15)]) == 0
    assert read_baseline()["files"] == {"big.py": 15}


def test_shrinking_lowers_baseline_and_never_raises_it(repo):
    baseline({"big.py": 15})
    assert ratchet.main([write("big.py", 12)]) == 0
    assert read_baseline()["files"] == {"big.py": 12}
    # Growing back to the old size now fails: the ratchet only turns one way.
    assert ratchet.main([write("big.py", 15)]) == 1
    assert read_baseline()["files"] == {"big.py": 12}


@pytest.mark.parametrize("shrunk", [12, THRESHOLD - 1])
def test_shrink_fails_until_the_lowered_baseline_is_staged(repo, capsys, shrunk):
    baseline({"big.py": 15})
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    path = write("big.py", shrunk)
    assert ratchet.main([path]) == 1
    # A retry leaves the baseline file alone, but it is still not in the commit.
    assert ratchet.main([path]) == 1
    assert "staged copy is not lowered for big.py" in capsys.readouterr().err
    # Commits that do not touch the shrunk file are unaffected.
    assert ratchet.main([write("other.py", 1)]) == 0
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    assert ratchet.main([path]) == 0


@pytest.mark.parametrize("keep_file", [False, True])
def test_removal_fails_until_the_lowered_baseline_is_staged(repo, capsys, keep_file):
    path = write("gone.py", 15)
    baseline({path: 15})
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    cached = ["--cached"] if keep_file else []
    subprocess.run(["git", "rm", "-qf", *cached, path], check=True)
    # pre-commit does not pass deleted files, and a retry rewrites nothing.
    assert ratchet.main([]) == 1
    assert ratchet.main([]) == 1
    assert "staged copy is not lowered for gone.py" in capsys.readouterr().err
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    assert ratchet.main([]) == 0


def test_shrinking_under_limit_drops_entry(repo):
    baseline({"big.py": 15})
    assert ratchet.main([write("big.py", THRESHOLD - 1)]) == 0
    assert read_baseline()["files"] == {}


def test_deleted_file_entry_is_dropped(repo):
    baseline({"gone.py": 15, "big.py": 15})
    assert ratchet.main([write("big.py", 15)]) == 0
    assert read_baseline()["files"] == {"big.py": 15}


def test_sparse_checkout_missing_tracked_file_keeps_ceiling(repo):
    baseline({"big.py": 15})
    write("big.py", 15)
    subprocess.run(["git", "add", "big.py"], check=True)
    subprocess.run(["git", "update-index", "--skip-worktree", "big.py"], check=True)
    Path("big.py").unlink()
    assert ratchet.main([]) == 0
    assert read_baseline()["files"] == {"big.py": 15}


def test_index_deletion_drops_ceiling_even_with_working_copy(repo):
    baseline({"big.py": 15})
    write("big.py", 15)
    subprocess.run(["git", "rm", "--cached", "-f", "big.py"], check=True)
    assert Path("big.py").exists()
    assert ratchet.main([]) == 0
    assert read_baseline()["files"] == {}
    assert ratchet.main([write("big.py", 14)]) == 1


def test_unreadable_file_does_not_lower_ceiling(repo, monkeypatch, capsys):
    baseline({"big.py": 15})
    write("big.py", 15)
    original = Path.read_bytes

    def read_bytes(path):
        if path.name == "big.py":
            raise PermissionError("cannot read big.py")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert ratchet.main(["big.py"]) == 1
    assert read_baseline()["files"] == {"big.py": 15}
    assert "cannot read big.py" in capsys.readouterr().err


def test_hook_registrations_serialize_and_run_deletion_cleanup():
    import yaml

    shared = yaml.safe_load((REPO_ROOT / ".pre-commit-hooks.yaml").read_text())
    local = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text())
    hooks = [*shared, *(h for repo in local["repos"] for h in repo["hooks"])]
    ratchets = [h for h in hooks if h["id"] == "file-size-ratchet"]
    assert len(ratchets) == 2
    for hook in ratchets:
        assert hook.get("require_serial") is True
        assert hook.get("always_run") is True


def test_non_code_and_excluded_files_are_ignored(repo):
    baseline({}, exclude=["gen/*.py"])
    paths = [
        write("notes.md", 50),
        write("data.json", 50),
        write("gen/schema.py", 50),
        write("web/vendor/lib.js", 50),
        write("app.min.js", 50),
        write("generated/schema.py", 50),
        write("src/generated/schema.py", 50),
    ]
    assert ratchet.main(paths) == 0


def test_tests_are_ratcheted_like_code(repo):
    baseline({})
    assert ratchet.main([write("tests/test_huge.py", THRESHOLD)]) == 1


def test_no_baseline_uses_default_threshold(repo):
    assert ratchet.main(["--threshold", "10", write("big.py", 10)]) == 1
    assert ratchet.main(["--threshold", "10", write("ok.py", 9)]) == 0
    assert not Path(ratchet.DEFAULT_BASELINE).exists()


def test_init_records_tracked_oversized_files(repo):
    write("big.py", 12)
    write("small.py", 3)
    write("notes.md", 50)
    write("untracked.py", 50, tracked=False)
    subprocess.run(["git", "add", "big.py", "small.py", "notes.md"], check=True)
    assert ratchet.main(["--init", "--threshold", "10"]) == 0
    data = read_baseline()
    assert data["threshold"] == 10
    assert data["files"] == {"big.py": 12}
    # A second --init must not silently reset ceilings.
    assert ratchet.main(["--init"]) == 1


def test_malformed_baseline_fails(repo, capsys):
    Path(ratchet.DEFAULT_BASELINE).write_text('{"files": []}', encoding="utf-8")
    assert ratchet.main([write("big.py", 1)]) == 1
    assert "expected an object" in capsys.readouterr().err


MALFORMED = [
    ({"exclude": "generated/**"}, "'exclude' must be a list of strings"),
    ({"exclude": [1]}, "'exclude' must be a list of strings"),
    ({"exclude": None}, "'exclude' must be a list of strings"),
    ({"files": {"big.py": "2450"}}, "'files' entry 'big.py' must be an integer"),
    ({"files": {"big.py": None}}, "'files' entry 'big.py' must be an integer"),
    ({"files": {"big.py": True}}, "'files' entry 'big.py' must be an integer"),
    ({"threshold": "10"}, "'threshold' must be an integer"),
    ({"threshold": 10.5}, "'threshold' must be an integer"),
    ({"threshold": None}, "'threshold' must be an integer"),
    ({"threshold": True}, "'threshold' must be an integer"),
]


@pytest.mark.parametrize("growth", ["error", "warn", "budget", "off"])
@pytest.mark.parametrize(("bad", "message"), MALFORMED)
def test_mistyped_baseline_fails_closed(repo, capsys, growth, bad, message):
    data = {"threshold": THRESHOLD, "exclude": [], "files": {}, **bad}
    Path(ratchet.DEFAULT_BASELINE).write_text(json.dumps(data), encoding="utf-8")
    # Small enough to pass, so only the baseline itself can fail the run.
    assert ratchet.main([f"--growth={growth}", write("small.py", 1)]) == 1
    assert message in capsys.readouterr().err
    assert read_baseline() == data


def test_string_exclude_does_not_skip_a_new_oversized_file(repo, capsys):
    baseline({}, exclude="generated/**")
    assert ratchet.main([write("big.py", THRESHOLD)]) == 1
    assert "'exclude' must be a list of strings" in capsys.readouterr().err


@pytest.mark.parametrize(("bad", "message"), [*MALFORMED, ({"files": []}, "expected")])
def test_mistyped_staged_baseline_fails_closed(repo, capsys, bad, message):
    # The staged copy is what the commit records; fixing only the working copy
    # must not let it through.
    data = {"threshold": THRESHOLD, "exclude": [], "files": {}, **bad}
    Path(ratchet.DEFAULT_BASELINE).write_text(json.dumps(data), encoding="utf-8")
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    baseline({"big.py": 15})
    assert ratchet.main([write("big.py", 15)]) == 1
    err = capsys.readouterr().err
    assert "(staged copy)" in err
    assert message in err
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    assert ratchet.main(["big.py"]) == 0


def test_baseline_fields_are_optional(repo):
    Path(ratchet.DEFAULT_BASELINE).write_text("{}", encoding="utf-8")
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    assert ratchet.main([write("big.py", ratchet.DEFAULT_THRESHOLD - 1)]) == 0
    assert ratchet.main([write("big.py", ratchet.DEFAULT_THRESHOLD)]) == 1


def test_dot_slash_path_matches_its_baseline_entry(repo, capsys):
    baseline({"src/big.py": 15})
    write("src/big.py", 15)
    assert ratchet.main(["./src/big.py"]) == 0
    write("src/big.py", 16)
    assert ratchet.main(["./src/big.py", "src/big.py"]) == 1
    # Reported once, as growth of a listed file rather than as a new file.
    assert capsys.readouterr().err.count("src/big.py: grew from 15 to 16") == 1
    write("src/big.py", 12)
    assert ratchet.main(["./src/big.py"]) == 0
    assert read_baseline()["files"] == {"src/big.py": 12}


def test_dot_slash_shrink_still_requires_staging_the_baseline(repo, capsys):
    baseline({"big.py": 15})
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    write("big.py", 12)
    assert ratchet.main(["./big.py"]) == 1
    assert "staged copy is not lowered for big.py" in capsys.readouterr().err


def test_dot_slash_path_matches_excludes(repo):
    baseline({}, exclude=["gen/*.py"])
    paths = [write("gen/schema.py", 50), write("dist/app.js", 50)]
    assert ratchet.main([f"./{path}" for path in paths]) == 0


def test_dot_slash_budget_growth_is_measured_from_the_base(repo, capsys):
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    write("big.py", 18)
    assert ratchet.main([*BUDGET, "./big.py"]) == 0
    assert "grew by 3 lines (from 15 to 18)" in capsys.readouterr().out
    write("big.py", 19)
    assert ratchet.main([*BUDGET, "./big.py"]) == 1


def test_line_count_matches_codesize_rule(repo):
    Path("a.py").write_text(
        "one\ntwo", encoding="utf-8"
    )  # no trailing newline still counts
    Path("b.py").write_bytes(b"\x00binary\n")
    assert ratchet.count_lines(Path("a.py")) == 2
    assert ratchet.count_lines(Path("b.py")) == 0


def commit(message: str = "c") -> None:
    # The fixture repo must not run the developer's global hooks or signing.
    config = ["user.name=t", "user.email=t@t", "core.hooksPath=/dev/null"]
    config.append("commit.gpgsign=false")
    flags = [arg for item in config for arg in ("-c", item)]
    subprocess.run(["git", *flags, "commit", "-qm", message], check=True)


BUDGET = ["--growth=budget", "--budget=3", "--hard-stop=5", "--hard-stop-size=30"]


def test_budget_growth_within_budget_warns(repo, capsys):
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    assert ratchet.main([*BUDGET, write("big.py", 18)]) == 0
    assert "grew by 3 lines (from 15 to 18)" in capsys.readouterr().out
    assert read_baseline()["files"] == {"big.py": 15}


def test_budget_growth_over_budget_fails(repo, capsys):
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 1
    assert "over the 3-line budget" in capsys.readouterr().err


def test_budget_allows_more_growth_when_a_new_module_is_added(repo):
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    write("helpers.py", 6)  # at least the 4 lines big.py grows by
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 0


def test_budget_rejects_growth_larger_than_the_new_module(repo, capsys):
    # A token new file must not exempt an arbitrarily large growth.
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    write("helpers.py", 2)
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 1
    assert "new non-test files in this change add only 2 lines" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize(
    "new_test", ["tests/helpers.py", "test_big.py", "src/big.test.ts", "big_test.go"]
)
def test_budget_new_test_file_does_not_exempt_source_growth(repo, capsys, new_test):
    # Tests of a change are not code moved out of the source file.
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    write(new_test, 50)
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 1
    assert "new non-test files in this change add only 0 lines" in (
        capsys.readouterr().err
    )


def test_budget_new_test_file_exempts_test_file_growth(repo):
    # Splitting a test file into a new test module is still a move.
    path = "tests/test_big.py"
    baseline({path: 15})
    write(path, 15)
    commit()
    write("tests/test_more.py", 6)
    assert ratchet.main([*BUDGET, write(path, 19)]) == 0


def test_budget_hard_stop_ignores_the_new_module_exception(repo, capsys):
    baseline({"huge.py": 30})
    write("huge.py", 30)
    commit()
    write("helpers.py", 2)
    assert ratchet.main([*BUDGET, write("huge.py", 36)]) == 1
    assert "may grow by at most 5 lines" in capsys.readouterr().err


def test_budget_measures_growth_from_the_base_not_the_baseline(repo, capsys):
    # An earlier change grew big.py to 20 without raising the baseline.
    baseline({"big.py": 15})
    write("big.py", 20)
    commit()
    assert ratchet.main([*BUDGET, write("big.py", 21)]) == 0
    assert "grew by 1 lines (from 20 to 21)" in capsys.readouterr().out
    assert ratchet.main([*BUDGET, write("big.py", 20)]) == 0
    assert "grew" not in capsys.readouterr().out


def test_budget_uses_the_merge_base_of_base_ref(repo):
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    subprocess.run(["git", "branch", "-q", "trunk"], check=True)
    # Two commits on the branch, each within budget, add up to more than it.
    write("big.py", 17)
    commit()
    path = write("big.py", 19)
    assert ratchet.main([*BUDGET, path]) == 0  # vs HEAD: +2
    assert ratchet.main([*BUDGET, "--base=trunk", path]) == 1  # vs merge base: +4


def test_budget_reads_github_base_ref(repo, monkeypatch):
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/trunk", "HEAD"], check=True
    )
    write("big.py", 17)
    commit()
    path = write("big.py", 19)
    monkeypatch.setenv("GITHUB_BASE_REF", "trunk")
    assert ratchet.main([*BUDGET, path]) == 1


def test_budget_without_a_resolvable_base_fails_on_growth(repo, capsys):
    # A shallow checkout must not silently turn the budget into a warning.
    baseline({"big.py": 15})  # no commits: HEAD does not resolve
    assert ratchet.main([*BUDGET, write("big.py", 40)]) == 1
    captured = capsys.readouterr()
    assert "cannot resolve the growth base" in captured.out
    assert "the growth base could not be resolved" in captured.err


def test_budget_does_not_lower_the_baseline_above_the_base_size(repo, capsys):
    # The base has 12 lines while the baseline is stale at 15; trimming to 14
    # is growth relative to the base, so the baseline must not be rewritten --
    # and, with the baseline staged as in a real repo, must not fail the stale
    # check for an entry the run did not lower.
    baseline({"big.py": 15})
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    write("big.py", 12)
    commit()
    assert ratchet.main([*BUDGET, write("big.py", 14)]) == 0
    assert read_baseline()["files"] == {"big.py": 15}
    assert "staged copy is not lowered" not in capsys.readouterr().err


def test_budget_still_fails_new_oversized_files(repo, capsys):
    baseline({})
    commit_path = write("seed.py", 1)
    commit()
    assert ratchet.main([*BUDGET, commit_path, write("new.py", THRESHOLD)]) == 1
    assert "new.py: 10 lines" in capsys.readouterr().err


def test_growth_off_keeps_only_the_new_file_rule(repo, capsys):
    baseline({"big.py": 15})
    subprocess.run(["git", "add", ratchet.DEFAULT_BASELINE], check=True)
    # Growth passes, and a shrink needs no baseline edit.
    assert ratchet.main(["--growth=off", write("big.py", 40)]) == 0
    assert ratchet.main(["--growth=off", write("big.py", 12)]) == 0
    assert ratchet.main(["--growth=off", write("big.py", 5)]) == 0
    assert read_baseline()["files"] == {"big.py": 15}
    assert ratchet.main(["--growth=off", write("new.py", THRESHOLD)]) == 1
    assert "new.py: 10 lines" in capsys.readouterr().err


def test_budget_base_env_measures_a_pr_merge_commit(repo, monkeypatch):
    # CI checks out the PR merge commit; its first parent is the base tip.
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    write("big.py", 19)
    commit()
    path = write("big.py", 19)
    assert ratchet.main([*BUDGET, path]) == 0  # vs HEAD: no growth
    monkeypatch.setenv("FILE_SIZE_RATCHET_BASE", "HEAD^1")
    assert ratchet.main([*BUDGET, path]) == 1  # vs the base tip: +4


def test_budget_unresolved_base_does_not_lower_a_stale_baseline(repo, capsys):
    # No commit: HEAD does not resolve, so the budget falls back to the
    # baseline. Baseline 15 with a real base of 12 and current 14 is growth
    # relative to the base; lowering the baseline to 14 would hide it.
    baseline({"big.py": 15})
    assert ratchet.main([*BUDGET, write("big.py", 14)]) == 0
    assert read_baseline()["files"] == {"big.py": 15}
    captured = capsys.readouterr()
    assert "leaving the entry unchanged" in captured.out


@pytest.fixture
def branch(repo, monkeypatch):
    """A feature branch that already grew big.py (15 on master) by 2 lines."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    baseline({"big.py": 15})
    write("big.py", 15)
    commit()
    git("branch", "-M", "master")
    git("update-ref", "refs/remotes/origin/master", "HEAD")
    git("checkout", "-qb", "feature")
    write("big.py", 17)
    commit()


def git(*args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("checkout", "-qb", "another"),
        ("branch", "-M", "renamed"),
        ("update-ref", "refs/remotes/upstream/trunk", "HEAD"),
        ("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/trunk"),
    ],
)
def test_branch_git_helper_ignores_global_hooks(branch, repo, monkeypatch, args):
    hooks = repo / "global-hooks"
    hooks.mkdir()
    marker = repo / "hook-ran"
    for name in ("post-checkout", "reference-transaction"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    config = repo / "global-gitconfig"
    config.write_text(f"[core]\n\thooksPath = {hooks}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    git(*args)
    assert not marker.exists()


def test_budget_counts_earlier_commits_of_a_local_branch(branch, capsys):
    # 2 more lines are within the budget of 3, but the pull request adds 4.
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 1
    err = capsys.readouterr().err
    assert "grew by 4 lines (from 15 to 19) on this branch" in err
    assert "FILE_SIZE_RATCHET_BASE" in err


def test_budget_local_branch_over_budget_only_blocks_new_growth(branch):
    write("big.py", 20)
    commit()
    assert ratchet.main([*BUDGET, "big.py"]) == 0  # the commit leaves it alone
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 0  # or shrinks it
    assert ratchet.main([*BUDGET, write("big.py", 21)]) == 1


@pytest.mark.parametrize("state", ["default", "detached", "merging", "stacked", "ci"])
def test_budget_measures_other_local_commits_from_head(branch, monkeypatch, state):
    if state == "default":
        git("checkout", "-qB", "master")
    elif state == "detached":
        git("checkout", "-q", "--detach")
    elif state == "merging":
        # A plain file, as `git merge` leaves it: newer git's update-ref refuses it.
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True)
        Path(".git/MERGE_HEAD").write_text(head, encoding="utf-8")
    elif state == "stacked":
        monkeypatch.setenv("FILE_SIZE_RATCHET_BASE", "HEAD")
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 0
    assert ratchet.main([*BUDGET, write("big.py", 21)]) == 1


@pytest.mark.parametrize("diverged", [False, True])
def test_budget_ignores_growth_a_stale_fork_has_not_synced(branch, capsys, diverged):
    # origin is a fork that still has 15 lines; upstream/trunk already has 17.
    git("update-ref", "refs/remotes/upstream/trunk", "HEAD")
    git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/trunk")
    if diverged:
        git("checkout", "-qb", "upstream-tip")
        write("upstream.py", 1)
        commit()
        git("update-ref", "refs/remotes/upstream/trunk", "HEAD")
        git("checkout", "feature")
        write("big.py", 18)
        commit()
    base = ratchet.local_branch_base()
    assert base is not None
    assert ratchet.lines_at(base, "big.py") == 17
    assert ratchet.main([*BUDGET, write("big.py", 19)]) == 0
    assert "grew by 2 lines (from 17 to 19) on this branch" in capsys.readouterr().out
    assert ratchet.main([*BUDGET, write("big.py", 21)]) == 1


def test_budget_readded_file_compares_to_current_head(branch, capsys):
    git("rm", "big.py")
    commit("remove file")
    # Recreating a missing file really is growth of the current commit.
    assert ratchet.lines_at("HEAD", "big.py") is None
    assert ratchet.main([*BUDGET, write("big.py", 22)]) == 1
    capsys.readouterr()
    commit("recreate file")
    # Once recreation is committed, touching it without growth must pass.
    assert ratchet.lines_at("HEAD", "big.py") == 22
    assert ratchet.main([*BUDGET, write("big.py", 22)]) == 0
    assert "already over the limit" in capsys.readouterr().out


@pytest.mark.parametrize("override", ["env", "cli", "remote-head"])
def test_budget_unknown_remote_default_needs_metadata_or_override(
    branch, repo, monkeypatch, override
):
    # Reproduce `remote add upstream ... && fetch upstream`, not a hand-made HEAD.
    # Git 2.48+ records the remote's HEAD on fetch unless told not to; older git
    # ignores the setting and never records it.
    upstream = repo.parent / f"upstream-{override}.git"
    git("clone", "--bare", "--quiet", ".", str(upstream))
    git(f"--git-dir={upstream}", "branch", "-m", "feature", "trunk")
    git("remote", "add", "upstream", str(upstream))
    git("config", "remote.upstream.followRemoteHEAD", "never")
    git("fetch", "--quiet", "upstream")
    missing = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "refs/remotes/upstream/HEAD"],
        capture_output=True,
    )
    assert missing.returncode == 1
    write("big.py", 19)
    command = [sys.executable, str(Path(ratchet.__file__).resolve()), *BUDGET, "big.py"]
    # Accepted limitation: no metadata says trunk is the remote default. The hook
    # stays offline instead of treating arbitrary feature refs as default branches.
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    assert "grew by 4 lines" in result.stderr
    if override == "env":
        monkeypatch.setenv("FILE_SIZE_RATCHET_BASE", "upstream/trunk")
    elif override == "cli":
        command.append("--base=upstream/trunk")
    else:
        git("remote", "set-head", "upstream", "-a")
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "grew by 2 lines" in result.stdout
