"""Commits and created PRs from agy shell output.

Separate from ``agy``, which belongs to the transcript layer and may not import
``signals``.
"""

from __future__ import annotations

import re

from .agy import agy_command_results
from .signals import (
    _COMMIT_FAILED_RE,
    _COMMIT_RE,
    _has_pr_create_command,
    _ordered_deliverable_details,
    _record_created_prs,
    _record_deliverable_detail,
    _stated_commit_subjects,
)
from .shell_parse import _strip_heredoc_bodies, has_git_commit_command


_COMPOUND_SPLIT_RE = re.compile(r"&&|\|\||;|\n")
_QUIET_STEP_RE = re.compile(
    r"\s*(git\s+(add|stage|status|push)\b|cd\b"
    # "cat > msg" left after its heredoc body is stripped: writes a file, prints nothing.
    r"|cat\s*>>?\s*\S+\s*$)"
)


def _only_quiet_steps_around_commit(command: str) -> bool:
    """True when every step is a commit (in command position) or a git/cd step that prints no commit line."""
    # Heredoc bodies (a commit message fed to "git commit -F -" or written to a
    # file first) are data, not steps.
    return all(
        has_git_commit_command(step) or _QUIET_STEP_RE.match(step)
        for step in _COMPOUND_SPLIT_RE.split(_strip_heredoc_bodies(command))
        if step.strip()
    )


def _same_subject(observed: str, stated: str) -> bool:
    # Exact, unlike signals._subject_matches: here the line may come from an
    # earlier step, and an older "fix: ..." must not match a stated "fix".
    return observed.split() == stated.split()


def _stated_subject_lines(matches: list[re.Match[str]], stated: list[str]) -> list[re.Match[str]]:
    """For each stated subject, the last output line carrying it.

    Git prints its own "[branch sha] subject" line after anything an earlier
    step printed, so the last line with the subject is the one this commit made.
    """
    chosen: list[re.Match[str]] = []
    for subject in stated:
        found = [m for m in matches if _same_subject(m.group(2).strip(), subject)]
        if found and found[-1] not in chosen:
            chosen.append(found[-1])
    return sorted(chosen, key=lambda m: m.start())


def add_agy_commits_and_prs(signals: dict, msgs: list[dict]) -> None:
    """Add commits and created PRs found in agy shell output to *signals*."""
    git_commits: list[str] = []
    prs_submitted: list[str] = []
    pr_urls: list[str] = []
    detail_by_value: dict[str, dict[str, object]] = {}
    for command, output, exit_code in agy_command_results(msgs):
        if exit_code == 0 and _has_pr_create_command(command):
            _record_created_prs(output, "run_command", prs_submitted, pr_urls, detail_by_value)
        if not has_git_commit_command(command):
            continue
        # A failed command or a failed commit proves nothing, even when an
        # earlier step printed an old line with the stated subject.
        if exit_code not in (0, None) or _COMMIT_FAILED_RE.search(output):
            continue
        # Earlier parts of a compound command can print old "[branch sha] subject"
        # lines. Prefer lines whose subject this command asked to commit.
        matches = list(_COMMIT_RE.finditer(output))
        stated = _stated_commit_subjects(command)
        chosen = _stated_subject_lines(matches, stated)
        if not chosen:
            # No subject to match: -F, --no-edit, an editor, or text the shell
            # rewrites (backslashes) before git prints it. Exit 0 only proves the
            # whole command succeeded, so also require that nothing but the commit
            # (and quiet git/cd setup) ran: any other part may have printed the
            # "[branch sha]" line. Compound commands are skipped, not guessed at.
            if not _only_quiet_steps_around_commit(command):
                continue
            chosen = matches if not stated else matches[-1:]
        for commit_match in chosen:
            subject = commit_match.group(2).strip()
            commit_value = f"{subject} ({commit_match.group(1)})"
            git_commits.append(commit_value)
            _record_deliverable_detail(
                detail_by_value,
                value=commit_value,
                kind="commit",
                provenance_class="session_committed",
                evidence={"source": "trajectory", "tool_name": "run_command"},
            )
    signals["git_commits"] = list(dict.fromkeys(git_commits))
    signals["prs_submitted"] = prs_submitted
    signals["deliverables"] = list(
        dict.fromkeys(signals["git_commits"] + signals["file_writes"] + pr_urls)
    )
    signals["deliverable_details"] = _ordered_deliverable_details(
        signals["deliverables"], detail_by_value
    )
