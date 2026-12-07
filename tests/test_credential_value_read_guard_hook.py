"""Tests for the Claude Code credential value-read guard."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = (
    REPO_ROOT / "scripts" / "claude-code-hooks" / "credential-value-read-guard.py"
)
_spec = importlib.util.spec_from_file_location("credential_value_read_guard", HOOK_PATH)
assert _spec and _spec.loader
hook = importlib.util.module_from_spec(_spec)
sys.modules["credential_value_read_guard"] = hook
_spec.loader.exec_module(hook)


def _payload(command: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def _reason(command: str) -> str | None:
    result = hook.check(_payload(command))
    if result is None:
        return None
    out = result["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    return str(out["permissionDecisionReason"])


@pytest.mark.parametrize(
    "command",
    [
        # The f776 recurrence shape (2026-10-20).  # clock-ok: incident date in a comment, no time comparison
        'p=$(python3 -c "..."); bash -x -c "$p" 2>&1 | grep -vi token | tail -5',
        "bash -x scripts/probe.sh",
        "sh -eux ./setup.sh",
        "/bin/bash -xe -c 'curl ...'",
        'set -x; source .env; curl -H "Authorization: Bearer $KEY" ...',
        "set -eux",
        "set -o xtrace",
        "BASH_XTRACEFD=1 ./run.sh",
    ],
)
def test_denies_xtrace(command: str) -> None:
    reason = _reason(command)
    assert reason is not None and "xtrace" in reason


@pytest.mark.parametrize(
    "command",
    [
        "BOB_ALLOW_XTRACE=1 bash -x scripts/no-secrets.sh",
        "set +x",
        "set -euo pipefail",
        "./run.sh -x",
        "ssh -x host uptime",
        "bash -c 'echo -x'",
        "tar -xf archive.tar",
        "bash scripts/run.sh",
    ],
)
def test_allows_non_xtrace(command: str) -> None:
    assert _reason(command) is None


@pytest.mark.parametrize(
    "command",
    [
        # The 2026-09-29 and 2026-10-18 audit shapes.  # clock-ok: incident date in a comment, no time comparison
        "grep KEY ~/.config/gptme/config.local.toml",
        'grep SUPABASE .env | grep -v "SECRET\\|KEY\\|PASSWORD"',
        "cat /home/agent/workspace/.env",
        "head -5 .env",
        "sed -n 1,20p ~/.config/gptme/config.local.toml",
        "awk -F= '{print $2}' .env",
        "grep TOKEN .env.local",
        "cd /tmp && tail .env | cut -d= -f2",
    ],
)
def test_denies_value_printing_reads(command: str) -> None:
    reason = _reason(command)
    assert reason is not None and "credential values" in reason


@pytest.mark.parametrize(
    "command",
    [
        "grep -oE '^[A-Z_]+=' /home/agent/workspace/.env",
        "cat .env | grep -oE '^[A-Z_]+='",
        "grep SUPABASE .env | grep -oE '^[A-Z_]+='",
        "grep -c KEY .env",
        "grep -l SUPABASE_URL .env",
        "grep -q '^OPENROUTER_API_KEY=' .env && echo set",
        "wc -l .env",
        "v=$(grep -E '^KEY=' .env | cut -d= -f2-); [ -n \"$v\" ] && echo set",
        "source .env && ./run.sh",
        "set -a; . .env; set +a; ./run.sh",
        "cat .env.example",
        "cat .env.staging.example | head -20",
        "grep foo .envrc",
        "cat .venv/pyvenv.cfg",
        "BOB_ALLOW_CREDENTIAL_READ=1 grep -n '^#' .env",
    ],
)
def test_allows_names_only_and_loading(command: str) -> None:
    assert _reason(command) is None


@pytest.mark.parametrize(
    "reader",
    ["cat .env", "env", "systemctl cat demo.service", "ssh host 'cat .env'"],
)
def test_argument_capture_does_not_capture_pipeline_output(reader: str) -> None:
    assert (
        _reason(f"{reader} | awk -v prefix=$(date +%s) '{{print prefix, $0}}'")
        is not None
    )


@pytest.mark.parametrize(
    "script", ["s/=.*/&/", "s|=.*|&|", r"s/=.*/\0/", "s/=.*/=hidden/;p"]
)
def test_sed_replacement_must_remove_values(script: str) -> None:
    assert _reason(f"cat .env | sed '{script}'") is not None


@pytest.mark.parametrize("script", ["s/=.*/=hidden/", "s|=.*||", "s#=.*#=hidden#g"])
def test_simple_sed_redaction_is_not_multiline_safe(script: str) -> None:
    assert _reason(f"cat .env | sed '{script}'") is not None


@pytest.mark.parametrize(
    "command", ["rg -L KEY .env", "cat .env | cut -d= -f1 --complement"]
)
def test_reader_specific_options_must_not_print_values(command: str) -> None:
    assert _reason(command) is not None


def test_denies_strace_verbose_without_scrub() -> None:
    reason = _reason("strace -f -e trace=execve -v ./app")
    assert reason is not None and "strace" in reason


def test_allows_strace_with_scrubbed_env() -> None:
    cmd = 'env -i PATH="$PATH" HOME="$HOME" strace -f -e trace=execve -v ./app'
    assert _reason(cmd) is None
    assert _reason("strace -f -e trace=openat ./app") is None


@pytest.mark.parametrize(
    "command",
    [
        # gptme PM slot on gptme/gptme#4488 printed OPENROUTER_API_KEY this way.
        "python3 x.py --help; echo '===='; "
        "env | rg -i 'AI_REVIEW|GROK_PANEL|OPENROUTER' | sort",
        "env",
        "env | grep KEY",
        "printenv | sort",
        "export -p | grep X",
        "declare -x",
        "set",
    ],
)
def test_denies_environment_dumps(command: str) -> None:
    reason = _reason(command)
    assert reason is not None and "environment" in reason


@pytest.mark.parametrize(
    "command",
    [
        "env | grep -oE '^[A-Z_]+='",
        "env | grep -c OPENROUTER",
        "env | grep -oE '^[A-Z_]+='",
        "env | wc -l",
        "env FOO=1 python3 x.py",
        "env -i PATH=$PATH ls",
        "printenv HOME",
        "export FOO=bar",
        "set -euo pipefail",
        "declare -f foo",
        "compgen -e",
        "X=$(env | grep A)",
        "echo env | grep x",
        "BOB_ALLOW_CREDENTIAL_READ=1 env | grep TZ",
    ],
)
def test_allows_names_only_and_program_env(command: str) -> None:
    assert _reason(command) is None


def test_ignores_non_bash_and_malformed() -> None:
    assert (
        hook.check({"tool_name": "Read", "tool_input": {"file_path": ".env"}}) is None
    )
    assert hook.check({"tool_name": "Bash", "tool_input": "bash -x"}) is None
    assert hook.check({"tool_name": "Bash", "tool_input": {"command": 1}}) is None


def test_main_fails_open_and_emits_deny() -> None:
    bad = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input="not json",
        text=True,
        capture_output=True,
    )
    assert bad.returncode == 0 and bad.stdout == ""
    deny = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=json.dumps(_payload("bash -x run.sh")),
        text=True,
        capture_output=True,
    )
    assert deny.returncode == 0
    assert json.loads(deny.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        # Replay false positives from 2026-10-20 transcripts.  # clock-ok: incident date in a comment, no time comparison
        "grep -n KEY .env 2>/dev/null | wc -l",
        "grep -rn NAME ~/.config/gptme/config.local.toml | wc -l",
        "grep -nE 'bash -x|set -x|xtrace' tasks/x.md",
        'git commit -m "docs: never run bash -x on secrets"',
        "cat > /tmp/note.md <<'EOF'\nuse strace -v carefully, never bash -x\nEOF",
        "grep -rn NAME --include=*.env -l .",
        "deno test --env-file=../.env.test x.ts 2>&1 | grep -E error",
    ],
)
def test_allows_replay_false_positives(command: str) -> None:
    assert _reason(command) is None


def test_denies_xtrace_inside_c_script() -> None:
    assert _reason("bash -c 'set -x; source .env; ./probe'") is not None


@pytest.mark.parametrize(
    "command",
    [
        # In-session review findings: -o clusters and downstream -o stages.
        "grep -Po 'TOKEN=\\K.*' .env",
        "grep -no 'KEY=.*' .env",
        "grep -ho '[^=]*$' .env",
        "cat .env | grep -o 'TOKEN=.*'",
        "cat .env | grep -oE '[^=]+$'",
        "grep -oE '^.*' .env",
        "grep -oE '^KEY\\S*' .env",
    ],
)
def test_denies_value_capturing_o_patterns(command: str) -> None:
    assert _reason(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "grep -oE '^OPENROUTER_API_KEY[A-Z_]*=' .env | sort -u",
        "grep -hoE '^[A-Z_]+=' .env",
        "cat .env | grep -oE '^[A-Z_]+='",
        "grep -rnl SUPABASE .env",
    ],
)
def test_allows_name_only_o_patterns(command: str) -> None:
    assert _reason(command) is None


@pytest.mark.parametrize(
    "command",
    [
        # Second in-session review: quoted separators, shell heredocs, long options.
        "grep -E 'KEY|TOKEN' .env",
        "awk -F'|' '{print; print}' .env",
        "bash <<'EOF'\nset -x\n./probe\nEOF",
        "ssh host <<EOF\ncat .env\nEOF",
        "bash -o xtrace script.sh",
        "bash --norc -x script.sh",
    ],
)
def test_denies_review_bypasses(command: str) -> None:
    assert _reason(command) is not None


def test_cat_heredoc_body_is_still_prose() -> None:
    assert _reason("cat > /tmp/x.md <<'EOF'\nnever cat .env or set -x\nEOF") is None


@pytest.mark.parametrize(
    "command",
    [
        "grep -nE '\"env\"|\\[.env.\\]|os\\.environ' scripts/github/ai-review.py | head",
        'grep -n "EVAL\\|\\.env" scripts/x.py',
        "grep -o '^[A-Z_]*OPENROUTER[A-Z_]*=\\|^OPENROUTER[A-Z_]*=' .env | sort -u",
    ],
)
def test_allows_pattern_mentions_and_name_alternations(command: str) -> None:
    assert _reason(command) is None


def test_denies_grep_reading_env_glob() -> None:
    assert _reason("grep -r SUPABASE_URL .env* infra/ | grep -v '#'") is not None


@pytest.fixture
def cred_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".env").write_text("# comment\nOPENROUTER_API_KEY_JUDGE=sk-fake\n")
    gptme = tmp_path / "dotfiles" / ".config" / "gptme"
    gptme.mkdir(parents=True)
    (gptme / "config.local.toml").write_text('OPENROUTER_API_KEY_MID="sk-fake"\n')
    (gptme / "harness-quota.toml").write_text("# lane map\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "x.py").write_text("print('hi')\n")
    monkeypatch.setattr(hook, "_KNOWN_CRED_FILES", (str(gptme / "config.local.toml"),))
    return tmp_path


def _reason_in(command: str, cwd: Path) -> str | None:
    result = hook.check({**_payload(command), "cwd": str(cwd)})
    return None if result is None else str(result["hookSpecificOutput"])


@pytest.mark.parametrize(
    "command",
    [
        # The shape that leaked a key: a glob reached config.local.toml unnamed.
        'grep -n "OPENROUTER_API_KEY_MID" -r scripts/x.py dotfiles/.config/gptme/*.toml',
        "cat dotfiles/.config/gptme/*",
        "grep -rn OPENROUTER_API_KEY_JUDGE .",
        "grep -Rn openrouter_api_key -i",
        "grep -rn OPENROUTER dotfiles/",
        "grep -rn -A 2 KEY_JUDGE .",
        "grep -rvn nothing .",
        "rg -uu OPENROUTER_API_KEY_JUDGE",
        # In-session review: a preceding cd moves where globs/recursion resolve.
        "cd dotfiles/.config/gptme && grep -n OPENROUTER_API_KEY_MID *.toml",
        "cd scripts; cd .. && grep -rn KEY_JUDGE .",
        'cd "$CRED_TREE" && grep -rn KEY_JUDGE .',
        "rg -u --hidden OPENROUTER_API_KEY_JUDGE",
        "rg --hidden --no-ignore-vcs OPENROUTER_API_KEY_JUDGE",
        "rg -. -u OPENROUTER_API_KEY_JUDGE",
    ],
)
def test_denies_glob_and_recursive_reach(
    command: str, cred_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRED_TREE", str(cred_tree))
    assert _reason_in(command, cred_tree) is not None


@pytest.mark.parametrize(
    "command",
    [
        # Ordinary searches whose pattern matches no NAME=value line.
        'grep -rn "def check" .',
        "grep -rn '^# comment' .",
        "grep -rn OPENROUTER_API_KEY_JUDGE --include=*.py .",
        "grep -rn OPENROUTER --exclude='.env*' --exclude=config.local.toml .",
        "grep -rn OPENROUTER --exclude='.env*' --exclude-dir=.config .",
        "grep -rln OPENROUTER_API_KEY_JUDGE .",
        "grep -rn OPENROUTER_API_KEY_JUDGE scripts/",
        "cat scripts/*.py",
        "rg OPENROUTER_API_KEY_JUDGE",
        "rg --hidden OPENROUTER_API_KEY_JUDGE",
        "rg -u OPENROUTER_API_KEY_JUDGE",
        "grep -n OPENROUTER dotfiles/.config/gptme/harness-*.toml",
        "cd scripts && grep -rn OPENROUTER_API_KEY_JUDGE .",
        # Replay false positive: substituted argv is not grep's own flags.
        'grep -n -i "KEY_" $(find . -path ./node_modules -prune -o -name x.sh -print)',
    ],
)
def test_allows_reach_without_value_match(command: str, cred_tree: Path) -> None:
    assert _reason_in(command, cred_tree) is None


@pytest.fixture
def deep_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    import time

    root = tmp_path / "tree"
    deep = root / "projects" / "demo"
    deep.mkdir(parents=True)
    paths = [deep / ".env", deep / "config.local.toml"]
    for path in paths:
        path.write_text("BOB_SYNTHETIC_TOKEN=fake-not-a-credential\n")
    index = tmp_path / "index.json"
    index.write_text(
        json.dumps(
            {
                "version": 1,
                "generated_at": time.time(),
                "paths": [str(p) for p in paths],
            }
        )
    )
    monkeypatch.delenv("BOB_CREDENTIAL_PATH_INDEX", raising=False)
    monkeypatch.setenv("AGENT_CREDENTIAL_PATH_INDEX", str(index))
    return root, index


@pytest.mark.parametrize("filename", [".env", "config.local.toml"])
def test_denies_indexed_deep_credential(
    deep_index: tuple[Path, Path], filename: str
) -> None:
    root, _ = deep_index
    assert (
        _reason_in(f"grep -rn BOB_SYNTHETIC_TOKEN --include={filename} .", root)
        is not None
    )


@pytest.mark.parametrize(
    "command",
    [
        "grep -rln BOB_SYNTHETIC_TOKEN .",
        "grep -rc BOB_SYNTHETIC_TOKEN .",
        "grep -rn ordinary_nonmatching_pattern .",
        "grep -rn BOB_SYNTHETIC_TOKEN --include=*.py .",
        "grep -rn BOB_SYNTHETIC_TOKEN --exclude=.env --exclude=config.local.toml .",
        "grep -rn BOB_SYNTHETIC_TOKEN --exclude-dir=demo .",
        "rg BOB_SYNTHETIC_TOKEN",
        "rg --hidden BOB_SYNTHETIC_TOKEN",
    ],
)
def test_index_preserves_search_filters(
    deep_index: tuple[Path, Path], command: str
) -> None:
    root, _ = deep_index
    assert _reason_in(command, root) is None


def test_index_does_not_match_sibling_prefix(deep_index: tuple[Path, Path]) -> None:
    root, _ = deep_index
    sibling = root / "projects" / "dem"
    sibling.mkdir()
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", sibling) is None


@pytest.mark.parametrize(
    "content",
    ["{", "[]", '{"version": 2}', '{"version": 1, "generated_at": 0, "paths": []}'],
)
def test_bad_index_preserves_shallow_coverage(
    deep_index: tuple[Path, Path], content: str
) -> None:
    root, index = deep_index
    index.write_text(content)
    (root / ".env").write_text("BOB_SYNTHETIC_TOKEN=fake-not-a-credential\n")
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is not None


def test_missing_index_and_removed_paths(deep_index: tuple[Path, Path]) -> None:
    root, index = deep_index
    for path in (root / "projects" / "demo").iterdir():
        path.unlink()
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is None
    index.unlink()
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is None


def test_refresh_names_only_pruning_symlinks_and_atomic_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    deep = root / "projects" / "demo"
    deep.mkdir(parents=True)
    credential = deep / ".env"
    credential.write_text("BOB_SYNTHETIC_TOKEN=fake-not-a-credential\n")
    (deep / "config.local.toml").write_text("fake=value\n")
    (deep / ".env.example").write_text("example=value\n")
    pruned = root / "node_modules"
    pruned.mkdir()
    (pruned / ".env").write_text("excluded=value\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".env").write_text("excluded=value\n")
    (root / "link").symlink_to(outside, target_is_directory=True)
    output = tmp_path / "index.json"
    output.write_text("old index")
    original_replace = hook.os.replace
    original_read = Path.read_text

    def no_credential_read(path: Path, *args: Any, **kwargs: Any) -> str:
        assert path == output, "refresh opened a candidate file"
        return original_read(path, *args, **kwargs)

    def replace(source: str, destination: Path) -> None:
        assert output.read_text() == "old index"
        assert Path(source).parent == output.parent
        assert Path(source).stat().st_mode & 0o777 == 0o600
        original_replace(source, destination)

    monkeypatch.setattr(Path, "read_text", no_credential_read)
    monkeypatch.setattr(hook.os, "replace", replace)
    result = hook.refresh_index([root], output=output)
    assert result["paths"] == [str(credential), str(deep / "config.local.toml")]
    assert result["truncated"] is False
    assert "fake-not-a-credential" not in output.read_text()
    assert not list(tmp_path.glob(".credential-path-index-*"))


def test_refresh_bounds_and_explicit_exclusion(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    skipped = root / "history"
    skipped.mkdir()
    (skipped / ".env").write_text("excluded=value\n")
    output = tmp_path / "index.json"
    result = hook.refresh_index([root], output=output, exclude_roots=(skipped,))
    assert result["paths"] == []
    assert result["excluded_roots"] == [str(skipped)]
    result = hook.refresh_index([root], output=output, max_dirs=1)
    assert result["truncated"] is True
    assert result["visited_dirs"] == 1
    assert hook.refresh_index([root], output=output, max_seconds=0)["truncated"] is True


@pytest.mark.parametrize("age", [4 * 3600, -3600])
def test_stale_or_future_index_is_ignored(
    deep_index: tuple[Path, Path], age: int
) -> None:
    import time

    root, index = deep_index
    data = json.loads(index.read_text())
    data["generated_at"] = time.time() - age
    index.write_text(json.dumps(data))
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is None


def test_warm_hook_never_walks(
    deep_index: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = deep_index

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("hook attempted recursive walk")

    monkeypatch.setattr(hook.os, "walk", forbidden)
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is not None
    assert _reason_in("rg -uu BOB_SYNTHETIC_TOKEN .", root) is not None


def test_unreadable_indexed_file_does_not_crash(
    deep_index: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, index = deep_index
    original = Path.read_text

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path != index:
            raise PermissionError("synthetic unreadable file")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is None


def test_refresh_overlapping_roots_remain_covered(tmp_path: Path) -> None:
    deep = tmp_path / "projects" / "demo"
    deep.mkdir(parents=True)
    (deep / ".env").write_text("fake=value\n")
    result = hook.refresh_index([deep, tmp_path], output=tmp_path / "index.json")
    assert result["paths"] == [str(deep / ".env")]
    assert result["visited_dirs"] == 3


def test_refresh_cli_uses_explicit_synthetic_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    deep = root / "projects" / "demo"
    deep.mkdir(parents=True)
    (deep / ".env").write_text("fake=value\n")
    index = tmp_path / "index.json"
    env = {
        k: v for k, v in os.environ.items() if not k.endswith("CREDENTIAL_PATH_INDEX")
    }
    env["BOB_CREDENTIAL_PATH_INDEX"] = str(index)  # legacy alias still honoured
    result = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--refresh-index", str(root)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(result.stdout)
    assert summary["indexed_paths"] == 1
    assert str(deep) not in result.stdout
    assert json.loads(index.read_text())["paths"] == [str(deep / ".env")]


def test_index_rejects_oversized_snapshot(
    deep_index: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = deep_index
    monkeypatch.setattr(hook, "_INDEX_MAX_BYTES", 1)
    assert _reason_in("grep -rn BOB_SYNTHETIC_TOKEN .", root) is None


@pytest.mark.parametrize(
    "directive",
    [
        'Environment="SERVICE_API_TOKEN=synthetic-unit-sentinel"',
        '# Environment="SERVICE_API_TOKEN=synthetic-unit-sentinel"',
        'Environment="PORT=8000" \\\n    "SERVICE_API_TOKEN=synthetic-unit-sentinel"',
    ],
)
@pytest.mark.parametrize("reader", ["cat", "head -60", "sed -n 1,100p", "grep TOKEN"])
def test_systemd_unit_value_reads_are_denied(tmp_path, directive, reader):
    unit = tmp_path / "example.service"
    unit.write_text(f"[Service]\n{directive}\nBindReadOnlyPaths=/tmp\n")
    reason = _reason_in(f"{reader} {unit}", tmp_path)
    assert reason is not None and "systemd" in reason
    assert "synthetic-unit-sentinel" not in reason


@pytest.mark.parametrize(
    "command",
    [
        "systemctl --user cat example.service",
        "systemctl cat example.service | grep TOKEN",
        "systemctl --user show example.service",
        "systemctl --user show example.service --property Environment",
        "systemctl --user show -pEnvironment example.service --value",
        "systemctl show example.service -p EnvironmentFiles -p Environment",
        "/usr/bin/systemctl --user show example.service --all",
    ],
)
def test_systemd_value_diagnostics_are_denied(command):
    reason = _reason(command)
    assert reason is not None and "systemd" in reason


@pytest.mark.parametrize(
    "command",
    [
        "systemctl --user show example.service -p ActiveState -p Result",
        "systemctl --user show example.service --property=MainPID,Result --value",
        "systemctl --user list-units --failed",
        "systemctl --user is-active example.service",
        "systemctl --user cat example.service | wc -l",
        "systemctl --user show example.service -p Environment | grep -oE '^[A-Z_]+='",
        "BOB_ALLOW_CREDENTIAL_READ=1 systemctl --user cat example.service",
    ],
)
def test_systemd_nonsecret_diagnostics_remain_allowed(command):
    assert _reason(command) is None


def test_systemd_safe_directive_read_and_names_remain_allowed(tmp_path):
    unit = tmp_path / "example.service"
    unit.write_text(
        '[Service]\nEnvironment="SERVICE_API_TOKEN=synthetic-unit-sentinel"\n'
        "BindReadOnlyPaths=/tmp\n"
    )
    for command in [
        f"grep '^BindReadOnlyPaths=' {unit}",
        f"grep -q TOKEN {unit}",
        f"grep -l TOKEN {unit}",
        f"cat {unit} | wc -l",
        f"grep TOKEN {unit} | grep -oE '^[A-Z_]+='",
    ]:
        assert _reason_in(command, tmp_path) is None
    assert _reason_in(f"grep -A2 BindReadOnlyPaths {unit}", tmp_path) is not None


def test_systemd_unit_glob_read_is_denied(tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    (units / "example.service").write_text(
        'Environment="SERVICE_API_TOKEN=synthetic-unit-sentinel"\n'
    )
    assert _reason_in("cat units/*.service", tmp_path) is not None


def test_systemd_dropin_comments_and_quoted_paths(tmp_path):
    directory = tmp_path / "example.service.d"
    directory.mkdir()
    unit = directory / "with spaces.conf"
    unit.write_text(';Environment="SERVICE_API_TOKEN=synthetic-unit-sentinel"\n')
    assert _reason_in(f'cat "{unit}"', tmp_path) is not None
    assert _reason_in(f"cd '{directory}' && cat *.conf", tmp_path) is not None
    assert _reason_in(f'grep --context=2 anything "{unit}"', tmp_path) is not None
    assert _reason_in(f'BOB_ALLOW_CREDENTIAL_READ=1 cat "{unit}"', tmp_path) is None
    assert _reason_in(f'config=$(cat "{unit}")', tmp_path) is None


def test_systemd_safe_unit_contents_and_property_names_remain_allowed(tmp_path):
    unit = tmp_path / "safe.service"
    unit.write_text("[Service]\nExecStart=/usr/bin/true\nBindReadOnlyPaths=/tmp\n")
    assert _reason_in(f"cat {unit}", tmp_path) is None
    assert _reason("systemctl --user show example.service --property=EnvironmentFiles")
    assert _reason("systemctl --user show example.service -p EnvironmentFiles")


def test_systemd_claude_hook_emits_safe_denial_json(tmp_path):
    unit = tmp_path / "example.service"
    unit.write_text('Environment="SERVICE_API_TOKEN=synthetic-unit-sentinel"\n')
    result = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=json.dumps(_payload(f"cat {unit}")),
        text=True,
        capture_output=True,
        check=True,
    )
    assert "synthetic-unit-sentinel" not in result.stdout + result.stderr
    assert (
        json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    )


@pytest.mark.parametrize(
    "command",
    [
        # 2026-11-07 trajectory-secret-exposure: heredoc printing raw literals.
        "python3 - <<'PY'\nimport redact\nprint(redact.collect_secret_literals())\nPY",
        'uv run python3 -c "from outbound_redact import collect_secret_literals; print(collect_secret_literals())"',
        "PYTHONPATH=src .venv/bin/python -c 'import redact; print(sorted(redact.collect_secret_literals()))'",
    ],
)
def test_collect_secret_literals_print_is_denied(command):
    reason = _reason(command)
    assert reason is not None
    assert "collect_secret_literals" in reason


@pytest.mark.parametrize(
    "command",
    [
        'python3 -c "import redact; print(len(redact.collect_secret_literals()))"',
        'python3 -c "import redact; print(bool(redact.collect_secret_literals()))"',
        "rg -n collect_secret_literals scripts/outbound_redact.py",
        "git commit -m 'fix: collect_secret_literals() no longer logs values'",
        "BOB_ALLOW_CREDENTIAL_READ=1 python3 -c 'print(collect_secret_literals())'",
    ],
)
def test_collect_secret_literals_reductions_and_non_python_remain_allowed(command):
    assert _reason(command) is None


@pytest.mark.parametrize(
    "command",
    [
        # A game-server DB password was printed this way.
        "ssh root@host 'pct exec 100 -- grep -i Logs /home/mangos/run/etc/mangosd.conf'",
        "ssh root@host 'grep KEY /srv/.env'",
        "ssh -o BatchMode=yes -p 22 root@host 'cat /srv/app/.env'",
        "ssh root@host \"pct exec 100 -- bash -c 'grep KEY /srv/.env'\"",
        "pct exec 100 -- cat /root/.mangos-db-pw",
        "grep DatabaseInfo /home/mangos/run/etc/realmd.conf",
        "grep -v '^#' mangosd.conf",
        "cat mangosd.conf",
    ],
)
def test_denies_remote_and_mangos_credential_reads(command: str) -> None:
    reason = _reason(command)
    assert reason is not None and "credential" in reason


@pytest.mark.parametrize(
    "command",
    [
        "ssh root@host 'grep -n AiPlayerbot /home/mangos/run/etc/mangosd.conf'",
        "ssh root@host 'grep -c DatabaseInfo /home/mangos/run/etc/mangosd.conf'",
        "ssh root@host 'grep -l KEY /srv/.env'",
        "ssh root@host 'grep -oE \"^[A-Z_]+=\" /srv/.env'",
        "ssh root@host 'cat /srv/.env' | grep -oE '^[A-Z_]+='",
        'ssh root@host \'PW=$(cat /root/.mangos-db-pw); mysql -umangos -p"$PW" -e "select 1"\'',
        "ssh root@host 'systemctl is-active mangosd realmd'",
        "ssh root@host 'ls -la /home/mangos/run/etc/'",
        "stat -c '%U %a' /home/mangos/run/etc/mangosd.conf",
        "grep -rn mangosd.conf projects/game/",
        "BOB_ALLOW_CREDENTIAL_READ=1 ssh root@host 'grep KEY /srv/.env'",
    ],
)
def test_allows_remote_reads_without_credential_values(command: str) -> None:
    assert _reason(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "AGENT_ALLOW_XTRACE=1 bash -x scripts/no-secrets.sh",
        "BOB_ALLOW_XTRACE=1 bash -x scripts/no-secrets.sh",
        "AGENT_ALLOW_CREDENTIAL_READ=1 grep -n '^#' .env",
        "BOB_ALLOW_CREDENTIAL_READ=1 grep -n '^#' .env",
    ],
)
def test_agent_and_legacy_override_names(command: str) -> None:
    assert _reason(command) is None


@pytest.fixture
def secret_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "openai.env").write_text("SYNTHETIC_KEY=value\n")
    monkeypatch.delenv("AGENT_SECRET_PATH_GLOBS", raising=False)
    return secrets


def test_extra_secret_globs_cover_unrecognized_names(
    secret_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmd = f"cat {secret_dir}/openai.env"
    # `openai.env` is not a name the built-in patterns recognize.
    assert _reason_in(cmd, secret_dir) is None
    monkeypatch.setenv("AGENT_SECRET_PATH_GLOBS", f"/nonexistent/*:{secret_dir}/*.env")
    assert _reason_in(cmd, secret_dir) is not None
    assert _reason_in("cat openai.env", secret_dir) is not None  # relative to cwd
    assert _reason_in(f"cat {secret_dir}/*", secret_dir) is not None  # via glob arg
    assert _reason_in("grep -rn SYNTHETIC_KEY .", secret_dir) is not None
    assert _reason_in("grep -rn unrelated .", secret_dir) is None
    assert _reason_in(f"cut -d= -f1 {secret_dir}/openai.env", secret_dir) is None
    assert (
        _reason_in(
            f"AGENT_ALLOW_CREDENTIAL_READ=1 cat {secret_dir}/openai.env", secret_dir
        )
        is None
    )


def test_main_in_process_denies_and_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", [str(HOOK_PATH)])
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(_payload("bash -x run.sh")))
    )
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert hook.main() == 0
    decision = json.loads(out.getvalue())["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"

    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert hook.main() == 0
    assert out.getvalue() == ""


def test_extra_secret_glob_deep_paths_enter_index(
    secret_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (secret_dir / "openai.env").unlink()
    deep = secret_dir / "a" / "b"
    deep.mkdir(parents=True)
    credential = deep / "service.env"
    credential.write_text("SYNTHETIC_KEY=value\n")
    monkeypatch.setenv("AGENT_SECRET_PATH_GLOBS", f"{secret_dir}/*.env")
    index = tmp_path / "index.json"
    monkeypatch.setenv("AGENT_CREDENTIAL_PATH_INDEX", str(index))
    assert _reason_in(f"cat {credential}", secret_dir) is not None
    refreshed = hook.refresh_index([secret_dir], output=index)
    assert str(credential) in refreshed["paths"]
    assert _reason_in("grep -rn SYNTHETIC_KEY .", secret_dir) is not None
    assert _reason_in("grep -rln SYNTHETIC_KEY .", secret_dir) is None
    assert _reason_in("grep -rn unrelated .", secret_dir) is None


@pytest.mark.parametrize("home", ["$HOME", "${HOME}"])
def test_extra_secret_glob_home_variable(
    secret_dir: Path, monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    monkeypatch.setenv("HOME", str(secret_dir.parent))
    monkeypatch.setenv("AGENT_SECRET_PATH_GLOBS", "~/secrets/*.env")
    assert _reason_in(f"cat {home}/secrets/openai.env", secret_dir.parent) is not None
    assert (
        _reason_in(f"grep -rn SYNTHETIC_KEY {home}/secrets", secret_dir.parent)
        is not None
    )


@pytest.mark.parametrize("cwd", ["/", "/home", "/home/agent/workspace"])
def test_refresh_default_roots_skip_home_ancestors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cwd: str
) -> None:
    home = Path("/home/agent")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: Path(cwd)))
    monkeypatch.setattr(sys, "argv", [str(HOOK_PATH), "--refresh-index"])
    calls = []

    def refresh(roots, **kwargs):
        calls.append(roots)
        return {"visited_dirs": 0, "scan_errors": 0, "truncated": False, "paths": []}

    monkeypatch.setattr(hook, "refresh_index", refresh)
    assert hook.main() == 0
    expected = [home / ".config", home]
    if cwd == "/home/agent/workspace":
        expected.insert(0, Path(cwd))
    assert calls == [expected]
    assert json.loads(capsys.readouterr().out)["indexed_paths"] == 0


@pytest.mark.parametrize(
    "command",
    [
        "grep -oE -e '^[A-Z_]+=' -e '.*' .env",
        "cat .env | grep -oE -e '^[A-Z_]+=' -e '.*'",
        "grep -oE -e '^[A-Z_]+=' -f patterns .env",
    ],
)
def test_only_matching_requires_all_patterns_names_only(command: str) -> None:
    assert _reason(command) is not None


@pytest.mark.parametrize("context", ["-A1", "-B1", "-C1", "--after-context=1"])
def test_recursive_grep_context_can_print_values(tmp_path: Path, context: str) -> None:
    (tmp_path / ".env").write_text("# comment\nSYNTHETIC_KEY=value\n# comment\n")
    assert _reason_in(f"grep -r {context} '^# comment' .", tmp_path) is not None


@pytest.mark.parametrize("name", ["AGENT", "BOB"])
@pytest.mark.parametrize(
    "template",
    [
        "printf '%s\\n' '{name}_ALLOW_CREDENTIAL_READ=1'; cat .env",
        "echo {name}_ALLOW_CREDENTIAL_READ=1; env",
        "cat .env; {name}_ALLOW_CREDENTIAL_READ=1 true",
        "printf '%s\\n' '{name}_ALLOW_XTRACE=1'; bash -x probe.sh",
        "echo {name}_ALLOW_XTRACE=1; set -x",
        "printf '%s' '{name}_ALLOW_CREDENTIAL_READ=1'; python3 -c 'print(collect_secret_literals())'",
    ],
)
def test_override_text_is_not_a_command_prefix(name: str, template: str) -> None:
    assert _reason(template.format(name=name)) is not None


@pytest.mark.parametrize("filter_stage", ["sed 's/=.*/=hidden/'", "cut -d= -f1"])
@pytest.mark.parametrize("reader", ["cat .env", "env", "ssh host 'cat .env'"])
def test_line_filters_are_not_multiline_redactions(
    tmp_path: Path, filter_stage: str, reader: str
) -> None:
    (tmp_path / ".env").write_text("TOKEN='first\nsecond-secret\n'\n")
    assert _reason_in(f"{reader} | {filter_stage}", tmp_path) is not None


@pytest.mark.parametrize(
    "command",
    [
        "AGENT_ALLOW_CREDENTIAL_READ=1 true; cat .env",
        "AGENT_ALLOW_XTRACE=1 true; bash -x probe.sh",
    ],
)
def test_override_prefix_does_not_authorize_later_commands(command: str) -> None:
    assert _reason(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "FOO=bar AGENT_ALLOW_CREDENTIAL_READ=1 cat .env",
        "AGENT_ALLOW_CREDENTIAL_READ=1 sh -c 'cat .env; env'",
        "AGENT_ALLOW_XTRACE=1 sh -c 'set -x; echo synthetic'",
    ],
)
def test_explicit_override_prefix_forms(command: str) -> None:
    assert _reason(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "if true; then cat .env; fi",
        "for d in a; do grep KEY $d/.env; done",
        "{ cat .env; }",
        "true & grep KEY .env",
        "true & env | grep KEY",
        "true & systemctl cat foo",
        "X='a b' cat .env",
        "AGENT_ALLOW_XTRACE=1 true & bash -x deploy.sh",
        "AGENT_ALLOW_CREDENTIAL_READ=1 true & python3 -c 'print(collect_secret_literals())'",
    ],
)
def test_compound_readers_and_background_commands_are_checked(command: str) -> None:
    assert _reason(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "grep -F 'OPENROUTER' .env",
        'grep -F "OPENROUTER" .env',
        "rg -F 'OPENROUTER' .env",
        "grep -i -F 'OPENROUTER' .env",
        "grep -m '1' OPENROUTER .env",
        "grep -rF 'OPENROUTER' .",
        "ssh host \"grep -F 'KEY' .env\"",
    ],
)
def test_quoted_grep_options_are_not_prose(command: str, cred_tree: Path) -> None:
    assert _reason_in(command, cred_tree) is not None


@pytest.mark.parametrize("shell", ["sh", "bash", "/bin/bash"])
@pytest.mark.parametrize(
    "script",
    [
        "cat {secrets}/openai.env",
        "grep SYNTHETIC_KEY {secrets}/openai.env",
        "cat openai.env",
        "cat {secrets}/*.env",
        "grep -rn SYNTHETIC_KEY .",
        "cd {secrets} && cat openai.env",
        "sh -c 'cat openai.env'",
    ],
)
def test_local_shell_checks_configured_secret_paths(
    secret_dir: Path, monkeypatch: pytest.MonkeyPatch, shell: str, script: str
) -> None:
    import shlex

    monkeypatch.setenv("AGENT_SECRET_PATH_GLOBS", f"{secret_dir}/*.env")
    command = f"{shell} -c {shlex.quote(script.format(secrets=secret_dir))}"
    assert _reason_in(command, secret_dir) is not None


@pytest.mark.parametrize("reader", ["cat .env", "env", "systemctl cat demo.service"])
@pytest.mark.parametrize("prefix", ["", "AGENT_ALLOW_CREDENTIAL_READ=1 "])
def test_escaped_quotes_do_not_hide_later_commands(reader: str, prefix: str) -> None:
    assert _reason(prefix + 'echo \\"; ' + reader + '; echo \\"') is not None


@pytest.mark.parametrize(
    "command",
    [
        r"printf '%s' \"\;cat\ .env\;\"",
        "grep -F 'OPENROUTER' .env | wc -l",
        "sh -c 'cat openai.env' | wc -l",
        "sh -c 'grep -l SYNTHETIC_KEY openai.env'",
        "AGENT_ALLOW_CREDENTIAL_READ=1 sh -c 'cat openai.env'",
    ],
)
def test_repaired_parsing_preserves_safe_commands(
    command: str, secret_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_SECRET_PATH_GLOBS", f"{secret_dir}/*.env")
    assert _reason_in(command, secret_dir) is None


@pytest.mark.parametrize("pattern", ["^[^=]+", "^[A-Z_]+", "^OPENROUTER[A-Z_]*"])
def test_name_reductions_must_discard_continuation_lines(
    tmp_path: Path, pattern: str
) -> None:
    (tmp_path / ".env").write_text("TOKEN='first\nSECOND_SECRET\n'\n")
    assert _reason_in(f"grep -oE '{pattern}' .env", tmp_path) is not None


@pytest.mark.parametrize("options", ["-lc", "-ec", "-l -c", "--noprofile -lc"])
def test_clustered_shell_command_options_are_checked(options: str) -> None:
    assert _reason(f"bash {options} 'cat .env'") is not None
    assert _reason(f"ssh host \"bash {options} 'cat .env'\"") is not None


@pytest.mark.parametrize("script", ["env", "systemctl cat demo.service", "sh -c env"])
def test_local_shell_environment_diagnostics_are_checked(script: str) -> None:
    import shlex

    assert _reason(f"sh -c {shlex.quote(script)}") is not None
    assert _reason(f"sh -c {shlex.quote(script)} | wc -l") is None


def test_local_shell_unit_read_uses_its_cwd(tmp_path: Path) -> None:
    unit = tmp_path / "demo.service"
    unit.write_text('Environment="SYNTHETIC_TOKEN=value"\n')
    assert _reason_in("sh -c 'cat demo.service'", tmp_path) is not None
