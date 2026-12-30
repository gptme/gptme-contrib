"""Security and preload regressions for the extracted reviewer engine."""

import json
import subprocess

import pytest
from gptme_review import core, files_api, writer


def test_runtime_claims_never_execute_model_output(monkeypatch):
    calls = []

    def record_run(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(core.subprocess, "run", record_run)
    finding = {
        "body": "This raises TypeError.\n```python\nprint('untrusted')\n```",
        "severity": "P0",
    }
    kept, dropped = core.drop_unverifiable_runtime_claims([finding])
    assert calls == [], "Model-generated snippets must never reach subprocess.run"
    assert kept == [finding]
    assert dropped == []
    assert "unverified_claim" not in finding


def test_preload_reserves_room_for_truncation_marker(monkeypatch, tmp_path):
    (tmp_path / "large.py").write_text("x" * 1000)
    monkeypatch.setattr(core, "_AGENT_CONTEXT_MAX_CHARS", 200)
    monkeypatch.setattr(core, "_AGENT_CONTEXT_MAX_FILE_CHARS", 1000)
    monkeypatch.setattr(
        core.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=""),
    )
    context = core.build_agent_context(
        "owner/repo", "+++ b/large.py\n@@ -0,0 +1 @@\n+x", tmp_path
    )
    assert "### Current contents of `large.py`" in context
    assert "[… truncated; use read for the rest …]" in context
    assert "### Changed files omitted" not in context
    section = context[context.index("### Current contents") :]
    assert len(section) <= 200


def test_package_commit_root_requires_checkout_marker(tmp_path):
    import gptme_review

    checkout = tmp_path / "repo"
    package = checkout / "packages" / "gptme-review" / "src" / "gptme_review"
    package.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: /some/worktree\n")
    assert gptme_review._package_checkout(package / "__init__.py") == checkout
    installed = checkout / ".venv/lib/python3.13/site-packages/gptme_review"
    installed.mkdir(parents=True)
    assert gptme_review._package_checkout(installed / "__init__.py") is None


def test_files_api_diff_is_readable_by_diff_consumers():
    def run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=json.dumps(
                {"filename": "src/a.py", "patch": "@@ -1 +1 @@\n-old\n+new"}
            ),
        )

    diff = core.fetch_pr_diff_via_files_api("owner/repo", 1, run=run)
    assert core.changed_paths(diff) == ["src/a.py"]
    assert core.commentable_lines(diff) == {"src/a.py": {1}}


PATCHED = {"filename": "docs/a.md", "changes": 2, "patch": "@@ -1 +1 @@\n-a\n+b"}


def _files_api_diff(*rows: dict | str) -> str:
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(lines))

    return core.fetch_pr_diff_via_files_api("owner/repo", 1, run=run)


@pytest.mark.parametrize(
    "row",
    [
        {"filename": "app.py", "changes": 4000, "patch": None},
        {"filename": "uv.lock", "changes": 9308, "patch": None},
        {"filename": "app.py", "patch": None},
        '{"filename": "app.py", "pat',
        # a patch that GitHub cut short: inside a hunk, or between two hunks
        {"filename": "app.py", "changes": 4, "patch": "@@ -1,3 +1,3 @@\n a\n-b\n+B"},
        {"filename": "app.py", "changes": 4, "patch": "@@ -1 +1 @@\n-a\n+A"},
        {"filename": "app.py", "patch": "@@ -1,3 +1,3 @@\n a\n-b"},
        {"filename": "app.py", "changes": 2, "patch": "@@ -1,2 +1,2 @@\n-a\n+b\n"},
    ],
)
def test_files_api_diff_is_refused_when_a_files_text_is_missing(row, capsys):
    assert _files_api_diff(PATCHED, row) == ""
    if isinstance(row, dict):
        assert row["filename"] in capsys.readouterr().err


def test_files_api_diff_names_files_without_changed_lines():
    diff = _files_api_diff(
        PATCHED,
        {"filename": "my logo.png", "changes": 0, "patch": None},
        {
            "filename": "new/b.py",
            "previous_filename": "old/b.py",
            "changes": 0,
            "patch": None,
        },
    )
    touched, reviewable, _, elided = writer.extract_touched_files_and_reviewable_diff(
        diff
    )
    assert touched == {"docs/a.md", "my logo.png", "new/b.py"}
    assert "diff --git a/my logo.png b/my logo.png\nNo text diff: binary" in reviewable
    assert "rename from old/b.py" in reviewable
    assert elided == []
    # the check of the description knows them as well
    assert core.changed_paths(diff) == [
        "docs/a.md",
        "my logo.png",
        "old/b.py",
        "new/b.py",
    ]


def test_files_api_diff_marks_added_and_deleted_files():
    added = {"filename": "new.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a"}
    gone = {"filename": "old.py", "status": "removed", "patch": "@@ -1 +0,0 @@\n-b"}
    diff = _files_api_diff(added, gone)
    assert "--- /dev/null\n+++ b/new.py" in diff
    assert "--- a/old.py\n+++ /dev/null" in diff
    assert core.commentable_lines(diff) == {"new.py": {1}}
    assert core.changed_paths(diff) == ["new.py", "old.py"]


@pytest.mark.parametrize("status", ["added", "removed"])
def test_files_api_diff_says_that_a_binary_file_was_added_or_removed(status):
    row = {"filename": "logo.png", "status": status, "changes": 0}
    diff = files_api.diff_from_listing(json.dumps(row))
    assert (
        diff == "diff --git a/logo.png b/logo.png\n"
        f"File {status}, no text diff: binary or empty file\n"
    )


def test_files_api_diff_names_both_sides_of_an_edited_rename():
    row = {**PATCHED, "filename": "new.md", "previous_filename": "old.md"}
    diff = _files_api_diff(row)
    assert "rename from old.md\nrename to new.md\n--- a/old.md\n+++ b/new.md" in diff
    assert core.changed_paths(diff) == ["old.md", "new.md"]
    assert core.commentable_lines(diff) == {"new.md": {1}}


def test_files_api_diff_does_not_call_a_copy_a_rename():
    copy = {**PATCHED, "filename": "new.md", "previous_filename": "old.md"}
    diff = _files_api_diff({**copy, "status": "copied"}, PATCHED)
    assert "copy from old.md\ncopy to new.md\n--- a/old.md\n+++ b/new.md" in diff
    assert "rename" not in diff
    # the source is unchanged; the next file's old side counts again
    renamed = {**copy, "filename": "c.md", "previous_filename": "b.md"}
    diff += _files_api_diff({**renamed, "status": "renamed"})
    assert core.changed_paths(diff) == ["new.md", "docs/a.md", "b.md", "c.md"]


@pytest.mark.parametrize(
    "name",
    [
        "a.py\n+++ b/dist/b.js",
        "a.py\r",
        "a\u2028b.py",
        "a.md\tb",
        '"dist/app.js"',
        "a\\b.py",
    ],
)
@pytest.mark.parametrize("key", ["filename", "previous_filename"])
def test_files_api_diff_is_refused_when_a_name_has_control_characters(name, key):
    assert _files_api_diff(PATCHED, {**PATCHED, key: name}) == ""


def test_files_api_diff_keeps_a_patch_whose_hunks_are_all_there():
    patch = (
        "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
        "@@ -9 +9,2 @@\n-x\n+y\n+z\n\\ No newline at end of file\n"
        "@@ -20 +21 @@\n-- a dash\n+++ a plus\n"
    )
    row = {"filename": "app.py", "changes": 7, "patch": patch}
    assert patch in _files_api_diff(PATCHED, row)


def test_files_api_diff_keeps_a_patch_with_a_unicode_line_separator():
    row = {"filename": "app.py", "changes": 1, "patch": "@@ -0,0 +1 @@\n+x = '\u2028'"}
    diff = _files_api_diff(PATCHED, json.dumps(row, ensure_ascii=False))
    assert "+x = '\u2028'" in diff


def test_files_api_diff_is_refused_at_the_listing_limit(monkeypatch):
    monkeypatch.setattr(files_api, "LISTING_LIMIT", 2)
    assert _files_api_diff(PATCHED) != ""
    assert _files_api_diff(PATCHED, {**PATCHED, "filename": "docs/b.md"}) == ""


def test_preload_does_not_follow_symlink_outside_checkout(monkeypatch, tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    secret = tmp_path / "outside.txt"
    secret.write_text("PRIVATE_OUTSIDE_CHECKOUT")
    (checkout / "linked.py").symlink_to(secret)
    monkeypatch.setattr(
        core.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=""),
    )
    context = core.build_agent_context(
        "owner/repo", "+++ b/linked.py\n@@ -0,0 +1 @@\n+x", checkout
    )
    assert "PRIVATE_OUTSIDE_CHECKOUT" not in context
    assert "### Current contents of `linked.py`" not in context


def test_source_import_without_distribution_metadata(monkeypatch):
    import importlib.metadata
    import runpy

    import gptme_review

    def missing_version(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing_version)
    namespace = runpy.run_path(gptme_review.__file__)
    assert namespace["__version__"] == "0.0.0+unknown"


def test_unstructured_completion_defaults_to_no_training(monkeypatch):
    sent = []

    def post(payload, **kwargs):
        sent.append(payload.copy())
        return {
            "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]
        }

    monkeypatch.setattr(core, "_post_openrouter", post)
    monkeypatch.setattr(core, "_response_usage", lambda *a, **kw: {})
    content, _ = core.openrouter_completion(
        "private prompt", model="example/model", api_key="test", timeout=1
    )
    assert content == "answer"
    assert sent[0]["provider"]["data_collection"] == "deny"
