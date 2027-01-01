"""Tests for warp-grep plugin."""

import shutil
import subprocess
from unittest.mock import patch

import pytest
from gptme_warp_grep.tools.warp_grep import (
    LocalProvider,
    _check_pcre_syntax,
    format_analyse_tree,
    format_tool_result,
    format_turn_message,
    parse_tool_calls,
    warp_grep_search,
)


class TestParseToolCalls:
    """Tests for parsing tool calls from model output."""

    def test_parse_grep(self):
        text = "<tool_call>grep 'authenticate' src/</tool_call>"
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "grep"
        assert calls[0].arguments == {"pattern": "authenticate", "path": "src/"}

    def test_parse_read_with_range(self):
        text = "<tool_call>read src/auth.py:10-50</tool_call>"
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "read"
        assert calls[0].arguments == {"path": "src/auth.py", "start": 10, "end": 50}

    def test_parse_read_without_range(self):
        text = "<tool_call>read src/main.py</tool_call>"
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "read"
        assert calls[0].arguments == {"path": "src/main.py"}

    def test_parse_analyse(self):
        text = "<tool_call>analyse src/api</tool_call>"
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "analyse"
        assert calls[0].arguments == {"path": "src/api"}

    def test_parse_analyse_with_pattern(self):
        text = '<tool_call>analyse . ".*\\.py$"</tool_call>'
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "analyse"
        assert calls[0].arguments == {"path": ".", "pattern": ".*\\.py$"}

    def test_parse_finish(self):
        text = "<tool_call>finish src/auth.py:1-15,25-50 src/types.py:1-30</tool_call>"
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "finish"
        files = calls[0].arguments["files"]
        assert len(files) == 2
        assert files[0] == {"path": "src/auth.py", "lines": [[1, 15], [25, 50]]}
        assert files[1] == {"path": "src/types.py", "lines": [[1, 30]]}

    def test_parse_finish_with_whole_files(self):
        """The prompt says small files can be returned in full."""
        calls = parse_tool_calls(
            "<tool_call>finish src/a.py src/b.py:3 c.md</tool_call>"
        )
        assert calls[0].arguments["files"] == [
            {"path": "src/a.py", "lines": []},
            {"path": "src/b.py", "lines": [[3, 3]]},
            {"path": "c.md", "lines": []},
        ]

    def test_parse_finish_with_spaces_after_commas(self):
        text = "<tool_call>finish a.py:1-15, 25-50, 60 b.py, 3d.py:7</tool_call>"
        assert parse_tool_calls(text)[0].arguments["files"] == [
            {"path": "a.py", "lines": [[1, 15], [25, 50], [60, 60]]},
            {"path": "b.py", "lines": []},
            {"path": "3d.py", "lines": [[7, 7]]},
        ]

    def test_parse_multiple_calls(self):
        text = """<think>
This is my reasoning.
</think>
<tool_call>grep 'auth' src/</tool_call>
<tool_call>grep 'login' src/</tool_call>
<tool_call>analyse src/api</tool_call>"""
        calls = parse_tool_calls(text)
        assert len(calls) == 3
        assert calls[0].name == "grep"
        assert calls[1].name == "grep"
        assert calls[2].name == "analyse"

    def test_removes_think_blocks(self):
        text = """<think>
Long reasoning here.
Multiple lines.
</think>
<tool_call>grep 'test' .</tool_call>"""
        calls = parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0].name == "grep"


class TestFormatFunctions:
    """Tests for formatting functions."""

    def test_format_tool_result(self):
        result = format_tool_result(
            "grep", {"pattern": "auth", "path": "src/"}, "src/auth.py:10:def auth():"
        )
        assert '<grep_output pattern="auth" path="src/">' in result
        assert "src/auth.py:10:def auth():" in result
        assert "</grep_output>" in result

    def test_format_turn_message_early(self):
        msg = format_turn_message(1, 4)
        assert "[Turn 1/4]" in msg
        assert "3 turns remaining" in msg

    def test_format_turn_message_last(self):
        msg = format_turn_message(4, 4)
        assert "[Turn 4/4]" in msg
        assert "LAST turn" in msg
        assert "MUST call finish" in msg

    def test_format_analyse_tree(self):
        entries = [
            {"name": "src", "path": "src", "type": "dir", "depth": 0},
            {"name": "main.py", "path": "src/main.py", "type": "file", "depth": 1},
            {"name": "utils", "path": "src/utils", "type": "dir", "depth": 1},
        ]
        result = format_analyse_tree(entries)
        assert "- [D] src" in result
        assert "  - [F] main.py" in result
        assert "  - [D] utils" in result

    def test_format_analyse_tree_error(self):
        entries = [
            {
                "name": ".",
                "path": ".",
                "type": "error",
                "depth": 0,
                "error": "Invalid regex pattern: unterminated character set at position 0",
            }
        ]
        result = format_analyse_tree(entries)
        assert "Invalid regex pattern" in result


class TestLocalProvider:
    """Tests for LocalProvider."""

    def test_grep_nonexistent_path(self, tmp_path):
        provider = LocalProvider(tmp_path)
        result = provider.grep("pattern", "nonexistent")
        assert "error" in result
        assert "not found" in result["error"].lower()

    def test_read_nonexistent_file(self, tmp_path):
        provider = LocalProvider(tmp_path)
        result = provider.read("nonexistent.py")
        assert "error" in result
        assert "not found" in result["error"].lower()

    def test_grep_invalid_pattern_is_an_error(self, tmp_path, monkeypatch):
        """An invalid pattern must not look like 'no matches' (git grep exits 128)."""
        (tmp_path / "app.py").write_text("x")
        provider = LocalProvider(tmp_path)

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=[], returncode=128, stdout="", stderr="fatal: invalid regexp"
            )

        monkeypatch.setattr("gptme_warp_grep.tools.warp_grep.subprocess.run", fake_run)
        result = provider.grep("[unclosed", ".")
        assert "error" in result
        assert "invalid regexp" in result["error"]
        # It must not claim the search ran and found nothing.
        assert result["error"].startswith("search failed, results unknown: ")
        assert "no matches" not in result["error"]

    def test_grep_reports_a_signal_killed_search(self, tmp_path, monkeypatch):
        """A child killed by a signal reports a negative code, not 0 or 1."""
        (tmp_path / "app.py").write_text("x")
        provider = LocalProvider(tmp_path)

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=[], returncode=-9, stdout="", stderr=""
            )

        monkeypatch.setattr("gptme_warp_grep.tools.warp_grep.subprocess.run", fake_run)
        result = provider.grep("zzz", ".")
        assert result["lines"] == []
        assert "search failed (exit -9)" in result["error"]
        assert result["error"].startswith("search failed, results unknown: ")

    def test_grep_caps_a_long_error(self, tmp_path, monkeypatch):
        """One 'Permission denied' line per unreadable entry must not flood the prompt."""
        (tmp_path / "app.py").write_text("x")
        provider = LocalProvider(tmp_path)
        stderr = "\n".join(f"rg: ./d{i}: Permission denied" for i in range(50))

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=[], returncode=2, stdout="", stderr=stderr
            )

        monkeypatch.setattr("gptme_warp_grep.tools.warp_grep.subprocess.run", fake_run)
        result = provider.grep("zzz", ".")
        assert "error" in result
        assert len(result["error"].splitlines()) == 21
        assert "... (30 more lines)" in result["error"]

    def test_grep_keeps_matches_when_rg_reports_a_walk_error(
        self, tmp_path, monkeypatch
    ):
        """ripgrep exits 2 for an unreadable file but can still print matches."""
        (tmp_path / "app.py").write_text("x")
        provider = LocalProvider(tmp_path)

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=[],
                returncode=2,
                stdout="app.py:1:def hello():\n",
                stderr="rg: ./secret: Permission denied",
            )

        monkeypatch.setattr("gptme_warp_grep.tools.warp_grep.subprocess.run", fake_run)
        result = provider.grep("def", ".")
        # The match is kept, but the result says the search did not complete.
        assert result["lines"] == ["app.py:1:def hello():"]
        assert result["error"].startswith("search incomplete: ")
        assert "Permission denied" in result["error"]

    def test_grep_no_match_is_not_an_error(self, tmp_path, monkeypatch):
        """Exit 1 means 'no matches' for both git grep and ripgrep."""
        (tmp_path / "app.py").write_text("x")
        provider = LocalProvider(tmp_path)

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr=""
            )

        monkeypatch.setattr("gptme_warp_grep.tools.warp_grep.subprocess.run", fake_run)
        result = provider.grep("zzz", ".")
        assert result == {"lines": []}

    @pytest.mark.skipif(
        not (shutil.which("rg") and shutil.which("git")),
        reason="runs the real rg and git grep binaries",
    )
    def test_grep_pattern_starting_with_a_dash_is_a_pattern(self, tmp_path):
        """'-> Result' is a regex, not an option (git grep exit 129, rg exit 2)."""
        (tmp_path / "app.py").write_text("def f() -> Result:\n    pass\n")
        provider = LocalProvider(tmp_path)
        provider._is_git_repo = False
        result = provider.grep("-> Result", ".")
        assert result.get("error") is None
        assert result["lines"] and "-> Result" in result["lines"][0]

        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        git_provider = LocalProvider(tmp_path)
        assert git_provider._is_git_repo
        result = git_provider.grep("-> Result", ".")
        assert result.get("error") is None
        assert result["lines"] == ["app.py:1:def f() -> Result:"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize(
        "pattern, lines",
        [
            ("def load|def save", [1, 2]),
            ("def (load|save)", [1, 2]),
            (r"def \w+_all", [3]),
            (r"v\d+", [1]),
            (r"v[\d.]+'", [1]),
            (r"def [\w]+_all\(\)[\s:]", [3]),
            (r"def [[:alpha:]\d]+_all", [3]),
            (r"load\(", [1]),
            ("load(", None),
        ],
    )
    @pytest.mark.parametrize("perl_regexes", [True, False])
    def test_grep_in_git_reads_ripgrep_patterns(
        self, tmp_path, monkeypatch, pattern, lines, perl_regexes
    ):
        (tmp_path / "app.py").write_text(
            "def load(): 'v12'\ndef save(): ...\ndef drop_all(): ...\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)

        if perl_regexes:
            probe = subprocess.run(
                ["git", "grep", "-P", "def"], cwd=tmp_path, capture_output=True
            )
            if probe.returncode:
                pytest.skip("this git was built without Perl regexes")
        else:
            real_run = subprocess.run

            def without_pcre(cmd, **kwargs):
                if "-P" in cmd:
                    error = (
                        "fatal: cannot use Perl-compatible regexes "
                        "when not compiled with USE_LIBPCRE"
                    )
                    return subprocess.CompletedProcess(cmd, 128, "", error)
                return real_run(cmd, **kwargs)

            monkeypatch.setattr(
                "gptme_warp_grep.tools.warp_grep.subprocess.run", without_pcre
            )

        result = LocalProvider(tmp_path).grep(pattern, ".")
        if lines is None:
            assert result["error"].startswith("search failed")
            assert "USE_LIBPCRE" not in result["error"]
        else:
            assert "error" not in result
            assert [int(line.split(":")[1]) for line in result["lines"]] == lines

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize(
        "pattern, expected_lines",
        [(r"foo\D", [1, 2]), (r"^\t", [4]), (r"[\S]", [1, 2, 3, 4, 5])],
    )
    @pytest.mark.parametrize(
        "pcre_error",
        [
            None,
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    def test_grep_does_not_silently_change_unsupported_escapes(
        self, tmp_path, monkeypatch, pattern, expected_lines, pcre_error
    ):
        (tmp_path / "app.py").write_text("fooD\nfoo!\ntab\n\tindented\nS\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run
        if pcre_error is None:
            probe = real_run(
                ["git", "grep", "-P", "foo"], cwd=tmp_path, capture_output=True
            )
            if probe.returncode:
                pytest.skip("this git was built without Perl regexes")

        def failed_pcre(cmd, **kwargs):
            if "-P" in cmd and pcre_error is not None:
                return subprocess.CompletedProcess(cmd, 128, "", pcre_error)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep.subprocess.run", failed_pcre
        )
        result = LocalProvider(tmp_path).grep(pattern, ".")
        if pcre_error is None:
            assert "error" not in result
            assert [
                int(line.split(":")[1]) for line in result["lines"]
            ] == expected_lines
        else:
            assert result["lines"] == []
            assert result["error"].startswith("search failed, results unknown:")
            assert "unsupported escape" in result["error"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize(
        "pattern, expected_lines, supported",
        [
            (r"^a+?$", [2, 3], False),
            (r"^a*?$", [1, 2, 3], False),
            (r"^a??$", [1, 2], False),
            (r"^a{1,2}?$", [2, 3], False),
            (r"^a++a$", [], False),
            (r"^a[+?]+$", [6], True),
            (r"^a\+?$", [2, 6], True),
        ],
    )
    @pytest.mark.parametrize(
        "pcre_error",
        [
            None,
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    def test_grep_does_not_reinterpret_quantifier_modifiers(
        self, tmp_path, monkeypatch, pattern, expected_lines, supported, pcre_error
    ):
        (tmp_path / "app.py").write_text("\na\naa\na+a\n+?\na+\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run
        if pcre_error is None:
            probe = real_run(
                ["git", "grep", "-P", "a"], cwd=tmp_path, capture_output=True
            )
            if probe.returncode:
                pytest.skip("this git was built without Perl regexes")

        def failed_pcre(cmd, **kwargs):
            if "-P" in cmd and pcre_error is not None:
                return subprocess.CompletedProcess(cmd, 128, "", pcre_error)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep.subprocess.run", failed_pcre
        )
        result = LocalProvider(tmp_path).grep(pattern, ".")
        if pcre_error is None or supported:
            assert "error" not in result
            assert [
                int(line.split(":")[1]) for line in result["lines"]
            ] == expected_lines
        else:
            assert result["lines"] == []
            assert result["error"].startswith("search failed, results unknown:")
            assert "unsupported quantifier modifier" in result["error"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize(
        "pattern, expected_lines",
        [
            (r"^[[]\d$", [1]),
            (r"^[[]\w$", [1, 3]),
            (r"^[[]\s$", [4]),
            (r"^[[^]\d$", [1, 5]),
            (r"^[]\d]\w$", [6, 7]),
            (r"^[^][]\d$", [5, 8]),
            (r"^[[[:alpha:]]\d$", [1, 8]),
        ],
    )
    @pytest.mark.parametrize(
        "pcre_error",
        [
            None,
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    def test_grep_preserves_class_boundaries(
        self, tmp_path, monkeypatch, pattern, expected_lines, pcre_error
    ):
        (tmp_path / "app.py").write_text("[5\n[0-9\n[a\n[ \n^5\n]a\n5a\na5\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run
        if pcre_error is None:
            probe = real_run(
                ["git", "grep", "-P", "5"], cwd=tmp_path, capture_output=True
            )
            if probe.returncode:
                pytest.skip("this git was built without Perl regexes")

        def failed_pcre(cmd, **kwargs):
            if "-P" in cmd and pcre_error is not None:
                return subprocess.CompletedProcess(cmd, 128, "", pcre_error)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep.subprocess.run", failed_pcre
        )
        result = LocalProvider(tmp_path).grep(pattern, ".")
        assert "error" not in result
        assert [int(line.split(":")[1]) for line in result["lines"]] == expected_lines

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize("pattern", [r"^[[.r.]]", r"^[[=a=]]"])
    def test_grep_rejects_posix_collation(self, tmp_path, pattern):
        (tmp_path / "app.py").write_text("root\naaa\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        result = LocalProvider(tmp_path).grep(pattern, ".")
        assert result["lines"] == []
        assert result["error"].startswith("search failed, results unknown:")
        assert "collating" in result["error"] or "collation" in result["error"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize("contents", ["v١٢\n", "v١٢\nv12\n"])
    @pytest.mark.parametrize(
        "pcre_error",
        [
            None,
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    def test_search_reports_fallback_class_limitations(
        self, tmp_path, monkeypatch, contents, pcre_error
    ):
        (tmp_path / "app.py").write_text(contents)
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run

        if pcre_error is None:
            probe = real_run(
                ["git", "grep", "-P", r"^v\d+$"],
                cwd=tmp_path,
                capture_output=True,
                text=True,
            )
            if probe.returncode or "v١٢" not in probe.stdout:
                pytest.skip("this git does not enable Unicode PCRE digit classes")

        def failed_pcre(cmd, **kwargs):
            if "-P" in cmd and pcre_error is not None:
                return subprocess.CompletedProcess(cmd, 128, "", pcre_error)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep.subprocess.run", failed_pcre
        )
        result = LocalProvider(tmp_path).grep(r"^v\d+$", ".")
        if pcre_error is None:
            assert "warning" not in result
            assert [
                line.split(":", 2)[2] for line in result["lines"]
            ] == contents.splitlines()
        else:
            assert "Unicode" in result["warning"]
            assert "incomplete" in result["warning"]
            assert [line.split(":", 2)[2] for line in result["lines"]] == [
                line for line in contents.splitlines() if line.isascii()
            ]
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            side_effect=[
                r"<tool_call>grep '^v\d+$' .</tool_call>",
                "<tool_call>finish app.py</tool_call>",
            ],
        ) as api:
            files = warp_grep_search(
                "find versions", repo_root=tmp_path, api_key="test"
            )
        feedback = next(
            m["content"]
            for m in api.call_args_list[1].args[0]
            if m["role"] == "user" and "<grep_output" in m["content"]
        )
        if pcre_error is None:
            assert "incomplete" not in feedback
        else:
            assert "Unicode" in feedback
            assert "incomplete" in feedback
        assert [f.path for f in files] == ["app.py"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize("contents", ["x\u00a0y\n", "x\u00a0y\nx y\n"])
    @pytest.mark.parametrize(
        "pcre_error",
        [
            None,
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    def test_search_reports_fallback_space_class_limitations(
        self, tmp_path, monkeypatch, contents, pcre_error
    ):
        # \s is locale-dependent in ERE ([[:space:]]); a Unicode space such as
        # NBSP may or may not match, so the result must be labelled incomplete
        # whatever this C library does, never authoritatively "absent".
        (tmp_path / "app.py").write_text(contents, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run

        if pcre_error is None:
            probe = real_run(
                ["git", "grep", "-P", r"^x\sy$"],
                cwd=tmp_path,
                capture_output=True,
                text=True,
            )
            if probe.returncode or "x\u00a0y" not in probe.stdout:
                pytest.skip("this git does not enable Unicode PCRE space classes")

        def failed_pcre(cmd, **kwargs):
            if "-P" in cmd and pcre_error is not None:
                return subprocess.CompletedProcess(cmd, 128, "", pcre_error)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep.subprocess.run", failed_pcre
        )
        result = LocalProvider(tmp_path).grep(r"^x\sy$", ".")
        found = [line.split(":", 2)[2] for line in result["lines"]]
        if pcre_error is None:
            assert "warning" not in result
            assert found == contents.splitlines()
        else:
            assert "incomplete" in result["warning"]
            assert "\\s" in result["warning"]
            # ASCII spaces always match; Unicode ones depend on the C library.
            assert [line for line in contents.splitlines() if line.isascii()] == [
                line for line in found if line.isascii()
            ]
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            side_effect=[
                r"<tool_call>grep '^x\sy$' .</tool_call>",
                "<tool_call>finish app.py</tool_call>",
            ],
        ) as api:
            files = warp_grep_search("find spaced", repo_root=tmp_path, api_key="test")
        feedback = next(
            m["content"]
            for m in api.call_args_list[1].args[0]
            if m["role"] == "user" and "<grep_output" in m["content"]
        )
        if pcre_error is None:
            assert "incomplete" not in feedback
        else:
            assert "incomplete" in feedback
            assert "\\s" in feedback
        assert [f.path for f in files] == ["app.py"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize("pattern", ["root)", "root)|original"])
    def test_grep_preserves_pcre_syntax_errors(self, tmp_path, pattern):
        (tmp_path / "app.py").write_text("root)\noriginal\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        primary = subprocess.run(
            ["git", "grep", "-P", "-e", pattern, "--", "."],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        if "USE_LIBPCRE" in primary.stderr:
            pytest.skip("this git was built without Perl regexes")
        assert primary.returncode > 1
        result = LocalProvider(tmp_path).grep(pattern, ".")
        assert result["lines"] == []
        assert result["error"].startswith("search failed, results unknown:")
        assert primary.stderr.strip() in result["error"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize("pattern", ["original", "root)|original"])
    @pytest.mark.parametrize(
        "engine_error",
        [
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    def test_grep_warns_when_ere_runs_an_unmodified_pattern(
        self, tmp_path, monkeypatch, pattern, engine_error
    ):
        (tmp_path / "app.py").write_text("original\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run

        def failed_pcre(cmd, **kwargs):
            if "-P" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", engine_error)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep.subprocess.run", failed_pcre
        )
        # No PCRE2 engine to ask: the fallback runs and says it could not check.
        monkeypatch.setattr(
            "gptme_warp_grep.tools.warp_grep._check_pcre_syntax",
            lambda pattern: ("unknown", ""),
        )
        result = LocalProvider(tmp_path).grep(pattern, ".")
        assert result["lines"] == ["app.py:1:original"]
        assert "PCRE syntax could not be validated" in result["warning"]
        assert "incomplete" in result["warning"]

    @staticmethod
    def _git_repo_without_pcre(tmp_path, monkeypatch, engine_error, validators=None):
        """A git repo whose `git grep -P` fails; other commands run for real.

        ``validators`` maps a command name to a (returncode, stderr) answer, or
        to None for "not installed". Unlisted commands run for real.
        """
        (tmp_path / "app.py").write_text("root)\noriginal\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        real_run = subprocess.run

        def run(cmd, **kwargs):
            if cmd[0] == "git" and "-P" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", engine_error)
            if cmd[0] in (validators or {}):
                answer = validators[cmd[0]]
                if answer is None:
                    raise FileNotFoundError(cmd[0])
                return subprocess.CompletedProcess(cmd, answer[0], "", answer[1])
            return real_run(cmd, **kwargs)

        monkeypatch.setattr("gptme_warp_grep.tools.warp_grep.subprocess.run", run)

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.skipif(
        _check_pcre_syntax("a") != ("valid", ""),
        reason="needs ripgrep built with PCRE2, or pcre2grep",
    )
    @pytest.mark.parametrize(
        "engine_error",
        [
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
            "fatal: pcre2_match failed with error code -22",
        ],
    )
    @pytest.mark.parametrize(
        "pattern, valid, lines",
        [
            ("root)|original", False, None),
            ("root)", False, None),
            ("(?<=a+)b", False, None),
            ("original", True, [2]),
            ("orig(inal)?", True, [2]),
            ("", True, [1, 2]),
            (r"^\w+$", True, [2]),
        ],
    )
    def test_grep_without_pcre_tells_invalid_patterns_from_results(
        self, tmp_path, monkeypatch, engine_error, pattern, valid, lines
    ):
        self._git_repo_without_pcre(tmp_path, monkeypatch, engine_error)
        result = LocalProvider(tmp_path).grep(pattern, ".")
        if not valid:
            assert result["lines"] == []
            assert result["error"].startswith(
                "search failed, results unknown: invalid PCRE pattern: "
            )
            assert "warning" not in result
        else:
            assert "error" not in result
            assert [int(line.split(":")[1]) for line in result["lines"]] == lines
            assert "valid PCRE" in result["warning"]
            assert "incomplete" in result["warning"]

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.skipif(
        _check_pcre_syntax("a") != ("valid", ""),
        reason="needs ripgrep built with PCRE2, or pcre2grep",
    )
    def test_search_loop_reports_invalid_pcre_without_pcre_git(
        self, tmp_path, monkeypatch
    ):
        self._git_repo_without_pcre(
            tmp_path,
            monkeypatch,
            "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE",
        )
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            side_effect=[
                "<tool_call>grep 'root)|original' .</tool_call>",
                "<tool_call>finish app.py</tool_call>",
            ],
        ) as api:
            warp_grep_search("find root", repo_root=tmp_path, api_key="test")
        feedback = next(
            m["content"]
            for m in api.call_args_list[1].args[0]
            if m["role"] == "user" and "<grep_output" in m["content"]
        )
        assert "invalid PCRE pattern" in feedback
        assert "app.py:" not in feedback
        assert "no matches" not in feedback

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize(
        "validators",
        [
            # rg built without PCRE2, pcre2grep not installed
            {
                "rg": (2, "PCRE2 is not available in this build of ripgrep"),
                "pcre2grep": None,
            },
            {"rg": None, "pcre2grep": None},
            # an engine that fails for some other reason says nothing
            {"rg": (2, "rg: IO error for operation on x: denied"), "pcre2grep": None},
            {"rg": (1, "something unexpected"), "pcre2grep": (127, "")},
        ],
    )
    def test_grep_without_any_pcre_engine_keeps_the_fallback(
        self, tmp_path, monkeypatch, validators
    ):
        self._git_repo_without_pcre(
            tmp_path,
            monkeypatch,
            "fatal: pcre2_match failed with error code -22",
            validators,
        )
        result = LocalProvider(tmp_path).grep("root)|original", ".")
        assert [int(line.split(":")[1]) for line in result["lines"]] == [1, 2]
        assert "PCRE syntax could not be validated" in result["warning"]
        assert "error" not in result

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    def test_grep_asks_pcre2grep_when_ripgrep_has_no_pcre2(self, tmp_path, monkeypatch):
        self._git_repo_without_pcre(
            tmp_path,
            monkeypatch,
            "fatal: pcre2_match failed with error code -22",
            {
                "rg": (2, "PCRE2 is not available in this build of ripgrep"),
                "pcre2grep": (
                    2,
                    # verbatim from pcre2grep 10.42
                    "pcre2grep: Error in command-line regex at offset 4: "
                    "unmatched closing parenthesis",
                ),
            },
        )
        result = LocalProvider(tmp_path).grep("root)|original", ".")
        assert result["lines"] == []
        assert "invalid PCRE pattern" in result["error"]
        assert "unmatched closing parenthesis" in result["error"]

    @pytest.mark.skipif(
        _check_pcre_syntax("a") != ("valid", ""),
        reason="needs ripgrep built with PCRE2, or pcre2grep",
    )
    @pytest.mark.parametrize(
        "pattern, status",
        [
            ("root)|original", "invalid"),
            ("(", "invalid"),
            ("-unmatched)", "invalid"),
            ("-x", "valid"),
            ("(?<name>a)\\k<name>", "valid"),
            ("", "valid"),
        ],
    )
    def test_check_pcre_syntax_asks_a_real_engine(self, pattern, status):
        assert _check_pcre_syntax(pattern)[0] == status

    @pytest.mark.skipif(not shutil.which("git"), reason="runs the real git grep")
    @pytest.mark.parametrize("pattern", ["a+{2}", "a{1,2}{2}"])
    def test_grep_rejects_stacked_interval_quantifiers(self, tmp_path, pattern):
        (tmp_path / "app.py").write_text("a\naa\naaaa\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
        result = LocalProvider(tmp_path).grep(pattern, ".")
        assert result["lines"] == []
        assert result["error"].startswith("search failed, results unknown:")
        assert "quantifier" in result["error"]

    @pytest.mark.parametrize("suffix", [".", ")", ";", "]", "'", '"', "`,"])
    @pytest.mark.parametrize("ranges", ["2-3", "1,3", "1, 3"])
    def test_search_finish_accepts_punctuation_after_ranges(
        self, tmp_path, suffix, ranges
    ):
        (tmp_path / "a.py").write_text("a1\na2\na3\n")
        (tmp_path / "b.py").write_text("b1\nb2\nb3\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish a.py:1-2 and b.py:{ranges}{suffix}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [f.path for f in files] == ["a.py", "b.py"]
        assert files[1].content.strip() == ("b2\nb3" if ranges == "2-3" else "b1\n\nb3")

    def test_finish_with_only_commas_between_files(self):
        calls = parse_tool_calls(
            "<tool_call>finish a.py:1-10,25,b.py:5-20,3d.py:7</tool_call>"
        )
        assert calls[0].arguments["files"] == [
            {"path": "a.py", "lines": [[1, 10], [25, 25]]},
            {"path": "b.py", "lines": [[5, 20]]},
            {"path": "3d.py", "lines": [[7, 7]]},
        ]

    @pytest.mark.parametrize(
        "spec, expected",
        [
            ("a.py,b.py:3", [("a.py", "a1\na2\na3"), ("b.py", "b3")]),
            ("a.py,b.py", [("a.py", "a1\na2\na3"), ("b.py", "b1\nb2\nb3")]),
            ("`a.py`,`b.py`:3", [("a.py", "a1\na2\na3"), ("b.py", "b3")]),
            ("a.py,2024", [("a.py", "a1\na2\na3"), ("2024", "year")]),
            ("a.py:1, 3,b.py", [("a.py", "a1\n\na3"), ("b.py", "b1\nb2\nb3")]),
            ("a.py:1 2024", [("a.py", "a1"), ("2024", "year")]),
        ],
    )
    def test_search_finish_with_whole_files_in_comma_lists(
        self, tmp_path, spec, expected
    ):
        (tmp_path / "a.py").write_text("a1\na2\na3\n")
        (tmp_path / "b.py").write_text("b1\nb2\nb3\n")
        (tmp_path / "2024").write_text("year\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == expected

    @pytest.mark.parametrize(
        "spec", ["`src/a,b.py`:1-3", "`src/a,b.py:1-3`", "`src/a,b.py`"]
    )
    def test_search_finish_with_quoted_comma_filename(self, tmp_path, spec):
        (tmp_path / "src").mkdir()
        (tmp_path / "src/a,b.py").write_text("a1\na2\na3\n")
        (tmp_path / "b.py").write_text("wrong file\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == [
            ("src/a,b.py", "a1\na2\na3")
        ]

    @pytest.mark.parametrize(
        "spec", ["src/a,b.py:1-3", "src/a,b.py", "src/a,b.py:2", "src/a,b.py."]
    )
    def test_search_finish_unquoted_literal_comma_name_is_ambiguous(
        self, tmp_path, spec
    ):
        """An unquoted name that is also a comma list must not pick either side."""
        (tmp_path / "src").mkdir()
        (tmp_path / "src/a,b.py").write_text("literal\n")
        (tmp_path / "src/a").write_text("a-list\n")
        (tmp_path / "b.py").write_text("unrelated root b\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [f.path for f in files] == ["src/a,b.py"]
        assert files[0].content.startswith("# Ambiguous finish entry")
        assert "`src/a,b.py`" in files[0].content
        for leaked in ("a-list", "unrelated root b"):
            assert leaked not in files[0].content

    @pytest.mark.parametrize(
        "spec, literal, independent",
        [
            ("a,b.py,c.py", "a,b.py", ["c.py"]),
            ("src/a,b.py,c.py:2", "src/a,b.py", ["c.py"]),
            ("x.py,a,b.py,c.py:2", "a,b.py", ["x.py", "c.py"]),
            ("x.py,src/a,b.py,c.py", "src/a,b.py", ["x.py", "c.py"]),
        ],
    )
    def test_search_finish_detects_literal_before_end_of_comma_run(
        self, tmp_path, spec, literal, independent
    ):
        (tmp_path / "src").mkdir()
        (tmp_path / literal).write_text("literal content\n", encoding="utf-8")
        for path in ("a", "src/a", "b.py", "c.py", "x.py"):
            (tmp_path / path).write_text(
                "list content\nsecond line\n", encoding="utf-8"
            )
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [f.path for f in files] == [literal, *independent]
        for file in files[1:]:
            expected = (
                "second line"
                if spec.endswith(f"{file.path}:2")
                else "list content\nsecond line"
            )
            assert file.content.strip() == expected
        assert files[0].content.startswith("# Ambiguous finish entry")
        assert f"`{literal}`" in files[0].content
        assert "list content" not in files[0].content
        assert "literal content" not in files[0].content

    @pytest.mark.parametrize(
        "spec, literals",
        [
            ("x.py:1,src/a,b.py:1-3,c.py", ["src/a,b.py"]),
            ("x.py:1,src/a,b.py:1,3,c.py", ["src/a,b.py"]),
            ("x.py:1,src/a,b.py:1, 3,c.py", ["src/a,b.py"]),
            ("x.py:1,a,b.py,c,d.py,c.py", ["a,b.py", "c,d.py"]),
            ("x.py:1,a,b.py,c.py,a,b.py", ["a,b.py"]),
            ("x.py:1,a,b.py,c.py", ["a,b.py", "a,b.py,c.py"]),
        ],
    )
    def test_search_finish_ambiguity_preserves_independent_comma_entries(
        self, tmp_path, spec, literals
    ):
        (tmp_path / "src").mkdir()
        for path in (*literals, "x.py", "c.py", "src/a", "a", "b.py", "c", "d.py"):
            (tmp_path / path).write_text(f"{path} one\n{path} two\n", encoding="utf-8")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert files[0].content.startswith("# Ambiguous finish entry")
        for literal in literals:
            assert f"`{literal}`" in files[0].content
        expected = [("x.py", "x.py one")]
        if "a,b.py,c.py" not in literals:
            expected.append(("c.py", "c.py one\nc.py two"))
        assert [(f.path, f.content.strip()) for f in files[1:]] == expected

    @pytest.mark.parametrize("name", ["b:2.py", "b:2.py:1", "b:2-3.py", "b:2x"])
    @pytest.mark.parametrize("literal_exists", [False, True])
    def test_search_finish_colon_digit_in_filename(
        self, tmp_path, name, literal_exists
    ):
        path = name.removesuffix(":1")
        (tmp_path / "a").write_text("first file\n", encoding="utf-8")
        (tmp_path / path).write_text("second file\n", encoding="utf-8")
        # A range-like prefix is not an alternative to the actual filename.
        (tmp_path / "a,b").write_text("wrong candidate\n", encoding="utf-8")
        if literal_exists:
            (tmp_path / f"a,{path}").write_text("literal file\n", encoding="utf-8")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish a,{name}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        if literal_exists:
            assert [f.path for f in files] == [f"a,{path}"]
            assert files[0].content.startswith("# Ambiguous finish entry")
            assert f"`a,{path}`" in files[0].content
        else:
            assert [(f.path, f.content.strip()) for f in files] == [
                ("a", "first file"),
                (path, "second file"),
            ]

    @pytest.mark.parametrize("suffix", list(".;:)]'\""))
    def test_search_finish_literal_name_preserves_final_punctuation(
        self, tmp_path, suffix
    ):
        literal = f"a,b{suffix}"
        for path in (literal, "a", f"b{suffix}"):
            (tmp_path / path).write_text("content\n", encoding="utf-8")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {literal}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [f.path for f in files] == [literal]
        assert files[0].content.startswith("# Ambiguous finish entry")

    def test_search_finish_ignores_unresolvable_literal_candidate(self, tmp_path):
        (tmp_path / "a,b.py").symlink_to("a,b.py")
        (tmp_path / "a").write_text("a content\n", encoding="utf-8")
        (tmp_path / "b.py").write_text("b content\n", encoding="utf-8")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value="<tool_call>finish a,b.py</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == [
            ("a", "a content"),
            ("b.py", "b content"),
        ]

    @pytest.mark.parametrize("spec", ["src/a,b.py:1-3", "`src/a,b.py`:1-3"])
    def test_search_finish_literal_only_requires_explicit_quoting(self, tmp_path, spec):
        """Existence checks signal ambiguity, never change the finish grammar."""
        (tmp_path / "src").mkdir()
        (tmp_path / "src/a,b.py").write_text("literal content\n", encoding="utf-8")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ) as api:
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        api.assert_called_once()
        assert [f.path for f in files] == ["src/a,b.py"]
        if spec.startswith("`"):
            assert files[0].content.strip() == "literal content"
        else:
            assert files[0].content.startswith("# Ambiguous finish entry")
            assert "`src/a,b.py`" in files[0].content
            assert "literal content" not in files[0].content

    def test_search_finish_ambiguity_preserves_prior_range_continuation(self, tmp_path):
        (tmp_path / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
        (tmp_path / "b,c.py").write_text("literal\n", encoding="utf-8")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value="<tool_call>finish a.py:1, 3,b,c.py</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        by_path = {f.path: f.content for f in files}
        assert by_path["a.py"] == "one\n\nthree\n"
        assert by_path["b,c.py"].startswith("# Ambiguous finish entry")

    def test_search_finish_ambiguity_leaves_other_entries_alone(self, tmp_path):
        (tmp_path / "a,b.py").write_text("literal\n")
        (tmp_path / "b.py").write_text("b1\nb2\n")
        (tmp_path / "c.py").write_text("c1\nc2\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value="<tool_call>finish c.py:2 a,b.py:1</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        by_path = {f.path: f.content for f in files}
        assert by_path["c.py"].strip() == "c2"
        assert by_path["a,b.py"].startswith("# Ambiguous finish entry")

    @pytest.mark.parametrize(
        "spec, expected",
        [
            # A comma list whose joined text names no file stays a list.
            ("src/a,b.py:1-3", [("b.py", "b1\nb2\nb3")]),
            # A space after the comma is a list separator, never a literal name.
            ("a.py, b.py:1", [("a.py", "a1\na2"), ("b.py", "b1")]),
            # Quoting always selects the literal name, ambiguity or not.
            ("`a,b.py`:1", [("a,b.py", "literal")]),
        ],
    )
    def test_search_finish_ambiguity_only_when_literal_exists(
        self, tmp_path, spec, expected
    ):
        (tmp_path / "a.py").write_text("a1\na2\n")
        (tmp_path / "b.py").write_text("b1\nb2\nb3\n")
        (tmp_path / "a,b.py").write_text("literal\nline2\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == expected

    @pytest.mark.parametrize("separator", [",,", ",,,"])
    @pytest.mark.parametrize("quoted", [False, True])
    def test_search_finish_consecutive_commas(self, tmp_path, separator, quoted):
        literal = f"a{separator}b.py"
        for name in ("a", "b.py", literal):
            (tmp_path / name).write_text(f"{name} content\n")
        spec = f"`{literal}`" if quoted else literal
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert len(files) == 1
        assert files[0].path == literal
        if quoted:
            assert files[0].content.strip() == f"{literal} content"
        else:
            assert files[0].content.startswith("# Ambiguous finish entry")

    @pytest.mark.parametrize(
        "spec, literal, independent",
        [
            ("a,b,", "a,b,", []),
            ("a,b,,", "a,b,", []),
            ("a,b,,", "a,b,,", []),
            ("a,b,,c", "a,b,", ["c"]),
            ("a,b, c", "a,b,", ["c"]),
            ("a,", "a,", []),
            ("x.py:2, a,b, c", "a,b,", ["x.py", "c"]),
            # A literal ending in commas may carry its own range suffix.
            ("a,b,:1-2", "a,b,", []),
            ("a,b,:1,2", "a,b,", []),
            ("a,b,:1, 3", "a,b,", []),
            ("a,b,:1,2, 3 c", "a,b,", ["c"]),
            ("a,b,,:1", "a,b,,", []),
            ("a,:1", "a,", []),
            ("a,b,:2 c", "a,b,", ["c"]),
            ("x.py:2,b,:1", "b,", ["x.py"]),
        ],
    )
    def test_search_finish_trailing_comma_literal_is_ambiguous(
        self, tmp_path, spec, literal, independent
    ):
        """A literal ending in commas must not be read as its split-side files."""
        for name in ("a", "b", "c", "x.py"):
            (tmp_path / name).write_text(f"{name} one\n{name} two\n")
        # Numeric names that must not leak as range continuations.
        for name in ("2", "3"):
            (tmp_path / name).write_text(f"{name} one\n")
        (tmp_path / literal).write_text("literal content\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ) as api:
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        api.assert_called_once()
        assert files[0].path == literal
        assert files[0].content.startswith("# Ambiguous finish entry")
        assert f"`{literal}`" in files[0].content
        for leaked in ("literal content", "a one", "b one", "2 one", "3 one"):
            assert leaked not in files[0].content
        expected = [
            (name, f"{name} two" if name == "x.py" else f"{name} one\n{name} two")
            for name in independent
        ]
        assert [(f.path, f.content.strip()) for f in files[1:]] == expected

    @pytest.mark.parametrize(
        "spec, expected",
        [
            # Quoting selects the literal name ending in commas.
            ("`a,b,`", [("a,b,", "literal content")]),
            ("`a,b,`:1", [("a,b,", "literal content")]),
            # Without a literal file the trailing comma is just a separator.
            ("a,b", [("a", "a content"), ("b", "b content")]),
            ("a.py:1, b:1,", [("a.py", "a.py content"), ("b", "b content")]),
            ("`a,b,`:1-2", [("a,b,", "literal content")]),
            ("a,b,:1", [("a", "a content"), ("b", "b content")]),
        ],
    )
    def test_search_finish_trailing_comma_selections(self, tmp_path, spec, expected):
        for name in ("a", "b", "a.py"):
            (tmp_path / name).write_text(f"{name} content\n")
        if "`" in spec:
            (tmp_path / "a,b,").write_text("literal content\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == expected

    @pytest.mark.parametrize("trailing", [",", ", "])
    def test_search_finish_bounds_trailing_comma_candidates(self, tmp_path, trailing):
        (tmp_path / "a").write_text("withheld\n")
        (tmp_path / "after.py").write_text("after\n")
        response = f"<tool_call>finish a{',' * 3000}{trailing}after.py</tool_call>"
        call = parse_tool_calls(response)[0]
        # Reject the oversized run before enumerating or probing its candidates.
        assert call.arguments["ambiguities"][0]["literals"] == []
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api", return_value=response
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert files[0].content.startswith("# Ambiguous finish entry: too many")
        assert "withheld" not in files[0].content
        # Only a file after a space is outside the oversized comma run.
        expected = [("after.py", "after")] if trailing == ", " else []
        assert [(f.path, f.content.strip()) for f in files[1:]] == expected

    @pytest.mark.parametrize("range_separator", [",", ", "])
    @pytest.mark.parametrize("count", [33, 40])
    def test_search_finish_bounds_unquoted_comma_ambiguity(
        self, tmp_path, count, range_separator
    ):
        names = [f"f{i:02}" for i in range(count)]
        run = ",".join(names)
        (tmp_path / "prior.py").write_text("one\ntwo\nthree\n")
        (tmp_path / "after.py").write_text("after\n")
        for name in (*names, run):
            (tmp_path / name).write_text("withheld\n")
        response = (
            f"<tool_call>finish prior.py:1{range_separator}3,{run} after.py</tool_call>"
        )
        call = parse_tool_calls(response)[0]
        # Reject the oversized run before enumerating or probing its candidates.
        assert call.arguments["ambiguities"][0]["literals"] == []
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api", return_value=response
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert len(files) == 3
        assert files[0].content.startswith("# Ambiguous finish entry")
        assert "too many" in files[0].content
        assert "spaces" in files[0].content
        assert [(f.path, f.content.strip()) for f in files[1:]] == [
            ("prior.py", "one\n\nthree"),
            ("after.py", "after"),
        ]

    @pytest.mark.parametrize("pattern", ["ranged", "pairs", "groups"])
    def test_search_finish_large_comma_lists_split_by_ranges(self, tmp_path, pattern):
        """A ranged entry ends every literal name, so long runs of them are fine."""
        count = 34 if pattern == "ranged" else 66
        names = [f"f{i:02}.py" for i in range(count)]
        for name in names:
            (tmp_path / name).write_text("".join(f"{name} {n}\n" for n in range(25)))
        if pattern == "ranged":
            ranged = set(names)
        elif pattern == "pairs":
            ranged = set(names[1::2])  # unranged,ranged,unranged,ranged,...
        else:
            ranged = set(names[31::32])  # 31 unranged then one ranged: 32 per group
        run = ",".join(f"{n}:1-20" if n in ranged else n for n in names)
        response = f"<tool_call>finish {run}</tool_call>"
        ambiguities = parse_tool_calls(response)[0].arguments.get("ambiguities", [])
        # Candidates are probed (none exists), not withheld behind the size limit.
        assert all("overflow_entries" not in a for a in ambiguities)
        assert bool(ambiguities) == (pattern != "ranged")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api", return_value=response
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        lines = {n: 20 if n in ranged else 25 for n in names}
        assert [(f.path, f.content.strip()) for f in files] == [
            (n, "\n".join(f"{n} {i}" for i in range(lines[n]))) for n in names
        ]

    @pytest.mark.parametrize("size", [32, 33])
    def test_search_finish_bounds_comma_names_between_ranges(self, tmp_path, size):
        """Only a segment that could form one name is counted and withheld."""
        names = [f"f{i:02}" for i in range(size)]
        segment = ",".join(names[:-1]) + f",{names[-1]}:1"
        for name in names:
            (tmp_path / name).write_text(f"{name} content\n")
        (tmp_path / "head.py").write_text("head\n")
        (tmp_path / "tail.py").write_text("tail\n")
        (tmp_path / "f00,f01").write_text("literal\n")
        response = f"<tool_call>finish head.py:1,{segment},tail.py:1</tool_call>"
        ambiguities = parse_tool_calls(response)[0].arguments["ambiguities"]
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api", return_value=response
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        if size == 32:
            assert all("overflow_entries" not in a for a in ambiguities)
            assert files[0].path == "f00,f01"
            assert "is either a comma-separated file list" in files[0].content
            # f00 and f01 are the ambiguous alternatives; every other file stays.
            assert [(f.path, f.content.strip()) for f in files[1:]] == [
                ("head.py", "head"),
                *[(n, f"{n} content") for n in names[2:]],
                ("tail.py", "tail"),
            ]
        else:
            assert [a["literals"] for a in ambiguities] == [[]]
            assert files[0].content.startswith("# Ambiguous finish entry")
            assert "too many" in files[0].content
            assert files[0].path == segment
            assert [(f.path, f.content.strip()) for f in files[1:]] == [
                ("head.py", "head"),
                ("tail.py", "tail"),
            ]

    def test_search_finish_comma_flood_withholds_only_its_segment(self, tmp_path):
        """The literal-name limit also stops at the ranged entries around it."""
        for name in ("head.py", "a", "b.py", "tail.py"):
            (tmp_path / name).write_text(f"{name} content\n")
        flood = f"a{',' * 3000}b.py:1"
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish head.py:1,{flood},tail.py:1</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert files[0].path == flood
        assert files[0].content.startswith("# Ambiguous finish entry: too many")
        assert [(f.path, f.content.strip()) for f in files[1:]] == [
            ("head.py", "head.py content"),
            ("tail.py", "tail.py content"),
        ]

    def test_search_finish_large_ranged_list_with_literal_span(self, tmp_path):
        names = [f"f{i:02}.py" for i in range(34)]
        for name in names:
            (tmp_path / name).write_text(f"{name} content\n")
        (tmp_path / "src").mkdir()
        (tmp_path / "src/a").write_text("a-list\n")
        (tmp_path / "src/a,b.py").write_text("literal\n")
        (tmp_path / "b.py").write_text("unrelated root b\n")
        run = ",".join(f"{n}:1" for n in names[:17])
        run += ",src/a,b.py:1,"
        run += ",".join(f"{n}:1" for n in names[17:])
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {run}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert files[0].path == "src/a,b.py"
        assert files[0].content.startswith("# Ambiguous finish entry")
        assert [(f.path, f.content.strip()) for f in files[1:]] == [
            (n, f"{n} content") for n in names
        ]

    @pytest.mark.parametrize("ranges", ["1-2", "1,2", "1, 3"])
    def test_search_finish_large_ranged_list_with_comma_ending_literal(
        self, tmp_path, ranges
    ):
        names = [f"f{i:02}.py" for i in range(34)]
        for name in (*names, "a", "b", "2", "3"):
            (tmp_path / name).write_text(f"{name} content\n")
        (tmp_path / "a,b,").write_text("literal\n")
        run = ",".join(f"{n}:1" for n in names[:17])
        run += f",a,b,:{ranges},"
        run += ",".join(f"{n}:1" for n in names[17:])
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {run}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert files[0].path == "a,b,"
        assert files[0].content.startswith("# Ambiguous finish entry")
        assert [(f.path, f.content.strip()) for f in files[1:]] == [
            (n, f"{n} content") for n in names
        ]

    @pytest.mark.parametrize("style", ["boundary", "spaces", "quoted", "ranges"])
    def test_search_finish_large_explicit_selections(self, tmp_path, style):
        count = 32 if style == "boundary" else 40
        names = [f"f{i:02}" for i in range(count)]
        for name in names:
            (tmp_path / name).write_text(f"{name} content\n")
        if style == "quoted":
            literal = ",".join(names)
            (tmp_path / literal).write_text("literal content\n")
            spec = f"`{literal}`"
            expected = [(literal, "literal content")]
        elif style == "ranges":
            (tmp_path / "lines.py").write_text("line\n" * count)
            spec = "lines.py:" + ",".join(str(i) for i in range(1, count + 1))
            expected = [("lines.py", "\n\n".join(["line"] * count))]
        else:
            spec = ("," if style == "boundary" else ", ").join(names)
            expected = [(name, f"{name} content") for name in names]
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == expected

    @pytest.mark.parametrize(
        "spec, literals",
        [
            ("src/a,b.py:1-3", ["src/a,b.py"]),
            ("x.py:1,src/a,b.py:1-3,c.py", ["src/a,b.py"]),
            ("a,b,c.py", ["a,b", "a,b,c.py", "b,c.py"]),
            ("a.py:1,3,b.py", []),
            # A name may end with commas taken from the separator after it.
            ("a.py, b.py", ["a.py,"]),
            ("a,b,", ["a,b", "a,b,", "b,"]),
            ("a,b,,c", ["a,b", "a,b,", "a,b,,c", "b,", "b,,c"]),
            # A range token after the commas is the range of a comma-ending name.
            ("a,b,:1-2", ["a,b", "a,b,:1-2", "a,b,", "b,:1-2", "b,"]),
            # A range suffix ends the name, and a quoted name is always literal.
            ("a.py:1,3,", []),
            ("a.py:1-2, b.py:2,", []),
            ("`a,b`,", []),
            ("`a,b.py`", []),
        ],
    )
    def test_parse_finish_reports_literal_comma_candidates(self, spec, literals):
        call = parse_tool_calls(f"<tool_call>finish {spec}</tool_call>")[0]
        found = [
            literal
            for ambiguity in call.arguments.get("ambiguities", [])
            for literal in ambiguity["literals"]
        ]
        assert found == literals

    @pytest.mark.parametrize(
        "spec", ["a.py:1, `2024`", "a.py:1,`2024`", "a.py:1, `2024`:2"]
    )
    def test_search_finish_keeps_quoted_numeric_files_after_ranges(
        self, tmp_path, spec
    ):
        (tmp_path / "a.py").write_text("a1\na2\n")
        (tmp_path / "2024").write_text("year1\nyear2\n")
        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            return_value=f"<tool_call>finish {spec}</tool_call>",
        ):
            files = warp_grep_search("find code", repo_root=tmp_path, api_key="test")
        assert [(f.path, f.content.strip()) for f in files] == [
            ("a.py", "a1"),
            ("2024", "year2" if spec.endswith(":2") else "year1\nyear2"),
        ]

    def test_finish_with_a_number_as_file_name(self):
        calls = parse_tool_calls("<tool_call>finish a.py, 2024</tool_call>")
        assert calls[0].arguments["files"] == [
            {"path": "a.py", "lines": []},
            {"path": "2024", "lines": []},
        ]

    def test_finish_returns_a_whole_file(self, tmp_path):
        (tmp_path / "small.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        (tmp_path / "big.py").write_text("x\n" * 600, encoding="utf-8")
        small, big = LocalProvider(tmp_path).resolve_finish_files(
            [{"path": "small.py", "lines": []}, {"path": "big.py", "lines": []}]
        )
        assert small.content == "a = 1\nb = 2"

        calls = parse_tool_calls(
            "<tool_call>finish `small.py` (the whole file)</tool_call>"
        )
        files = LocalProvider(tmp_path).resolve_finish_files(
            calls[0].arguments["files"]
        )
        assert [f.path for f in files] == ["small.py"]
        assert big.content.endswith("x\n... (100 more lines)")

    def test_read_file(self, tmp_path):
        # Create a test file
        test_file = tmp_path / "test.py"
        test_file.write_text("line1\nline2\nline3\n")

        provider = LocalProvider(tmp_path)
        result = provider.read("test.py")
        assert "lines" in result
        assert len(result["lines"]) == 3
        assert "1|line1" in result["lines"][0]

    def test_read_file_with_range(self, tmp_path):
        # Create a test file
        test_file = tmp_path / "test.py"
        test_file.write_text("line1\nline2\nline3\nline4\nline5\n")

        provider = LocalProvider(tmp_path)
        result = provider.read("test.py", start=2, end=4)
        assert "lines" in result
        assert len(result["lines"]) == 3
        assert "2|line2" in result["lines"][0]
        assert "4|line4" in result["lines"][2]

    def test_analyse_directory(self, tmp_path):
        # Create test structure
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "main.py").write_text("# main")
        (tmp_path / "tests").mkdir()
        (tmp_path / "README.md").write_text("# readme")

        provider = LocalProvider(tmp_path)
        entries = provider.analyse(".")

        names = [e["name"] for e in entries]
        assert "src" in names
        assert "tests" in names
        assert "README.md" in names

    def test_analyse_invalid_regex_pattern(self, tmp_path):
        (tmp_path / "main.py").write_text("# main")
        provider = LocalProvider(tmp_path)
        entries = provider.analyse(".", pattern="[unclosed")
        assert len(entries) == 1
        assert entries[0]["type"] == "error"
        assert "invalid regex" in entries[0]["error"].lower()

    def test_search_loop_handles_invalid_analyse_regex(self, tmp_path):
        (tmp_path / "app.py").write_text("def hello():\n    return 1\n")
        responses = [
            '<tool_call>analyse . "[unclosed"</tool_call>',
            "<tool_call>finish app.py:1-2</tool_call>",
        ]
        seen_messages: list[list[dict]] = []

        def fake_call_morph_api(messages, api_key):
            seen_messages.append(list(messages))
            return responses.pop(0)

        with patch(
            "gptme_warp_grep.tools.warp_grep._call_morph_api",
            side_effect=fake_call_morph_api,
        ):
            results = warp_grep_search("find hello", repo_root=tmp_path, api_key="test")

        assert len(results) == 1
        assert results[0].path == "app.py"
        assert len(seen_messages) == 2
        assert "invalid regex" in seen_messages[1][-1]["content"].lower()


class TestSecurityPathTraversal:
    """Test security: path traversal prevention."""

    def test_grep_path_traversal(self, tmp_path):
        """Grep should reject paths outside repo root."""
        provider = LocalProvider(tmp_path)
        result = provider.grep("test", "../../../etc/passwd")
        assert "error" in result
        assert "outside repository" in result["error"].lower()

    def test_read_path_traversal(self, tmp_path):
        """Read should reject paths outside repo root."""
        provider = LocalProvider(tmp_path)
        result = provider.read("../../../etc/passwd")
        assert "error" in result
        assert "outside repository" in result["error"].lower()

    def test_analyse_path_traversal(self, tmp_path):
        """Analyse should reject paths outside repo root."""
        provider = LocalProvider(tmp_path)
        result = provider.analyse("../../../etc")
        assert len(result) == 1
        assert "error" in result[0]

    def test_resolve_finish_files_path_traversal(self, tmp_path):
        """Resolve_finish_files should reject paths outside repo root."""
        provider = LocalProvider(tmp_path)
        files = [{"path": "../../../etc/passwd", "lines": [(1, 10)]}]
        result = provider.resolve_finish_files(files)
        assert len(result) == 1
        assert "outside repository" in result[0].content.lower()
