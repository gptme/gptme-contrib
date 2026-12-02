"""Tests for scripts/print-agent-changelog.py."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "print-agent-changelog.py"


def load_mod():
    spec = importlib.util.spec_from_file_location("print_agent_changelog", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = load_mod()

SAMPLE = """# Agent changelog

Prose, not an entry.

## Entry format

````markdown
## YYYY-MM-DD - short title

- **Action:** recommended
- **Do:** this is the format example, not a real entry
````

## Entries

## 2026-11-28 - required migration

- **Action:** required
- **Do:** Move HOOKS_PATH to the new location.

## 2026-11-27 - optional plugin

- **Action:** optional
- **Do:** Enable gptme-example if you want the new capability.

## 2026-11-27 - Agent changelog convention

- **Action:** recommended
- **Do:** Run the printer after each pin bump.
"""


def clean_env() -> dict[str, str]:
    """Process env minus the repo-selecting vars git exports to hooks."""
    return {k: v for k, v in os.environ.items() if k not in mod.GIT_REPO_ENV}


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.PIPE,
        env=clean_env(),
    ).strip()


def commit(repo: Path, path: str, content: str, message: str = "test") -> str:
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    git(repo, "add", "--", path)
    git(
        repo,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        message,
    )
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "contrib"
    root.mkdir()
    git(root, "init", "-qb", "master")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "config", "core.hooksPath", "/dev/null")
    return root


def test_checked_in_changelog_parses():
    text = (REPO_ROOT / "CHANGELOG.md").read_text()
    titles = [entry.title for entry in mod.parse_entries(text)]
    assert "Agent changelog convention" in titles


def test_parse_skips_prose_and_fenced_example():
    entries = mod.parse_entries(SAMPLE)
    assert [e.title for e in entries] == [
        "required migration",
        "optional plugin",
        "Agent changelog convention",
    ]
    assert entries[0].action == "required"
    assert "HOOKS_PATH" in entries[0].do


@pytest.mark.parametrize(
    "line",
    [
        "```txt example```",
        "```make hooks``` then restart",
        "````a```` b",
    ],
)
def test_inline_span_triple_backtick_is_not_a_fence(line: str):
    text = f"## 2026-01-01 - t\n- **Action:** required\n- **Do:** x\n{line}\n"
    entries = mod.parse_entries(text)
    assert [e.title for e in entries] == ["t"]
    assert entries[0].do.startswith("x ")


@pytest.mark.parametrize("opener", ["```", "```txt", "~~~", "~~~ a`b"])
def test_real_fence_openers_still_open_a_fence(opener: str):
    text = f"## 2026-01-01 - t\n- **Action:** required\n- **Do:** x\n{opener}\n"
    with pytest.raises(RuntimeError, match="unclosed code fence"):
        mod.parse_entries(text)


def test_filter_defaults_to_recommended():
    entries = mod.parse_entries(SAMPLE)
    kept = mod.filter_action(entries, "recommended")
    assert [e.action for e in kept] == ["required", "recommended"]


def test_normalize_action_strips_backticks_and_trailing_notes():
    assert mod.normalize_action("`required`") == "required"
    assert mod.normalize_action("recommended (breaking)") == "recommended"


def test_backticked_action_parses():
    text = (
        "## 2026-11-27 - hook\n\n"
        "- **Action:** `required`\n"
        "- **Do:** Install the guard.\n"
    )
    entries = mod.parse_entries(text)
    assert entries[0].action == "required"


def test_unparseable_action_is_an_error():
    text = (
        "## 2026-11-27 - hook\n\n- **Action:** requried\n- **Do:** Install the guard.\n"
    )
    with pytest.raises(RuntimeError, match="unparseable Action"):
        mod.parse_entries(text)


def test_missing_do_is_an_error():
    text = "## 2026-11-27 - hook\n\n- **Action:** required\n"
    with pytest.raises(RuntimeError, match="missing Do"):
        mod.parse_entries(text)


def test_missing_action_is_an_error():
    text = "## 2026-11-27 - hook\n\n- **Do:** Install the guard.\n"
    with pytest.raises(RuntimeError, match="missing Action"):
        mod.parse_entries(text)


def test_entries_between_old_and_new(repo: Path):
    old = commit(repo, "CHANGELOG.md", SAMPLE)
    updated = SAMPLE.replace(
        "## Entries\n",
        "## Entries\n\n## 2026-11-29 - new hook\n\n"
        "- **Action:** recommended\n"
        "- **Do:** Install the shared-checkout guard.\n\n",
    )
    new = commit(repo, "CHANGELOG.md", updated)
    added = mod.entries_between(repo, old, new)
    assert [e.title for e in added] == ["new hook"]


def test_missing_changelog_at_old_treats_all_new_entries_as_added(repo: Path):
    old = commit(repo, "README.md", "start\n")
    new = commit(repo, "CHANGELOG.md", SAMPLE)
    added = mod.filter_action(mod.entries_between(repo, old, new), "recommended")
    assert {e.action for e in added} == {"required", "recommended"}


@pytest.mark.parametrize(
    ("old", "new", "path"),
    [
        ("HEAD", "no-such-rev", "CHANGELOG.md"),
        ("no-such-rev", "HEAD", "CHANGELOG.md"),
        ("HEAD", "HEAD", "TYPO.md"),
        ("HEAD", "HEAD", "docs"),
    ],
)
def test_failed_lookup_is_an_error_not_an_empty_result(
    repo: Path, old: str, new: str, path: str
):
    commit(repo, "CHANGELOG.md", SAMPLE)
    commit(repo, "docs/guide.md", "guide\n")
    assert mod.main([old, new, "--repo", str(repo), "--path", path]) == 2


def test_malformed_new_changelog_is_an_error_not_an_empty_result(repo: Path):
    old = commit(repo, "CHANGELOG.md", SAMPLE)
    bad = SAMPLE + (
        "\n## 2026-11-30 - broken\n\n- **Action:** requried\n- **Do:** x.\n"
    )
    new = commit(repo, "CHANGELOG.md", bad)
    assert mod.main([old, new, "--repo", str(repo)]) == 2


@pytest.mark.parametrize(
    ("action", "do"),
    [("required", "Try it."), ("optional", "Try it with --strict.")],
)
def test_edited_entry_is_emitted(repo: Path, action: str, do: str):
    entry = "## 2026-11-26 - hook\n\n- **Action:** {}\n- **Do:** {}\n"
    old = commit(repo, "CHANGELOG.md", entry.format("optional", "Try it."))
    new = commit(repo, "CHANGELOG.md", entry.format(action, do))
    added = mod.entries_between(repo, old, new)
    assert [(e.action, e.do) for e in added] == [(action, do)]


@pytest.mark.parametrize("indent", ["  ", "\t", ""])
def test_rewrapped_do_is_not_an_edit(repo: Path, indent: str):
    head = "## 2026-11-26 - hook\n\n- **Action:** required\n"
    old = commit(repo, "CHANGELOG.md", head + "- **Do:** Move the hooks path.\n")
    wrapped = f"- **Do:** Move the\n{indent}hooks path.\n"
    new = commit(repo, "CHANGELOG.md", head + wrapped)
    assert mod.entries_between(repo, old, new) == []


def test_do_keeps_everything_up_to_the_next_heading():
    text = (
        "## 2026-11-26 - hook\n\n- **Action:** required\n- **Do:** Run:\n\n"
        "```bash\n# not a heading\nmake hooks\n```\n\n- then restart.\n"
    )
    (entry,) = mod.parse_entries(text)
    assert entry.do == "Run: ```bash # not a heading make hooks ``` - then restart."


VALID = "## 2026-11-29 - hook\n\n- **Action:** required\n- **Do:** Install.\n\n"
BAD_HEADINGS = [
    "## 2026-11-28: migration",
    "## 2026-11-28 migration",
    "##2026-11-28 - migration",
    "### 2026-11-28 - migration",
    "## 2026/11/28 - migration",
    "## Unreleased",
]


@pytest.mark.parametrize("prefix", ["", VALID])
@pytest.mark.parametrize("heading", BAD_HEADINGS)
def test_malformed_heading_is_an_error(prefix: str, heading: str):
    row = f"{heading}\n\n- **Action:** optional\n- **Do:** Migrate.\n"
    text = "## Entries\n\n" + prefix + row
    with pytest.raises(RuntimeError, match="outside a dated entry"):
        mod.parse_entries(text)
    # OLD parsing skips the bad row and leaves the entry above it intact.
    kept = mod.parse_entries(text, strict=False)
    assert [e.do for e in kept] == (["Install."] if prefix else [])


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ("- **Action:** optional\n", "repeated Action"),
        ("- **Do:** Something else.\n", "repeated Do"),
        ("```\nnever closed\n", "unclosed code fence"),
    ],
)
def test_ambiguous_entry_is_an_error(extra: str, error: str):
    with pytest.raises(RuntimeError, match=error):
        mod.parse_entries(VALID + extra)


@pytest.mark.parametrize(
    "heading", ["## 2026-11-28 - migration", "### 2026-11-28 - migration"]
)
def test_unclosed_fence_cannot_hide_a_later_entry(heading: str):
    text = (
        VALID
        + "```bash\nmake hooks\n\n"
        + f"{heading}\n\n- **Action:** required\n- **Do:** Migrate.\n\n"
        + "## 2026-11-27 - older\n\n- **Action:** optional\n- **Do:** Run:\n"
        + "```\n"
    )
    with pytest.raises(RuntimeError, match="inside a code fence"):
        mod.parse_entries(text)


def test_malformed_old_changelog_is_skipped(repo: Path):
    old_text = (
        "## 2026-11-26 - typo\n\n"
        "- **Action:** requried\n"
        "- **Do:** Install the guard.\n\n"
        "## 2026-11-26 - keep\n\n"
        "- **Action:** recommended\n"
        "- **Do:** Keep this.\n"
    )
    new_text = (
        "## 2026-11-27 - fixed\n\n"
        "- **Action:** required\n"
        "- **Do:** Install the guard.\n\n"
        "## 2026-11-26 - keep\n\n"
        "- **Action:** recommended\n"
        "- **Do:** Keep this.\n"
    )
    old = commit(repo, "CHANGELOG.md", old_text)
    new = commit(repo, "CHANGELOG.md", new_text)
    added = mod.entries_between(repo, old, new)
    assert [e.title for e in added] == ["fixed"]
    assert mod.main([old, new, "--repo", str(repo)]) == 0


def test_resolve_repo_defaults_to_script_checkout():
    assert mod.resolve_repo(None) == REPO_ROOT


def test_all_conflicts_with_min_action(capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as exc:
        mod.main(["HEAD", "HEAD", "--min-action", "required", "--all"])
    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_cli_json_and_text(repo: Path):
    old = commit(repo, "CHANGELOG.md", SAMPLE)
    updated = SAMPLE.replace(
        "## Entries\n",
        "## Entries\n\n## 2026-11-29 - new hook\n\n"
        "- **Action:** recommended\n"
        "- **Do:** Install the shared-checkout guard.\n\n",
    )
    new = commit(repo, "CHANGELOG.md", updated)
    json_out = subprocess.check_output(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--json", old, new],
        text=True,
    )
    rows = json.loads(json_out)
    assert rows == [
        {
            "date": "2026-11-29",
            "title": "new hook",
            "action": "recommended",
            "do": "Install the shared-checkout guard.",
        }
    ]
    text = subprocess.check_output(
        [sys.executable, str(SCRIPT), "--repo", str(repo), old, new],
        text=True,
    )
    assert "recommended  2026-11-29  new hook" in text
    empty = subprocess.check_output(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--json", new, new],
        text=True,
    )
    assert json.loads(empty) == []


def test_inherited_git_dir_does_not_override_repo(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    old = commit(repo, "CHANGELOG.md", SAMPLE)
    updated = SAMPLE + (
        "\n## 2026-11-29 - new hook\n\n"
        "- **Action:** recommended\n"
        "- **Do:** Install the guard.\n"
    )
    new = commit(repo, "CHANGELOG.md", updated)
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-qb", "master")
    # What a git hook exports: points at a different repository.
    env = {**os.environ, "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--json", old, new],
        text=True,
        capture_output=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert [r["title"] for r in json.loads(proc.stdout)] == ["new hook"]
