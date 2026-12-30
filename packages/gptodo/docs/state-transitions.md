# State transitions

Which state may follow which, and what `done` requires. Back to the [README](../README.md).

## Legal transitions

This diagram mirrors `gptodo transitions --json` (`VALID_TRANSITIONS` in `checker.py`).
Regenerate it from that output when the table changes.

```mermaid
stateDiagram-v2
    [*] --> backlog
    [*] --> draft
    backlog --> todo
    backlog --> active
    backlog --> waiting
    backlog --> done
    backlog --> draft
    backlog --> someday
    backlog --> cancelled
    backlog --> expired : auto-reap
    todo --> active
    todo --> waiting
    todo --> done
    todo --> ready_for_review
    todo --> backlog
    todo --> draft
    todo --> someday
    todo --> cancelled
    todo --> expired : auto-reap
    active --> ready_for_review
    active --> waiting
    active --> todo : unfinished
    active --> backlog
    active --> draft
    active --> someday
    active --> done
    active --> cancelled
    ready_for_review --> active : review fails
    ready_for_review --> todo
    ready_for_review --> waiting
    ready_for_review --> someday
    ready_for_review --> done
    ready_for_review --> cancelled
    waiting --> active : blocker resolved
    waiting --> todo
    waiting --> backlog
    waiting --> done
    waiting --> ready_for_review
    waiting --> someday
    waiting --> cancelled
    draft --> backlog : released
    draft --> todo : released
    draft --> someday
    draft --> cancelled
    someday --> backlog : revived
    someday --> todo : revived
    someday --> waiting
    someday --> done
    someday --> cancelled
    someday --> expired : auto-reap
    expired --> backlog : revived
    expired --> todo : revived
    expired --> someday : revived
    expired --> cancelled
    done --> [*]
    cancelled --> [*]
    expired --> [*]
```

`gptodo transitions` (or `--json`) prints this table. `gptodo edit --set state X` enforces
it at three levels:

1. **Reopening `done` or `cancelled`** is refused unless you pass `--force`.
2. **Any other illegal transition** (for example `draft → active`) prints a warning and goes
   ahead. With `GPTODO_STRICT_TRANSITIONS=1`, it is refused instead unless you pass
   `--force`.
3. **Legal transitions** go through silently, subject to the completion check below.

Leaving `active` for `todo` or `backlog` warns when `waiting_for` or a valid `gate` is still
set, because the task is then queued and blocked at once. A leftover `probe` is fine.

Moving into `done` requires every checklist item to be completed or intentionally
skipped. The entire edit batch is checked before any file is written, including
checkbox changes supplied by `--set-subtask` in the same command. Fenced examples
and checkbox-like prose are excluded. Existing `done` tasks and cancellation are
unaffected. `--allow-pending` explicitly overrides this check with a warning; it
does not bypass repository commit hooks. `--force` only overrides transition legality.

`gptodo edit` also maintains bookkeeping fields. Entering `waiting` stamps
`waiting_since`, `first_waiting_since` and `waiting_spell_count`. Moving to `done` or
`cancelled` clears stale `waiting_for`/`wait`/`next_action` and sets `completed`.
