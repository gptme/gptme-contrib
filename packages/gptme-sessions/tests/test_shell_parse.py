"""Tests for shell_parse — tree-sitter-bash heredoc and commit detection."""

import pytest

from gptme_sessions import shell_parse
from gptme_sessions.shell_dirs import command_repo_dir, shell_cwd_at
from gptme_sessions.shell_parse import (
    bash_heredoc_write_paths,
    has_git_commit_command,
    has_git_push_command,
)

# ---------------------------------------------------------------------------
# bash_heredoc_write_paths — heredoc write detection
# ---------------------------------------------------------------------------


class TestBashHeredocWritePaths:
    """Parametrised cases for bash_heredoc_write_paths."""

    def test_cat_redirect_then_heredoc(self):
        """cat > file <<EOF — basic case."""
        cmd = "cat > /journal/2026-09-29/session.md <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/journal/2026-09-29/session.md"]

    def test_cat_append_then_heredoc(self):
        """cat >> file <<EOF — append variant."""
        cmd = "cat >> /journal/2026-09-29/session.md <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/journal/2026-09-29/session.md"]

    def test_cat_heredoc_then_redirect(self):
        """cat <<'EOF' > file — heredoc comes before redirect."""
        cmd = "cat <<'EOF' > path/to/file.md\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["path/to/file.md"]

    def test_cat_heredoc_quoted_eof(self):
        """cat <<'EOF' > file with single-quoted marker."""
        cmd = "cat <<'EOF' >> /journal/notes.md\ncontent\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/journal/notes.md"]

    def test_cat_heredoc_double_quoted_marker(self):
        """cat <<\"EOF\" > file."""
        cmd = 'cat > out.txt <<"EOF"\ncontent\nEOF'
        assert bash_heredoc_write_paths(cmd) == ["out.txt"]

    def test_cat_heredoc_quoted_marker_before_redirect(self):
        """cat <<\"EOF\" > file — quoted marker with the redirect after it."""
        cmd = 'cat <<"EOF" > out.txt\ncontent\nEOF'
        assert bash_heredoc_write_paths(cmd) == ["out.txt"]

    def test_stderr_redirect_is_not_a_heredoc_write(self):
        """cat 2> err.log <<EOF — stderr redirect is not a stdout file write."""
        cmd = "cat 2> /tmp/err.log <<EOF\ncontent\nEOF"
        assert bash_heredoc_write_paths(cmd) == []

    def test_cat_indented_heredoc(self):
        """cat > file <<-EOF — dash-indented heredoc."""
        cmd = "cat > /tmp/worktrees/my-feature/result.md <<-EOF\nhello\n\tEOF"
        assert bash_heredoc_write_paths(cmd) == ["/tmp/worktrees/my-feature/result.md"]

    def test_tee_heredoc(self):
        """tee file <<EOF — tee feeds heredoc to a file."""
        cmd = "tee /tmp/worktrees/feature/notes.txt <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/tmp/worktrees/feature/notes.txt"]

    def test_tee_append_heredoc(self):
        """tee -a file <<EOF — tee with -a flag."""
        cmd = "tee -a /journal/2026/notes.md <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/journal/2026/notes.md"]

    def test_quoted_path(self):
        """cat > 'path/file.md' <<EOF — single-quoted path."""
        cmd = "cat >> '/journal/2026-09-29/session.md' <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/journal/2026-09-29/session.md"]

    def test_path_with_spaces(self):
        """cat > \"path with spaces/file.md\" <<EOF."""
        cmd = 'cat > "path with spaces/file.md" <<EOF\nhello\nEOF'
        assert bash_heredoc_write_paths(cmd) == ["path with spaces/file.md"]

    def test_no_heredoc_plain_redirect_excluded(self):
        """Plain redirect without heredoc is NOT a heredoc write."""
        cmd = "echo hello > /tmp/output.txt"
        # Not a heredoc-fed write, so not detected by this function
        assert bash_heredoc_write_paths(cmd) == []

    def test_dev_null_excluded(self):
        """/dev/null is excluded."""
        cmd = "cat > /dev/null <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == []

    def test_proc_excluded(self):
        """/proc/ paths are excluded."""
        cmd = "cat > /proc/self/fd/1 <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == []

    def test_tmp_paths_included(self):
        """/tmp/ paths are returned; callers decide whether to keep them."""
        cmd = "cat > /tmp/scratch.txt <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/tmp/scratch.txt"]

    def test_tmp_worktrees_included(self):
        """/tmp/worktrees/ paths are included (real feature work)."""
        cmd = "cat > /tmp/worktrees/my-feature/README.md <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/tmp/worktrees/my-feature/README.md"]

    def test_journal_path_included(self):
        """/journal/ paths are included; callers route them separately."""
        cmd = "cat > /home/bob/bob/journal/2026-09-29/notes.md <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/home/bob/bob/journal/2026-09-29/notes.md"]

    def test_variable_expansion_in_path_preserved(self):
        """${VAR} in a heredoc path is preserved so the caller can glob it.

        Regression: the tree-sitter concatenation handler used to keep only
        word/raw_string/command_substitution children, dropping ``expansion``
        (``${VAR}``) and mangling "/journal/${DATE}/x.md" into "/journal//x.md".
        The caller keys its glob branch on a literal "${", so the mangled path
        was silently dropped.
        """
        cmd = "cat > /journal/${DATE}/session.md <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["/journal/${DATE}/session.md"]

    def test_bare_variable_expansion_path_preserved(self):
        """A path that is exactly ${FILE} (no concatenation) is preserved."""
        cmd = "cat > ${FILE} <<EOF\nhello\nEOF"
        assert bash_heredoc_write_paths(cmd) == ["${FILE}"]

    def test_multiple_heredocs_in_pipeline(self):
        """Multiple heredoc writes in the same command string."""
        cmd = "cat > /journal/a.md <<EOF\nhello\nEOF\ncat > /journal/b.md <<EOF2\nworld\nEOF2"
        paths = bash_heredoc_write_paths(cmd)
        assert "/journal/a.md" in paths
        assert "/journal/b.md" in paths

    def test_no_heredoc_no_output(self):
        """Commands with no heredoc produce no paths."""
        assert bash_heredoc_write_paths("ls -la") == []
        assert bash_heredoc_write_paths("git status") == []
        assert bash_heredoc_write_paths("echo hello") == []

    def test_cat_plain_pipe_not_detected(self):
        """cat piped output (no heredoc) is not a heredoc write."""
        cmd = "cat /source/file.txt > /tmp/output.txt"
        # This is a plain redirect, not heredoc-fed.
        assert bash_heredoc_write_paths(cmd) == []

    def test_commit_cmd_in_heredoc_body_not_detected(self):
        """Heredoc body content with > chars doesn't produce false paths."""
        cmd = "cat > /journal/notes.md <<'EOF'\nif x > 0: print(x)\nEOF"
        # The `> 0` in the heredoc body should not be detected as a write
        assert bash_heredoc_write_paths(cmd) == ["/journal/notes.md"]


# ---------------------------------------------------------------------------
# has_git_commit_command
# ---------------------------------------------------------------------------


class TestHasGitCommitCommand:
    def test_git_commit(self):
        assert has_git_commit_command("git commit -m 'feat: add foo'") is True

    def test_git_commit_with_flags(self):
        assert has_git_commit_command("git commit -am 'fix: stuff'") is True

    def test_git_c_commit(self):
        assert has_git_commit_command("git -C /some/path commit -m 'msg'") is True

    def test_git_safe_commit(self):
        assert has_git_commit_command("git-safe-commit path1 path2 -m 'fix'") is True

    def test_git_commit_in_chain(self):
        assert has_git_commit_command("git add . && git commit -m 'chore: update'") is True

    def test_git_commit_in_if(self):
        assert has_git_commit_command("if true; then git commit -m 'x'; fi") is True

    def test_no_commit(self):
        assert has_git_commit_command("git push origin master") is False

    def test_git_log_not_commit(self):
        assert has_git_commit_command("git log --oneline -5") is False

    def test_commit_as_operand_not_detected(self):
        """`commit` as a path/grep operand is not a commit invocation.

        Regression: the tree-sitter path scanned all word args for "commit",
        so `git log commit` / `git log --grep commit` matched. The regex
        fallback anchored on the subcommand and did not.
        """
        assert has_git_commit_command("git log commit") is False
        assert has_git_commit_command("git log --grep commit") is False
        assert has_git_commit_command("git show commit") is False

    def test_git_c_value_option_commit(self):
        """`git -c key=val commit` is a commit (value-taking option before it)."""
        assert has_git_commit_command("git -c user.name=x commit -m 'm'") is True

    def test_git_diff_not_commit(self):
        assert has_git_commit_command("git diff --stat HEAD~1") is False

    def test_empty(self):
        assert has_git_commit_command("") is False

    def test_unrelated_command(self):
        assert has_git_commit_command("ls -la") is False


# ---------------------------------------------------------------------------
# has_git_push_command
# ---------------------------------------------------------------------------


class TestHasGitPushCommand:
    def test_git_push(self):
        assert has_git_push_command("git push origin master") is True

    def test_git_push_no_args(self):
        assert has_git_push_command("git push") is True

    def test_git_push_in_chain(self):
        assert has_git_push_command("git commit -m 'fix' && git push") is True

    def test_git_c_push(self):
        assert has_git_push_command("git -C /some/path push origin main") is True

    def test_no_push(self):
        assert has_git_push_command("git commit -m 'fix'") is False

    def test_git_pull_not_push(self):
        assert has_git_push_command("git pull --rebase") is False

    def test_push_as_operand_not_detected(self):
        """`push` as a grep/operand word is not a push invocation."""
        assert has_git_push_command("git log --grep push") is False

    def test_git_c_value_option_push(self):
        """`git -c key=val push` is a push."""
        assert has_git_push_command("git -c user.name=x push origin main") is True

    def test_empty(self):
        assert has_git_push_command("") is False


class TestCommandRepoDir:
    @pytest.fixture(autouse=True, params=[True, False], ids=["tree-sitter", "regex"])
    def parser(self, request, monkeypatch):
        if request.param and not shell_parse._TREE_SITTER_AVAILABLE:
            pytest.skip("tree-sitter-bash not installed")
        monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", request.param)

    """Which directory a commit/push command runs in."""

    @pytest.mark.parametrize(
        ("cmd", "cwd", "expected"),
        [
            ("git commit -m x", "/home/bob/bob", "/home/bob/bob"),
            ("cd /tmp/wt/gptme && git add . && git commit -m y", "/home/bob/bob", "/tmp/wt/gptme"),
            ("git -C ../gptme commit -m x", "/home/bob/bob", "/home/bob/gptme"),
            ('cd "/tmp/a b" && git commit -qm x && git push', "/c", "/tmp/a b"),
            ("cd /a && make && cd sub && git commit -m x", "/c", "/a/sub"),
            ("cd /a && git -C sub commit -m x", "/c", "/a/sub"),
            ("git -C /x log; cd /y && git commit -m z", "/c", "/y"),
            ("git push origin HEAD", "/repo", "/repo"),
            ("echo hi", "/c", "/c"),
            ("cd rel && git commit -m x", None, "rel"),
            # unknown cd target: a relative -C has no base, an absolute one still does
            ("cd $WT && git -C sub commit -m x", "/w", None),
            ('cd "$(mktemp -d)" && git -C sub commit -m x', "/w", None),
            ("cd $WT && git -C /abs/sub commit -m x", "/w", "/abs/sub"),
            ('git -C "$REPO" commit -m x', "/w", None),
            ("git -C '$x' commit -m y", "/w", "/w/$x"),
            ("cd $WT && git -C sub commit -m x", None, None),
            ('git -C "$REPO" commit -m x', None, None),
            ("git -C sub commit -m x", None, "sub"),
            # an unquoted substitution is split into words: the directory is unknown
            ("git -C $(cat dir) commit -m x", "/w", None),
            ("git -C $(cat dir) push origin HEAD", "/w", None),
            ("git -c a=b -C $(cat dir) commit -m x", "/w", None),
            ("git -C `cat dir` commit -m x", "/w", None),
            ("git --git-dir=$(cat dir) commit -m x", "/w", None),
            ("git --git-dir $(cat dir) push", "/w", None),
            ("git -c a=$(cat dir) commit -m x", "/w", None),
            ("timeout 60 git -C $(cat dir) commit -m x", "/w", None),
            ('git -c "a=$(pwd)" commit -m x', "/w", None),
            ("git -c 'a=$(pwd)' commit -m x", "/w", "/w"),
            ('git -C "$(cat dir)" push', "/w", None),
            ("git -C $(cat dir) status", "/w", "/w"),
            ("git -C $(cat dir) commit --dry-run", "/w", "/w"),
        ],
    )
    def test_command_repo_dir(self, cmd, cwd, expected):
        assert command_repo_dir(cmd, cwd) == expected

    @pytest.mark.parametrize(
        "cmd",
        [
            # A mention in a comment or a quoted string is not the call that runs;
            # the real commit is after the ``cd``.
            "# then git commit\ncd /b\ngit commit -am x",
            'echo "next: git commit"; cd /b && git commit -am x',
            # A line continuation or a preceding option before ``-C`` still applies.
            "git \\\n  -C /b commit -am x",
            "git -c commit.gpgsign=false -C /b commit -m x",
            "git -c a='b c' -C /b commit -m x",
            "git -C / -C b commit -m x",
            "git -C /b commit -C HEAD~1",
            # Every spelling of a cd that moves the shell.
            "cd -P /b && git commit -m x",
            "cd -- /b && git commit -m x",
            "builtin cd /b; git commit -m x",
            "{ cd /b; git commit -m x; }",
            "if true; then cd /b; git commit -m x; fi",
            "cd /b && timeout 60 git commit -m x",
            "env X=1 git -C /b commit -m x",
            # Text that looks like a cd moves nothing.
            "cd /b; echo 'then; cd /a'; git commit -m x",
            "cd /b # don't; cd /a\ngit commit -m x",
            "cd /b\ncat > n <<'EOF'\ncd /a\nEOF\ngit commit -m x",
            # A preview lands nothing, so its directory does not count.
            "git commit --dry-run; cd /b; git commit -m x",
            # Neither does a question about the git directory, or clearing it.
            "cd /b && git rev-parse --git-dir >/dev/null && git commit -m x",
            "unset GIT_DIR GIT_WORK_TREE; cd /b; git commit -m x",
        ],
    )
    def test_repo_dir_is_where_the_commit_runs(self, cmd):
        assert command_repo_dir(cmd, "/a") == "/b"

    @pytest.mark.parametrize(
        "cmd",
        [
            "pushd /b && git commit -m x",
            "cd - && git commit -m x",
            "GIT_DIR=/b/.git git commit -m x",
            "unset GIT_DIR; GIT_DIR=/b/.git git commit -m x",
            "unset X\nGIT_DIR=/b/.git git commit -m x",
            "git --work-tree /b -C /c push",
            "git --git-dir=/b/.git --work-tree=/b commit -m x",
            "env -C /b git commit -m x",
            "bash -c 'cd /b && git commit -m x'",
            'sh -c "git -C /b push"',
            "GIT_DIR=/b/.git git -c k='v w' -C /c commit -m x",
            "nohup git -C /b push",
            "bash -c 'cd /b && git commit -m x'; git commit -m y",
            "bash <<'EOF'\ncd $X\ngit commit -m x\nEOF",
        ],
    )
    def test_repo_dir_is_unknown_rather_than_guessed(self, cmd):
        assert command_repo_dir(cmd, "/a") is None

    def test_bare_cd_goes_home(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/u")
        assert command_repo_dir("cd && git commit -m x", "/a") == "/home/u"

    def test_repo_dir_unknown_with_two_candidate_dirs(self):
        # Two commits that run in different repositories: never guess one.
        assert command_repo_dir("cd /b && git commit -m x; cd /c && git commit -m y", "/a") is None
        # Two commits in the same repository resolve to that one directory.
        assert command_repo_dir("cd /b && git commit -m x; git commit -m y", "/a") == "/b"


def test_moved_names_still_import_from_shell_parse():
    assert shell_parse.command_repo_dir is command_repo_dir
    assert shell_parse.shell_cwd_at is shell_cwd_at
    assert not hasattr(shell_parse, "no_such_name")


class TestShellCwdAt:
    """shell_cwd_at applies the cds that execute before a given offset."""

    @pytest.mark.parametrize(
        ("cmd", "end", "expected"),
        [
            ("cd repo && cat > journal/a.md << 'EOF'\nx\nEOF", None, "/w/repo"),
            # A cd after the offset has not run yet at the redirect.
            ("cat > journal/a.md << 'EOF'\nx\nEOF\ncd repo", 30, "/w"),
            # A subshell that already closed does not move the parent shell.
            ("(cd sub && make) && cat > journal/a.md << 'EOF'\nx\nEOF", None, "/w"),
            # ... but a cd inside a still-open subshell does apply.
            ("(cd sub && cat > journal/a.md << 'EOF'\nx\nEOF", None, "/w/sub"),
            ("cd a && cd b && cat > journal/a.md << 'EOF'\nx\nEOF", None, "/w/a/b"),
            ("cd /abs && cat > journal/a.md << 'EOF'\nx\nEOF", None, "/abs"),
            ("echo hi", None, "/w"),
        ],
    )
    def test_shell_cwd_at(self, cmd, end, expected):
        assert shell_cwd_at(cmd, "/w", end) == expected

    def test_shell_cwd_at_without_cwd(self):
        assert shell_cwd_at("cd a && echo x", None) == "a"

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            # The analyzer cannot expand these targets: the directory is unknown.
            ('cd "$(git rev-parse --show-toplevel)" && echo x', None),
            ("cd $WT && echo x", None),
            ("cd ${WT}/sub && echo x", None),
            ("cd `pwd` && echo x", None),
            # Unquoted, the substitution is a span, but the cd is outside it.
            ("cd $(pwd) && echo x", None),
            ("cd $WT && cd sub && echo x", None),
            # An absolute cd makes it known again.
            ("cd $WT && cd /abs && cd sub && echo x", "/abs/sub"),
            # Single quotes keep a dollar sign literal.
            ("cd '$x' && echo x", "/w/$x"),
        ],
    )
    def test_shell_cwd_at_unexpanded_target(self, cmd, expected):
        assert shell_cwd_at(cmd, "/w") == expected


class TestQuotedAndSubshellForms:
    """Quoted arguments and subshells the parser used to mis-read."""

    @pytest.mark.parametrize(
        "cmd",
        [
            'git -C "dir with space" commit -m x',
            "git -C 'dir with space' commit -m x",
            'git -C "$REPO" commit -m x',
        ],
    )
    def test_quoted_c_value_commit(self, cmd):
        assert has_git_commit_command(cmd) is True

    def test_quoted_c_value_push(self):
        assert has_git_push_command('git -C "dir with space" push origin master') is True

    def test_quoted_c_value_log_is_not_commit(self):
        assert has_git_commit_command('git -C "a b" log --grep commit') is False

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ('grep -rn "git commit" docs/', False),
            ("rg 'git commit' tests/", False),
            ("echo git commit", False),
            ("git -c user.name=Bob commit -m x", True),
            ("cd repo && git commit -m x", True),
            ("git add . ; git-safe-commit f -m x", True),
            # Shapes the strict fallback dropped (review finding on #3348).
            ("if true; then git commit -m 'x'; fi", True),
            ("GIT_AUTHOR_NAME=x git commit -m y", True),
            ("timeout 60 git commit -m y", True),
            ("{ git commit -m y; }", True),
            ("  git commit -m y", True),
            ("echo then git-less commit", False),
            ("if git commit -m x; then git push; fi", True),
            ('GIT_AUTHOR_NAME="Bob B" git commit -m y', True),
            ("while git commit -m x; do :; done", True),
            # Separators and keywords inside quotes or after a backslash are
            # not command position (review finding on #3348, shell_parse.py:263).
            ('grep -E "git push|git commit" docs/', False),
            ("grep -rn 'x; git commit' .", False),
            ('git log --grep "do git commit"', False),
            ("echo then git commit", False),
            ("echo \\; git commit", False),
            ('cd x && git commit -m "a; b"', True),
            ('for f in a; do git commit -m "$f"; done', True),
            ("! git commit -m x", True),
            ('echo "it\\"s"; git commit -m y', True),
            # A quoted -C value with spaces is one token once masked.
            ('make && git -C "/a b" commit -m x', True),
            # Line continuation (the usual multi-line agent command shape).
            ("git add -A && \\\n  git commit -m x", True),
            ("git add -A \\\n  && git commit -m x", True),
            ("echo a \\\n  git commit", False),
            # `$(...)` inside double quotes executes, so it stays visible.
            ('echo "$(git commit -m x)"', True),
            ('echo "out: $(git commit -m "a; b")" done', True),
            ('echo "$(git log) git commit"', False),
        ],
    )
    def test_regex_fallback_is_command_position_aware(self, monkeypatch, cmd, expected):
        """Without tree-sitter the fallback must not match `git commit` inside arguments."""
        monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", False)
        assert has_git_commit_command(cmd) is expected

    @pytest.mark.parametrize(
        ("cmd", "cwd", "expected"),
        [
            # cd inside a subshell does not move the parent shell.
            ("(cd /x && make) && git commit -m y", "/repo", "/repo"),
            ("echo $(cd /x; pwd) && git commit -m y", "/repo", "/repo"),
            # A double-quoted $( … ) is still a subshell; single quotes are literal.
            ('echo "$(cd /x; pwd)" && git commit -m y', "/repo", "/repo"),
            ('echo "a $(cd /x; pwd) b" && cd /y && git commit -m y', "/repo", "/y"),
            ("echo '$(' && cd /x && git commit -m y", "/repo", "/x"),
            # ...but a commit inside the same subshell does run there.
            ("(cd /x && git commit -m y)", "/repo", "/x"),
            ("(cd /x && make) && cd /y && git commit -m y", "/repo", "/y"),
        ],
    )
    def test_subshell_cd_scope(self, cmd, cwd, expected):
        assert command_repo_dir(cmd, cwd) == expected


class TestHasPrCreateCommandTrimmerFileOperands:
    """Output trimmers must preserve stdin provenance, not read file operands."""

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            # Valid stdin-only trimmers
            ("safe-pr-create.sh --repo org/repo --title x | tail -3", True),
            ("safe-pr-create.sh --repo org/repo --title x | tail -n 5", True),
            ("safe-pr-create.sh --repo org/repo --title x | head --lines=5", True),
            ("safe-pr-create.sh --repo org/repo --title x | cat", True),
            ("safe-pr-create.sh --repo org/repo --title x | cat -n -", True),
            ("safe-pr-create.sh --repo org/repo --title x | cat -- -", True),
            # Output redirections on the trimmer still leave it reading stdin
            ("gh pr create --title x --body y | tail -3 2>/dev/null", True),
            ("gh pr create --title x --body y | tail -3 2> /dev/null", True),
            ("gh pr create --title x --body y | head -n 5 >>/tmp/out.log", True),
            ("gh pr create --title x --body y | cat > /tmp/out.log", True),
            ("gh pr create --title x --body y | tail -3 < saved-output.txt", False),
            ("gh pr create --title x --body y | cat 2>/dev/null<saved-output.txt", False),
            ("gh pr create --title x --body y | cat > /dev/null<saved-output.txt", False),
            ("gh pr create --title x --body y | tail -n 3<saved-output.txt", False),
            ("gh pr create --title x --body y | tail -3 saved.txt 2>/dev/null", False),
            # File operands break stdin provenance (P1 finding on #3348)
            ("safe-pr-create.sh --repo org/repo --title x | cat saved-output.txt", False),
            ("safe-pr-create.sh --repo org/repo --title x | cat - saved-output.txt", False),
            ("safe-pr-create.sh --repo org/repo --title x | cat -- saved-output.txt", False),
            ("safe-pr-create.sh --repo org/repo --title x | tail -3 saved-output.txt", False),
            ("safe-pr-create.sh --repo org/repo --title x | tail -n 3 saved-output.txt", False),
            ("safe-pr-create.sh --repo org/repo --title x | head -n 5 saved-output.txt", False),
            (
                "safe-pr-create.sh --repo org/repo --title x | head --lines=5 saved-output.txt",
                False,
            ),
            ("gh pr create --title x --body y | cat saved-output.txt", False),
            # Quoted/escaped `>` is a file operand, not a redirect (AI review on #3360)
            ("safe-pr-create.sh --repo org/repo --title x | cat '>prev-run.txt'", False),
            ('safe-pr-create.sh --repo org/repo --title x | cat ">prev-run.txt"', False),
            ("safe-pr-create.sh --repo org/repo --title x | tail -3 \\>prev.txt", False),
            ("safe-pr-create.sh --repo org/repo --title 'a b' | tail -3 2>/dev/null", True),
            # Adjacent quoted/unquoted pieces split differently under non-POSIX lexing
            ("gh pr create --title x --body y | cat '>'prev-run.txt", False),
        ],
    )
    def test_trimmer_stdin_provenance(self, cmd, expected):
        from gptme_sessions.shell_parse import has_pr_create_command

        assert has_pr_create_command(cmd) is expected


class TestHasPrCreateCommandContinuationsAndEnv:
    """Line continuations and ``NAME=value`` prefixes are still the final command."""

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ("bash /h/safe-pr-create.sh \\\n  --repo a/b --title x", True),
            ("gh pr create \\\n  --title x \\\n  --body y", True),
            ("SKIP=1 /h/safe-pr-create.sh --repo a/b", True),
            ("SKIP=1 GH_TOKEN=t bash /h/safe-pr-create.sh --repo a/b", True),
            ("cd /tmp/w && SKIP=1 gh pr create --fill", True),
            # Still rejected: a quoted mention followed by a lookup
            ("rg 'gh pr create' x ; gh pr list", False),
            # An escaped backslash before the newline leaves a real boundary;
            # joining the lines would hide the create inside `git add`.
            ("git add a\\\\\ngh pr create --fill", True),
            # A substitution in the assignment is a prior command
            ("X=$(gh pr list) gh pr create --fill", False),
            ('X="$(gh pr view 5 --json url -q .url >&2)" gh pr create --fill', False),
            ('SKIP=1 X="`cat url.txt >&2`" Y=2 gh pr create --fill', False),
            ("SKIP=1 gh pr create --dry-run", False),
            # Comments end at their newline, also after a backslash
            ("# it's ready\ngit push  # publish\ngh pr create --fill  # done", True),
            ("gh pr create --fill --title fix:#5", True),
            ("git push  # publish\ngh pr view --json url -q .url\ngh pr create --web", False),
            ("git push  # don't\ncat url.txt  # it's\ngh pr create --web", False),
            ("git push  # publish \\\ncat url.txt\ngh pr create --web", False),
            ("git push; # publish\ncat url.txt\ngh pr create --web", False),
            # Not a comment: the word goes on, or the # is quoted or escaped
            ("git push a#b; cat url.txt; gh pr create --web", False),
            ("git commit -m 'a # b' && cat url.txt && gh pr create --web", False),
            ("git add a\\ #b; cat url.txt\ngh pr create --web", False),
            ("gh pr list \\\n; gh pr create --fill", False),
        ],
    )
    def test_shapes(self, cmd, expected):
        from gptme_sessions.shell_parse import has_pr_create_command

        assert has_pr_create_command(cmd) is expected


class TestHasPrCreateCommandAfterGitSteps:
    """Steps that cannot print a PR URL line may precede the create."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "cd /tmp/w && git push -u fork fix/x && gh pr create --fill",
            "cd /tmp/w && git add a.py && git commit -m 'fix: x' && git push && gh pr create --fill",
            "git fetch origin && git rebase origin/master && git push && gh pr create --fill",
            'WT=/tmp/w\ncd "$WT"\ngit push -u origin fix/x\n/h/safe-pr-create.sh --repo a/b\n',
            'WT=/tmp/w; git -C "$WT" push 2>&1; gh pr create --fill',
            "cd /tmp/w && git branch --unset-upstream 2>/dev/null || true && git push && gh pr create",
            "cd /tmp/w && git remote -v && git push && gh pr create --fill",
            "git add -- a.py && git push --force-with-lease && gh pr create --fill",
        ],
    )
    def test_credited(self, cmd):
        from gptme_sessions.shell_parse import has_pr_create_command

        assert has_pr_create_command(cmd) is True

    @pytest.mark.parametrize(
        "cmd",
        [
            # These can print a saved or existing PR URL
            "git push && gh pr list --json url --jq '.[].url' && gh pr create --fill",
            "git log -1 --format=%b && gh pr create --fill",
            "git -C /tmp/w show HEAD:url.txt && gh pr create --fill",
            "git rebase -x 'gh pr view 5 --json url -q .url' HEAD~1 && gh pr create --web",
            "git rebase -fx 'gh pr view 5 --json url -q .url' HEAD~1 && gh pr create --web",
            "git fetch --upload-pack=/tmp/print-url /tmp/repo && gh pr create --fill",
            "git branch --format='%(contents)' && gh pr create --fill",
            # git accepts any unambiguous abbreviation of a long option
            "git branch --form='%(contents)' && gh pr create --fill",
            "git fetch --upload=/tmp/print-url /tmp/repo && gh pr create --fill",
            "git push --rec /tmp/print-url /tmp/repo && gh pr create --fill",
            "GIT_SSH_COMMAND=/tmp/print-url git fetch && gh pr create --fill",
            "git remote get-url p && gh pr create --fill",
            'X="$(gh pr view 5 --json url -q .url >&2)"; gh pr create --fill',
            'git commit -m "$(cat url.txt >&2)" && gh pr create --fill',
            "cd `cat dir.txt` && gh pr create --fill",
            "git push | tee url.txt && gh pr create --fill",
            "git push & cat url.txt; gh pr create --fill",
            "(git push; cat url.txt) && gh pr create --fill",
            "cd /tmp/w && cat url.txt && gh pr create --fill",
            # The create need not have run
            "git push || gh pr create --fill",
            "true || gh pr create --fill",
            # Still a lookup after the create, and still a dry run
            "git push && gh pr create --fill; gh pr view --json url --jq .url",
            "git push && gh pr create --dry-run",
        ],
    )
    def test_not_credited(self, cmd):
        from gptme_sessions.shell_parse import has_pr_create_command

        assert has_pr_create_command(cmd) is False

    def test_comment_in_backticks_does_not_hide_a_later_pipe(self):
        from gptme_sessions.shell_parse import has_pr_create_command

        # The comment ends at the closing backtick, so grep still filters the output.
        assert has_pr_create_command("gh pr create --title `date # x`") is True
        assert has_pr_create_command("gh pr create --title `date # x` | grep foo") is False


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    "command, commits, pushes",
    [
        ("git commit --dry-run", False, False),
        ("git -C /x commit -a --dry-run", False, False),
        ("git commit --help", False, False),
        ("git-safe-commit --help", False, False),
        ("git push --dry-run", False, False),
        ("git push -n origin master", False, False),
        ("git commit -n -m x", True, False),  # --no-verify
        ('git commit -m "support --dry-run"', True, False),
        ("git commit -m --help", True, False),
        ("git commit -m x -- --help", True, False),
        ("git commit --dry-run && git commit -m x", True, False),
        ("git commit -m x && git push --dry-run", True, False),
        ("git commit --dry-run; git push", False, True),
    ],
)
def test_previews_and_help_are_not_landings(monkeypatch, tree_sitter, command, commits, pushes):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    assert shell_parse.has_git_commit_command(command) is commits
    assert shell_parse.has_git_push_command(command) is pushes


@pytest.mark.parametrize(
    "command, expected",
    [
        ("gh pr create --fill && gh pr checks --watch", True),
        ("cat > b.md <<'EOF'\ntext\nEOF\ngh pr create --title t --body-file b.md", True),
        ("bash scripts/safe-pr-create.sh --title t", True),
        ("gh pr create --help", False),
        ("grep -rn 'gh pr create' docs/", False),
        ("cat > t.sh <<'EOF'\ngh pr create --fill\nEOF", False),
    ],
)
def test_runs_pr_create(command, expected):
    if not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    assert shell_parse.runs_pr_create(command) is expected


LANDINGS = ("git commit -m x", "git push origin main", "gh pr create --fill")


def _landings(command):
    return (
        shell_parse.has_git_commit_command(command),
        shell_parse.has_git_push_command(command),
        shell_parse.runs_pr_create(command),
    )


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("shell", ["bash", "sh -s", "sudo bash -e"])
@pytest.mark.parametrize("landing", LANDINGS)
def test_a_script_fed_to_a_shell_lands(monkeypatch, tree_sitter, shell, landing):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    command = f"{shell} <<'EOF'\nset -e\n{landing}\nEOF"
    assert _landings(command) == tuple(landing == each for each in LANDINGS)


@pytest.mark.parametrize("landing", LANDINGS)
def test_a_heredoc_line_that_starts_with_the_delimiter(landing):
    """tree-sitter-bash ends the heredoc there, so ``Erik`` ends ``<<'E'``."""
    if not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    after = f"cat > note.md <<'E'\nErik: Safari wasn't built.\nE\n{landing}"
    assert _landings(after) == tuple(landing == each for each in LANDINGS)
    in_the_text = f"cat > note.md <<'E'\nEvery fork needs\n{landing}\nE\nls"
    assert _landings(in_the_text) == (False, False, False)


@pytest.mark.parametrize("redirect", ["2>&1 | tail -3", ">/dev/null", "2>&1"])
def test_push_destination_is_never_a_redirect(monkeypatch, redirect):
    import gptme_sessions.shell_parse as shell_parse

    if shell_parse._TREE_SITTER_AVAILABLE:
        assert shell_parse.git_push_destination(f"git push -q {redirect}") == ""
        assert shell_parse.git_push_destination(f"git push -q origin main {redirect}") == "origin"
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", False)
    assert shell_parse.git_push_destination(f"git push -q {redirect}") is None


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize(
    "arguments, expected",
    [
        ("", []),
        ("-q origin main", ["main"]),
        ("-qu 'origin' \"main\"", ["main"]),
        ("-fq --force-with-lease=main origin HEAD:main", ["HEAD:main"]),
        ("-q -o ci.skip origin main", ["main"]),
        ("-qo ci.skip origin main", ["main"]),
        ("-qoci.skip origin main", ["main"]),
        ("-q '--push-option' ci.skip origin main", ["main"]),
        ("-q --push-option=ci.skip origin main", ["main"]),
        ("-q -- origin main", ["main"]),
        # Not a plain branch update, however it is written.
        ("-q origin --tags", None),
        ("-q origin '--tags'", None),
        ('-q origin "--tags"', None),
        ("-q origin \\--tags", None),
        ("-q origin --tag", None),
        ("-q origin '--delete' main", None),
        ("-qd origin main", None),
        ("-q origin '-d' main", None),
        ("-q --mirror origin", None),
        ("-q origin ':main'", None),
    ],
)
def test_push_refspecs_only_for_plain_branch_updates(arguments, expected):
    command = f"git push {arguments}"
    assert shell_parse.git_push_refspecs(command) == expected
    assert shell_parse.git_push_destination(command) == ("origin" if arguments else "")


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_abbreviated_preview_flags_land_nothing(monkeypatch, tree_sitter):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    assert not has_git_push_command("git push --dry origin main")
    assert not has_git_commit_command("git commit --dry-r")
    assert has_git_commit_command("git commit -m --dry")
    assert has_git_push_command("git push --del origin old")


@pytest.mark.parametrize("shell", ["bash", "sh", "zsh", "dash", "/bin/ksh"])
@pytest.mark.parametrize("tree_sitter", [True, False])
def test_pr_created_by_any_shell_script_argument(monkeypatch, shell, tree_sitter):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    assert shell_parse.runs_pr_create(f"{shell} -c 'gh pr create --fill'")
    assert not shell_parse.runs_pr_create(f"{shell} -c 'gh pr create --help'")


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("command", "written"),
    [
        # A reply that starts by quoting the reviewer (gptme/gptme-contrib#4161).
        (
            "gh pr comment 12 --body \"$(cat <<'EOF'\n> Should this be a list?\n\nYes.\nEOF\n)\"",
            [],
        ),
        ("cat <<'EOF'\n> quoted\nEOF", []),
        # A write inside text or a script that is only being written.
        ("cat > a.sh <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["a.sh"]),
        ("cat > a.md <<EOF\ncat > b.md <<X\nhi\nX\nEOF", ["a.md"]),
        ("python3 - <<'PY'\ncmd = '''cat > b.md <<X\nhi\nX'''\nPY", []),
        # A line that only starts with the delimiter does not end the body.
        ("cat > a.sh <<'E'\nEcho=1\ncat > b.md <<X\nhi\nX\nE", ["a.sh"]),
        # These do run.
        ("bash <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("\"bash\" <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("cat <<'EOF' | 'bash'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("cat <<'EOF' | bash\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        (
            "tee a.sh <<'EOF' | sudo sh -s 2>&1 | tail -3\ncat > b.md <<X\nhi\nX\nEOF",
            ["a.sh", "b.md"],
        ),
        ("bash -c \"$(cat <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)\"", ["b.md"]),
        ("result=$(bash <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)", ["b.md"]),
        (
            "gh pr comment 12 --body \"$(bash <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)\"",
            ["b.md"],
        ),
        (
            "bash <<EOF\ncat > doc.md <<'DOC'\n$(tee b.md <<X\nhi\nX\n)\nDOC\nEOF",
            ["b.md", "doc.md"],
        ),
        ('timeout 9 bash -e -lc "$(cat <<EOF\ncat > b.md <<X\nhi\nX\nEOF\n)"', ["b.md"]),
        ("eval \"$(cat <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)\"", ["b.md"]),
        ("git commit -c \"$(cat <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF\n)\"", []),
        ("bash -eo pipefail <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("bash -n <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", []),
        ("bash --norc <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("bash -o noexec <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", []),
        ("cat > bash <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["bash"]),
        ("time nohup /bin/bash <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("docker exec -i box sh <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("sudo bash \\\n  -e \\\n  -u <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        # The body starts after the whole command, continued lines included.
        ("cat <<'EOF' \\\n  > notes.md\nhi\nEOF", ["notes.md"]),
        ("cat <<'EOF' | \\\n  bash\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("tee a.md <<'EOF' \\\n  | sort \\\n  | wc -l\ncat > b.md <<X\nhi\nX\nEOF", ["a.md"]),
        ("cat > a.sh \\\n  <<'EOF' && bash a.sh\ncat > b.md <<X\nhi\nX\nEOF", ["a.sh", "b.md"]),
        ("cat > a.sh <<'EOF' \\\n  && bash a.sh\ncat > b.md <<X\nhi\nX\nEOF", ["a.sh", "b.md"]),
        ("cat \\\n  > a.sh \\\n  <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["a.sh"]),
        ("bash \\\n  <<'EOF'\ncat > b.md <<X\nhi\nX\nEOF", ["b.md"]),
        ("echo 'x \\\ny'\ncat > b.md <<EOF\nhi\nEOF", ["b.md"]),
        # A comment and an escaped backslash do not continue.
        ("# see <<EOF \\\ncat > b.md <<EOF\nhi\nEOF", ["b.md"]),
        ("cat > a.md <<'EOF' \\\\\ncat > b.md <<X\nhi\nX\nEOF", ["a.md"]),
        # A shell that is only mentioned runs nothing.
        (
            'gh pr comment 1 --title "Fix bash completion" --body "$(cat <<\'EOF\'\n'
            'cat > b.md <<X\nhi\nX\nEOF\n)"',
            [],
        ),
        (
            'gh pr comment 5 \\\n  --title "bash fix" \\\n  --body "$(cat <<\'EOF\'\n'
            'cat > b.md <<X\nhi\nX\nEOF\n)"',
            [],
        ),
        ("cat > a.md <<'EOF'  # for zsh users\ncat > b.md <<X\nhi\nX\nEOF", ["a.md"]),
        # A later shell may read the written script, but an unrelated one does not.
        ("cat > a.sh <<'EOF' && bash a.sh\ncat > b.md <<X\nhi\nX\nEOF", ["a.sh", "b.md"]),
        ("cat > a.sh <<'EOF'; echo ls | bash\ncat > b.md <<X\nhi\nX\nEOF", ["a.sh"]),
        ("cat > a.md <<EOF\n$(tee b.md <<X\nhi\nX\n)\nEOF", ["a.md", "b.md"]),
        ("cat > a.md <<'A'\nx\nA\ncat > b.md <<'B'\ny\nB", ["a.md", "b.md"]),
        ("cat <<A > a.md; cat <<B > b.md\nx\nA\ny\nB", ["a.md", "b.md"]),
        # `<<EOF` in a comment or a quoted string opens nothing.
        ("# write it with <<EOF\ncat > b.md <<EOF\nhi\nEOF", ["b.md"]),
        ("echo 'x <<EOF'\ncat > b.md <<EOF\nhi\nEOF", ["b.md"]),
        ("echo 'x\ny <<EOF'\ncat > b.md <<EOF\nhi\nEOF", ["b.md"]),
        ('echo "x <<EOF"\ncat > b.md <<EOF\nhi\nEOF', ["b.md"]),
        # Nor does a left shift.
        ("echo $((1<<2))\ncat > b.md <<EOF\nitems:\n2\nEOF", ["b.md"]),
        ("(( x = 1 << n ))\ncat > b.md <<EOF\nn\nEOF", ["b.md"]),
        ("echo $((1<<2)); cat > b.md <<EOF\n2\nEOF", ["b.md"]),
        # No closing line: not taken for a here-document.
        ("echo '1 << n'\ncat > b.md <<X\nhi\nX", ["b.md"]),
    ],
)
def test_only_heredocs_that_run_write_files(monkeypatch, tree_sitter, command, written):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    assert sorted(bash_heredoc_write_paths(command)) == written


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize(
    ("header", "tail", "runs"),
    [
        (" && bash a.sh", "", True),
        ("; /bin/sh ./a.sh", "", True),
        ("", "\nbash -e -o pipefail a.sh", True),
        ("", "\ncommand bash -- a.sh", True),
        ("", "\nresult=$(bash a.sh)", True),
        ("", '\nresult="$(echo "$(bash a.sh)")"', True),
        ("", "\nresult=`bash a.sh`", True),
        ("", "\n. ./a.sh", True),
        ("", "\nsource a.sh", True),
        ("", "\nchmod +x a.sh && ./a.sh", True),
        ("", "\nbash < a.sh", True),
        ("", "\nbash -e <'./a.sh' > log.txt", True),
        (" && sh <a.sh", "", True),
        ("", "\ncat a.sh | bash", True),
        # Copied, moved or passed on first, it still runs.
        ("", "\ncat a.sh | tee log | bash", True),
        ("", "\ncp a.sh run.sh && bash run.sh", True),
        ("", "\nmv a.sh run.sh; sh ./run.sh; cp run.sh a.sh", True),
        ("", "\nmkdir bin; cp a.sh bin/ && bash bin/a.sh", True),
        ("", "\ncat a.sh | tee log | wc -l", False),
        ("", "\ncp a.sh run.sh; cat run.sh", False),
        ("", "\necho 'exit 0' > c.sh; bash c.sh < a.sh", False),
        ("", "\nbash -c 'bash a.sh'", True),
        ("", "\ntimeout 9 bash -ec 'cd . && sh < a.sh'", True),
        ("", "\neval 'bash a.sh'", True),
        ("", "\nbash -c 'cat a.sh'", False),
        ("", "\nbash -c true a.sh", False),
        ("", "\nbash -nc 'bash a.sh'", False),
        ("", "\nbash -n < a.sh", False),
        ("", "\ncat a.sh | wc -l", False),
        ("", "\nwc -l < a.sh", False),
        ("", "\nbash -n a.sh", False),
        ("", "\ncat a.sh", False),
        ("", "\necho 'bash a.sh'", False),
        ("", "\ncat > doc.txt <<'DOC'\nbash a.sh\nDOC", False),
    ],
)
def test_written_script_executed_in_same_command(
    tmp_path, monkeypatch, tree_sitter, header, tail, runs
):
    """Use Bash's actual files as the oracle, including the consensus-gate input."""
    import shutil
    import subprocess

    from gptme_sessions.signals import extract_signals_cc

    if not shutil.which("bash"):
        pytest.skip("Bash is required for the execution oracle")
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    command = f"cat > a.sh <<'EOF'{header}\ncat > b.md <<X\nhi\nX\nEOF{tail}"
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "b.md").exists() is runs
    expected = ["a.sh", "b.md"] if runs else ["a.sh"]
    if "doc.txt" in tail:
        expected.append("doc.txt")
    assert sorted(bash_heredoc_write_paths(command)) == expected
    messages = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}],
            },
        }
    ]
    assert sorted(extract_signals_cc(messages)["file_writes"]) == expected


@pytest.mark.parametrize("tree_sitter", [True, False])
def test_other_script_on_same_header_does_not_run_data(monkeypatch, tree_sitter):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    command = (
        "cat > a.md <<'A'; cat > run.sh <<'B'\ncat > c.md <<X\nhi\nX\nA\necho hi\nB\nbash run.sh"
    )
    assert sorted(bash_heredoc_write_paths(command)) == ["a.md", "run.sh"]


@pytest.mark.parametrize("tree_sitter", [True, False])
@pytest.mark.parametrize("mention", ["bash a.sh", "$(bash a.sh)"])
def test_sibling_heredoc_mentions_do_not_execute_script(monkeypatch, tree_sitter, mention):
    if tree_sitter and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter is not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", tree_sitter)
    command = f"cat > a.sh <<'A'; cat > doc.md <<'B'\ncat > c.md <<X\nhi\nX\nA\n{mention}\nB"
    assert sorted(bash_heredoc_write_paths(command)) == ["a.sh", "doc.md"]
