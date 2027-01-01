#!/usr/bin/env python3
"""
Create a pull request for a lesson file.

Usage:
    ./create-pr.py <lesson-file> [--scores <scores-file>] [--conversation <link>] [--dry-run]
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import click
import yaml

#: Seconds without data before git gives up on an HTTP origin; by default it never
#: does. Killing git from here instead would leave its network helper running.
FETCH_STALL_SECONDS = 60


def validate_lesson(lesson_path: Path) -> tuple[bool, list[str]]:
    """
    Validate a lesson file has required sections and proper format.

    Returns:
        (valid, errors) where valid is True if lesson is valid, errors is list of issues
    """
    errors = []

    # Check file exists
    if not lesson_path.exists():
        return False, [f"File not found: {lesson_path}"]

    content = lesson_path.read_text(encoding="utf-8")

    # Check for YAML frontmatter
    if not content.startswith("---\n"):
        errors.append("Missing YAML frontmatter (should start with '---')")

    # Parse frontmatter
    try:
        parts = content.split("---\n", 2)
        if len(parts) < 3:
            errors.append("Invalid frontmatter structure")
        else:
            frontmatter = yaml.safe_load(parts[1])
            if not isinstance(frontmatter, dict):
                errors.append("Frontmatter is not a dictionary")
            else:
                # Check for match section
                if "match" not in frontmatter:
                    errors.append("Missing 'match' section in frontmatter")
                else:
                    match = frontmatter["match"]
                    if not isinstance(match, dict):
                        errors.append("'match' section must be a dictionary")
                    else:
                        # Check for keywords or tools
                        has_keywords = bool(match.get("keywords"))
                        has_tools = bool(match.get("tools"))
                        if not (has_keywords or has_tools):
                            errors.append(
                                "Lesson must have at least one keyword or tool in match section"
                            )
    except yaml.YAMLError as e:
        errors.append(f"YAML parsing error: {e}")

    # Check for required sections
    required_sections = [
        "# ",  # Title
        "## Rule",
        "## Context",
        "## Failure Signals",
        "## Anti-pattern",
        "## Recommended Pattern",
        "## Fix Recipe",
        "## Rationale",
        "## Verification Checklist",
        "## Origin",
    ]

    for section in required_sections:
        if section not in content:
            errors.append(f"Missing required section: {section}")

    return len(errors) == 0, errors


def _literal_pathspec(path: Path) -> str:
    """Stop git from reading `[`, `*` or `?` in a path as a glob."""
    return f":(literal){path.as_posix()}"


def _origin_has_commit(repo_root: Path, branch_name: str, commit: str) -> bool:
    """Whether the branch on origin is at commit; False if it cannot be checked."""
    ref = f"refs/heads/{branch_name}"
    try:
        push_url = subprocess.check_output(
            ["git", "remote", "get-url", "--push", "origin"],
            text=True,
            cwd=repo_root,
        ).strip()
        refs = subprocess.check_output(
            ["git", "ls-remote", push_url, ref],
            text=True,
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            timeout=15,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return f"{commit}\t{ref}" in refs.splitlines()


def _undo_lesson_branch(
    repo_root: Path,
    original_ref: str,
    start_sha: str,
    branch_name: str,
    relative_path: Path,
    original_index: str,
    intent_to_add: bool,
    lesson_commit: str | None = None,
) -> None:
    """Return to the original ref, preserving lesson contents and staging.

    A plain checkout would delete a new lesson or revert local edits. First
    rewind without touching the working tree, switch back, then restore only
    the lesson's original index entry. Keep the published commit on success;
    delete the retry-blocking branch on failure. Stop at the first failed step.
    """
    pathspec = _literal_pathspec(relative_path)
    for args in (
        # Drop the lesson commit; the index and working tree stay as they are
        ["reset", "--soft", start_sha],
        ["reset", "-q", start_sha, "--", pathspec],
        ["checkout", original_ref],
        ["reset", "-q", original_index, "--", pathspec],
        *([["add", "-N", "--", pathspec]] if intent_to_add else []),
        ["branch", "-f", branch_name, lesson_commit]
        if lesson_commit
        else ["branch", "-D", branch_name],
    ):
        if subprocess.run(["git", *args], cwd=repo_root).returncode != 0:
            # post-checkout can fail after the switch completed. Verify the
            # actual ref before deciding whether index restoration is safe.
            if args[0] == "checkout":
                actual_ref = subprocess.check_output(
                    ["git", "rev-parse", "--symbolic-full-name", "HEAD"],
                    text=True,
                    cwd=repo_root,
                ).strip()
                expected_ref = (
                    "HEAD"
                    if original_ref == start_sha
                    else f"refs/heads/{original_ref}"
                )
                if actual_ref == expected_ref:
                    continue
            print(
                f"⚠️  Cleanup stopped at `git {' '.join(args)}`; "
                f"check branch {branch_name}"
            )
            return


def create_lesson_pr(
    lesson_file: Path,
    judge_scores: dict | None = None,
    conversation_link: str | None = None,
    dry_run: bool = False,
) -> bool:
    """
    Create a PR for a lesson file.

    Steps:
    1. Validate the lesson
    2. Create a git branch
    3. Commit the lesson
    4. Push the branch
    5. Create a PR with context

    Returns True if successful, False otherwise.
    """
    # Get repo root from git
    try:
        repo_root = Path(
            subprocess.check_output(
                ["git", "rev-parse", "--show-toplevel"], text=True
            ).strip()
        )
    except subprocess.CalledProcessError:
        print("❌ Not in a git repository")
        return False

    # Validation reads content, whereas git would commit the symlink itself.
    if lesson_file.is_symlink():
        print(f"❌ Lesson file must not be a symlink: {lesson_file}")
        return False

    # Validate lesson first
    valid, errors = validate_lesson(lesson_file)
    if not valid:
        print("❌ Lesson validation failed:")
        for error in errors:
            print(f"  - {error}")
        return False

    # Parse lesson to extract title and category
    content = lesson_file.read_text(encoding="utf-8")
    title_match = re.search(r"^# (.+)$", content, re.MULTILINE)
    if not title_match:
        print("❌ Could not extract lesson title")
        return False

    title = title_match.group(1)

    # Determine category from file path
    # Assume path is like lessons/workflow/my-lesson.md or lessons/tools/my-tool.md
    # Resolve parent directories before checking repository containment.
    try:
        relative_path = (lesson_file.parent.resolve() / lesson_file.name).relative_to(
            repo_root.resolve()
        )
    except ValueError:
        print(f"❌ Lesson file is outside the repository: {lesson_file}")
        return False
    parts = relative_path.parts
    if len(parts) >= 3 and parts[0] == "lessons":
        category = parts[1]
    else:
        category = "workflow"  # default

    # Create slug from filename
    slug = lesson_file.stem

    # Create branch name
    branch_name = f"lesson/{category}-{slug}"

    print(f"📝 Creating PR for lesson: {title}")
    print(f"   Category: {category}")
    print(f"   Branch: {branch_name}")
    print(f"   File: {relative_path}")

    if dry_run:
        print("🔍 Dry run - would create PR but not actually doing it")
        return True

    pathspec = _literal_pathspec(relative_path)
    start_sha = current_branch = lesson_commit = ""
    branch_created = pushed = False
    try:
        # Store current branch (or the commit itself when HEAD is detached)
        start_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            cwd=repo_root,
        ).stdout.strip()
        current_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            cwd=repo_root,
        ).stdout.strip()
        if current_branch == "HEAD":
            current_branch = start_sha

        # The lesson branch starts at HEAD, so anything not yet on the PR's base
        # would be published along with the lesson.
        base_ref = "refs/remotes/origin/master"
        subprocess.run(
            [
                "git",
                "-c",
                "http.lowSpeedLimit=1",
                "-c",
                f"http.lowSpeedTime={FETCH_STALL_SECONDS}",
                "fetch",
                "--quiet",
                "origin",
                f"+refs/heads/master:{base_ref}",
            ],
            check=True,
            cwd=repo_root,
        )
        extra_commits = subprocess.check_output(
            ["git", "log", "--format=%h %s", f"{base_ref}..HEAD"],
            text=True,
            cwd=repo_root,
        ).splitlines()
        if extra_commits:
            print(
                f"❌ {current_branch} has {len(extra_commits)} commit(s) that are "
                "not on origin/master and would be published with the lesson:"
            )
            for commit in extra_commits[:10]:
                print(f"  - {commit}")
            print("   Run this from a branch without them, such as a new worktree.")
            return False

        # Snapshot staging before git add replaces the lesson's index entry.
        original_index = subprocess.run(
            ["git", "write-tree"],
            check=True,
            capture_output=True,
            text=True,
            cwd=repo_root,
        ).stdout.strip()

        # A tree omits intent-to-add entries; preserve that flag separately.
        intent_to_add = bool(
            subprocess.check_output(
                [
                    "git",
                    "diff",
                    "--name-only",
                    "--diff-filter=A",
                    "--",
                    pathspec,
                ],
                text=True,
                cwd=repo_root,
            ).strip()
        )

        # Create separately: checkout hooks may fail after switching branches.
        print(f"📌 Creating branch: {branch_name}")
        subprocess.run(["git", "branch", branch_name], check=True, cwd=repo_root)
        branch_created = True
        subprocess.run(["git", "checkout", branch_name], check=True, cwd=repo_root)

        # Add the lesson file
        print(f"➕ Adding file: {relative_path}")
        subprocess.run(
            ["git", "add", "--", pathspec],
            check=True,
            cwd=repo_root,
        )

        # Commit only the lesson: other staged work stays staged and unpushed
        commit_msg = f"feat(lessons): add {title}"
        print(f"💾 Committing: {commit_msg}")
        subprocess.run(
            ["git", "commit", "-m", commit_msg, "--", pathspec],
            check=True,
            cwd=repo_root,
        )
        lesson_commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, cwd=repo_root
        ).strip()

        # Push branch
        print(f"🚀 Pushing branch: {branch_name}")
        subprocess.run(
            ["git", "push", "origin", branch_name],
            check=True,
            cwd=repo_root,
        )
        pushed = True

        # Create PR body
        pr_body = f"""## New Lesson: {title}

**Category**: {category}
**File**: `{relative_path}`

### Validation
✅ Lesson validated successfully

"""

        if judge_scores:
            pr_body += "### Judge Scores\n"
            pr_body += "```yaml\n"
            pr_body += yaml.dump(judge_scores, default_flow_style=False)
            pr_body += "```\n\n"

        if conversation_link:
            pr_body += f"""### Context
**Conversation**: {conversation_link}

"""

        pr_body += """### Review Checklist
- [ ] Lesson follows template format
- [ ] Rule is clear and actionable
- [ ] Failure signals are specific and detectable
- [ ] Fix recipe is step-by-step
- [ ] Verification checklist is testable
- [ ] Automation hooks are implementable

"""

        # Create PR
        print("📄 Creating pull request...")
        pr_result = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--title",
                commit_msg,
                "--body",
                pr_body,
                "--base",
                "master",
                "--head",
                branch_name,
            ],
            check=True,
            capture_output=True,
            text=True,
            cwd=repo_root,
        )

        pr_url = pr_result.stdout.strip()
        print(f"✅ PR created: {pr_url}")

    except (subprocess.CalledProcessError, OSError, KeyboardInterrupt) as e:
        print(f"❌ Error creating PR: {e}")
        if hasattr(e, "stderr") and e.stderr:
            print(f"   Error output: {e.stderr}")

        if branch_created:
            _undo_lesson_branch(
                repo_root,
                current_branch,
                start_sha,
                branch_name,
                relative_path,
                original_index,
                intent_to_add,
            )
        # An interrupt or dropped connection can follow the remote ref update
        if lesson_commit and not pushed:
            pushed = _origin_has_commit(repo_root, branch_name, lesson_commit)
        if pushed:
            print(
                f"ℹ️  {branch_name} is already on origin. Open the PR with "
                f"`gh pr create --head {branch_name}` rather than rerunning."
            )

        if isinstance(e, KeyboardInterrupt):
            raise
        return False

    # Preserve both the published branch and the user's local lesson edits.
    print(f"🔙 Returning to branch: {current_branch}")
    _undo_lesson_branch(
        repo_root,
        current_branch,
        start_sha,
        branch_name,
        relative_path,
        original_index,
        intent_to_add,
        lesson_commit,
    )

    return True


@click.command()
@click.argument(
    "lesson_file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--scores",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to judge scores JSON file",
)
@click.option(
    "--conversation",
    type=str,
    default=None,
    help="Link to conversation that generated the lesson",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate and show what would be done, but don't create PR",
)
def main(
    lesson_file: Path, scores: Path | None, conversation: str | None, dry_run: bool
):
    """Create a pull request for a lesson file."""
    # Load judge scores if provided
    judge_scores = None
    if scores:
        try:
            with open(scores, encoding="utf-8") as f:
                judge_scores = json.load(f)
        except json.JSONDecodeError as e:
            print(f"❌ Error parsing scores file: {e}")
            sys.exit(1)

    # Create PR
    success = create_lesson_pr(
        lesson_file,
        judge_scores=judge_scores,
        conversation_link=conversation,
        dry_run=dry_run,
    )

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
