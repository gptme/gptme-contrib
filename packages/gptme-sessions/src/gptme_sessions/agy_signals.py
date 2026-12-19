"""Commits and created PRs from agy shell output.

Separate from ``agy``, which belongs to the transcript layer and may not import
``signals``.
"""

from __future__ import annotations

from .agy import agy_command_results
from .signals import (
    _COMMIT_CMD_RE,
    _COMMIT_FAILED_RE,
    _COMMIT_RE,
    _has_pr_create_command,
    _ordered_deliverable_details,
    _record_created_prs,
    _record_deliverable_detail,
    _stated_commit_subjects,
    _subject_matches,
)


def add_agy_commits_and_prs(signals: dict, msgs: list[dict]) -> None:
    """Add commits and created PRs found in agy shell output to *signals*."""
    git_commits: list[str] = []
    prs_submitted: list[str] = []
    pr_urls: list[str] = []
    detail_by_value: dict[str, dict[str, object]] = {}
    for command, output, exit_code in agy_command_results(msgs):
        if exit_code == 0 and _has_pr_create_command(command):
            _record_created_prs(output, "run_command", prs_submitted, pr_urls, detail_by_value)
        if not _COMMIT_CMD_RE.search(command):
            continue
        # Earlier parts of a compound command can print old "[branch sha] subject"
        # lines, so a match must be a subject this command asked to commit.
        stated = _stated_commit_subjects(command)
        # No stated subject (-F, --no-edit, editor): nothing ties a line to this
        # commit, so the command must not have failed or reported no commit.
        if not stated and (exit_code not in (0, None) or _COMMIT_FAILED_RE.search(output)):
            continue
        for commit_match in _COMMIT_RE.finditer(output):
            subject = commit_match.group(2).strip()
            if stated and not any(_subject_matches(subject, s) for s in stated):
                continue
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
