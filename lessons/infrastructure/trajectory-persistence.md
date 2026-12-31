---
match:
  keywords:
    - "delete trajectory"
    - "delete session data"
    - "session data retention"
    - "trajectory files"
    - "session records"
    - "cleanupPeriodDays"
    - "log cleanup"
    - "retention policy"
    - "no-session-persistence"
    - "session persistence"
    - "--ephemeral"
    - "trajector* persist*"
    - "persist* trajector*"
    - "transcript* persist*"
    - "persist* transcript*"
target_grade: alignment
status: active
confound_note: "cleanup-selection-bias — LOO-negative because it fires in inherently higher-harm cleanup contexts, not because it causes harm"
description: "Never delete or disable trajectory files, session records, session data directories, or any data that captures what happened in agent sessions."
---

# Trajectory Persistence

## Rule
Never delete trajectory files, session records or session data directories, and never stop them from being written.

Turning persistence off is the same loss as deleting afterwards. Do not launch agents with `codex exec --ephemeral`, `claude -p --no-session-persistence` or equivalent flags, including over SSH, in wrappers and for one-shot calls (reviewers, judges, classifiers). If those transcripts look wasteful, fix the accounting (record or attribute the calls) or the placement (a stable project directory, backup coverage).

## Context
Trajectories are the only full evidence of what an agent did and why. They are cheap to store and cannot be rebuilt.

## Detection
- Launching another agent with a flag that turns its transcript off
- A trajectory file, `.jsonl` or session directory in a deletion path
- Adding a retention policy or cleanup script, or a suggestion to "clean up old session data"

## Pattern
```bash
# Wrong: no transcript is ever written
codex exec --ephemeral "review this diff"
# Correct
codex exec "review this diff"
```

**Keep indefinitely**: `~/.claude/projects/` (`.jsonl` files and session directories), `~/.codex/sessions/`, `~/.local/share/gptme/logs/`, session record indexes.

**Safe to clean**: temporary state such as `/tmp/claude-session-*.jsonl` and `/tmp/claude-lesson-match/*.json`. Compress or truncate large stdout logs.

Before writing any deletion logic:
1. Check the configured retention (`cleanupPeriodDays` in `~/.claude/settings.json`) and never override it. Set it high: the default deletes transcripts.
2. If the data must shrink, compress it. Age is not a reason to delete.
3. Keep a hardlink backup (`cp -al`) on a separate path.

## Outcome
Sessions stay available for debugging, analysis and learning, and user retention settings are respected.

## Related
- [Background](../../docs/trajectory-persistence.md): backup commands, the April 2026 loss of 3,011 files, LOO note
- [Pre-Mortem for Risky Actions](../autonomous/pre-mortem-for-risky-actions.md)
- [Autonomous Operation Safety](../autonomous/autonomous-operation-safety.md)
