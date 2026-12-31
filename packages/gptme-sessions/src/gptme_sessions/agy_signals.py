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
    _github_side_write,
    _has_pr_create_command,
    _ordered_deliverable_details,
    _record_created_prs,
    _record_deliverable_detail,
    _stated_commit_subjects,
)
from .shell_parse import (
    _mask_quoted,
    _mask_quoted_with_status,
    _strip_heredoc_bodies,
    has_git_commit_command,
)


_COMPOUND_SPLIT_RE = re.compile(r"&&|\|\||;|\n")
# "git status" prints "nothing to commit" on a clean tree after a successful
# commit, so failure text only proves the commit failed when the command exited
# nonzero -- unless it is text only a failed commit prints, whatever the exit.
_COMMIT_ABORTED_RE = re.compile(
    r"COMMIT OUTCOME UNCONFIRMED|pre-commit checks failed|hook failed|Aborting commit"
)
# One shell word: a quoted string, or a run of non-space characters that does
# not start with a quote. The alternatives must not overlap: inside the repeated
# groups below, an ambiguous word makes a non-matching step backtrack 2^n ways.
_WORD = r"""(?:"[^"]*"|'[^']*'|[^\s"']\S*)"""
# "git" in command position, after any "VAR=value" assignments and with git's
# global options before the subcommand ("git -C /tmp/wt add", gptme-contrib#3718).
_GIT_INVOCATION = (
    rf"(?:[A-Za-z_][A-Za-z0-9_]*={_WORD}?\s+)*git"
    rf"(?:\s+(?:-[Cc]\s+{_WORD}|--(?:git-dir|work-tree)(?:=|\s+){_WORD}|--no-pager))*\s+"
)
_QUIET_STEP_RE = re.compile(
    rf"\s*(?:{_GIT_INVOCATION}(add|stage|status|push)\b|cd\b"
    # "cat > msg" left after its heredoc body is stripped: writes a file, prints nothing.
    r"|cat\s*>>?\s*\S+\s*$)"
)


def _steps(command: str) -> list[str]:
    # Heredoc bodies (a commit message fed to "git commit -F -" or written to a
    # file first) are data, not steps.
    command = _strip_heredoc_bodies(command)
    # Find separators in the quote-masked text (same length), so a ";" or "&&"
    # inside a quoted commit message does not split it, then slice the original.
    # If a quote stayed open (e.g. shell syntax the masker does not track),
    # no step boundaries are trustworthy. Raw splitting can promote quoted data
    # to commands, so report uncertainty instead of guessing.
    masked, unterminated = _mask_quoted_with_status(command)
    if unterminated:
        return []
    steps: list[str] = []
    start = 0
    for sep in _COMPOUND_SPLIT_RE.finditer(masked):
        steps.append(command[start : sep.start()])
        start = sep.end()
    steps.append(command[start:])
    return [s for s in steps if s.strip()]


def _only_quiet_steps_around_commit(command: str) -> bool:
    """True when every step is a commit (in command position) or a git/cd step that prints no commit line."""
    steps = _steps(command)
    return bool(steps) and all(has_git_commit_command(s) or _QUIET_STEP_RE.match(s) for s in steps)


# Short git flags that take the rest of the token as their value ("-mquiet").
_SHORT_VALUE_FLAGS = frozenset("mFCctS")


def _asks_quiet(step: str) -> bool:
    """True when a short-flag cluster asks for quiet ("-q", "-qm", "-aq").

    "q" counts only before a value-taking flag: "-mquiet" passes "quiet" as the
    message and "-mq" passes "q", so neither is a quiet commit.
    """
    for token in _mask_quoted(step).split():
        if token == "--quiet":
            return True
        if not token.startswith("-") or token.startswith("--"):
            continue
        for char in token[1:]:
            if char == "q":
                return True
            if char in _SHORT_VALUE_FLAGS:
                break
    return False


def _has_quiet_commit(command: str) -> bool:
    """A quiet commit prints no "[branch sha]" line, so any such line is another step's."""
    return any(has_git_commit_command(s) and _asks_quiet(s) for s in _steps(command))


def _quiet_by_subject(command: str, stated: list[str]) -> list[bool] | None:
    """Quiet flag per stated subject, or None when the pairing is unclear.

    A quiet commit suppresses only its own subject: another commit in the same
    compound still prints its line. Heredoc messages are parsed only from the
    whole command, so a step whose subjects do not add up to *stated* leaves the
    pairing unclear and the caller falls back to the whole-command rule.
    """
    per_step = [
        (_asks_quiet(step), _stated_commit_subjects(step))
        for step in _steps(command)
        if has_git_commit_command(step)
    ]
    if sum(len(subjects) for _, subjects in per_step) != len(stated):
        return None
    flags: list[bool] = []
    for quiet, subjects in per_step:
        flags.extend([quiet] * len(subjects))
    return flags


def _prints_after_commit(command: str) -> bool:
    """True when a non-commit step that may print follows any commit step."""
    steps = _steps(command)
    first = next((i for i, s in enumerate(steps) if has_git_commit_command(s)), len(steps))
    return any(
        not has_git_commit_command(s) and not _QUIET_STEP_RE.match(s) for s in steps[first + 1 :]
    )


_STATUS_STEP_RE = re.compile(rf"\s*{_GIT_INVOCATION}status\b")


def _status_after_commit(command: str) -> bool:
    """True when a `git status` step follows a commit step in the command."""
    steps = _steps(command)
    first = next((i for i, s in enumerate(steps) if has_git_commit_command(s)), len(steps))
    return any(_STATUS_STEP_RE.match(s) for s in steps[first + 1 :])


def _clean_tree_text_is_status(command: str) -> bool:
    """True when "nothing to commit" can only come from a trailing `git status`.

    Needs the status step after the commit and nothing else that prints: with
    another printing step, or `;` letting `git status` exit 0 over a failed
    commit, the text may belong to the failed commit.
    """
    return _status_after_commit(command) and _only_quiet_steps_around_commit(command)


def _same_subject(observed: str, stated: str) -> bool:
    # Exact, unlike signals._subject_matches: here the line may come from an
    # earlier step, and an older "fix: ..." must not match a stated "fix".
    return observed.split() == stated.split()


def _stated_subject_lines(
    matches: list[re.Match[str]], stated: list[str], command: str
) -> list[re.Match[str]]:
    """For each stated subject, the output line this command's commit printed.

    Nothing for a quiet commit: git printed no line, so a match is stale.
    When only earlier steps may print, git's line is the last with the subject.
    When a subject is stated several times (the same message committed in two
    repos), the k-th occurrence takes the k-th-from-last matching line, so each
    real commit keeps its own line instead of collapsing onto the last one.
    When a later step may print too and several lines carry the subject, which
    one is git's is unknown, so that subject is skipped rather than guessed.
    """
    flags = _quiet_by_subject(command, stated) if stated else None
    if flags is None:
        if _has_quiet_commit(command):
            return []
        flags = [False] * len(stated)
    ambiguous_order = _prints_after_commit(command)
    chosen: list[re.Match[str]] = []
    seen: dict[tuple[str, ...], int] = {}
    for subject, quiet in zip(stated, flags):
        if quiet:
            continue
        found = [m for m in matches if _same_subject(m.group(2).strip(), subject)]
        if not found or (ambiguous_order and len(found) > 1):
            continue
        key = tuple(subject.split())
        nth = seen.get(key, 0)
        seen[key] = nth + 1
        if nth >= len(found):
            continue
        line = found[-1 - nth]
        if line not in chosen:
            chosen.append(line)
    return sorted(chosen, key=lambda m: m.start())


def add_agy_commits_and_prs(signals: dict, msgs: list[dict]) -> None:
    """Add commits, created PRs and GitHub writes found in agy shell steps to *signals*."""
    git_commits: list[str] = []
    prs_submitted: list[str] = []
    pr_urls: list[str] = []
    detail_by_value: dict[str, dict[str, object]] = {}
    gh_interactions = 0
    for command, output, exit_code in agy_command_results(msgs):
        if _github_side_write(command):
            gh_interactions += 1
        if exit_code == 0 and _has_pr_create_command(command):
            _record_created_prs(output, "run_command", prs_submitted, pr_urls, detail_by_value)
        if not has_git_commit_command(command) or not _steps(command):
            # Uncertain quoting cannot prove which step printed a commit line,
            # even at exit 0 or with a matching subject.
            continue
        # A failed commit proves nothing, even when an earlier step printed an
        # old line with the stated subject. "nothing to commit" is also what
        # `git status` prints after a successful commit, so that phrase only
        # counts as a failure when the exit is not a known 0. Unknown exit
        # (no code in the log) is not success. Abort text always counts.
        # At exit 0 the phrase is excused only by a `git status` step after the
        # commit with nothing else printing: otherwise a masked failure
        # (`... || true`, `...; git status`) exits 0 too.
        if _COMMIT_FAILED_RE.search(output) and (
            exit_code != 0
            or _COMMIT_ABORTED_RE.search(output)
            or not _clean_tree_text_is_status(command)
        ):
            continue
        # A nonzero exit means some step failed. When the other steps are only
        # git/cd setup (a push that failed, say), they print no "[branch sha]"
        # line, so a matching line is still git's own and the commit stands.
        # Any other step may have printed it, so skip rather than guess.
        if exit_code not in (0, None) and not _only_quiet_steps_around_commit(command):
            continue
        # Earlier parts of a compound command can print old "[branch sha] subject"
        # lines. Prefer lines whose subject this command asked to commit.
        matches = list(_COMMIT_RE.finditer(output))
        stated = _stated_commit_subjects(command)
        chosen = _stated_subject_lines(matches, stated, command)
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
    signals["gh_interactions"] = gh_interactions
    signals["git_commits"] = list(dict.fromkeys(git_commits))
    signals["prs_submitted"] = prs_submitted
    signals["deliverables"] = list(
        dict.fromkeys(signals["git_commits"] + signals["file_writes"] + pr_urls)
    )
    signals["deliverable_details"] = _ordered_deliverable_details(
        signals["deliverables"], detail_by_value
    )
