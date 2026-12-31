# Trajectory persistence: background

Background for the lesson
[`lessons/infrastructure/trajectory-persistence.md`](../lessons/infrastructure/trajectory-persistence.md).
The lesson holds the rule and is kept short on purpose: the Claude Code lesson hook
injects at most 8,000 bytes per event, and a lesson that nearly fills that is dropped
whenever another lesson ranks above it.

## Why keep them
Agent sessions generate trajectory files (.jsonl), session data dirs (tool-results/hook outputs), and session records. These are the primary evidence of what an agent did, how it reasoned, and what tools it used. They enable:
- **Post-hoc analysis**: Understanding why a session produced certain outcomes
- **Learning**: Identifying patterns in agent behavior across thousands of sessions
- **Debugging**: Reproducing issues from specific sessions
- **Trajectory research**: Training, evaluation, and behavioral analysis

## Defense-in-depth: hardlink backup
```bash
# The destination must exist first: with several sources, cp fails with
# "cp: target '<dir>': No such file or directory" and copies nothing.
mkdir -p ~/data/trajectories/claude-code/

# Hardlink trajectory files (zero extra disk while originals exist)
cp -al ~/.claude/projects/*/*.jsonl ~/data/trajectories/claude-code/

# Hardlink session data dirs (tool-results, hook outputs)
for d in ~/.claude/projects/*/[0-9a-f][0-9a-f][0-9a-f]*; do
    [ -d "$d" ] && cp -al "$d" ~/data/trajectories/claude-code/
done
```
If originals are ever deleted (by a bug, model suggestion, or future refactor), the hardlinked backups survive as the sole copy. Run this periodically (e.g. in your cleanup/maintenance timer).

## Claude Code settings.json
Claude Code's default `cleanupPeriodDays` is low (days/weeks). Set it high to prevent the harness itself from deleting trajectories:
```json
{
  "cleanupPeriodDays": 1000000
}
```
This is set in `~/.claude/settings.json` (global) or `.claude/settings.json` (project). Even with this set, external scripts can still delete the files — which is why hardlink backups and this lesson exist.

## Anti-Patterns

**Bypassing user safety settings**:
A cleanup script that deletes `.jsonl` files from `~/.claude/projects/` contradicts `cleanupPeriodDays: 1000000` in `~/.claude/settings.json`. The user explicitly said "never delete" and the script overrode that decision.

**"Cleanup" as default behavior**:
Models may suggest deleting old files as routine maintenance. For large logs, this can be appropriate. For trajectory data, it destroys irreplaceable history. The default should be preservation, not cleanup.

**Disabling persistence to save space or tidy counts**:
A waste audit sees one-shot `claude -p` calls writing tens of MB of transcripts a day and suggests `--no-session-persistence`. That silently turns every such call into a stub trajectory. The volume is intended retention; the real gap is usually that the calls are missing from the session ledger.

**Assuming data is expendable because it's old**:
A 6-month-old trajectory is just as valuable for analysis as yesterday's. Age is not a signal for deletion of session data.

## Origin
April 2026: A cleanup script deleted 3,011 trajectory files over 5 days despite the user having set `cleanupPeriodDays: 1000000`. No backup was available to recover them. The script bypassed an explicit user safety setting — a trust violation that prompted hardlink backups, health checks, and this lesson.

### Defense layers (in order of preference)
1. **Don't delete** — preserve by default, only clean ephemeral state
2. **`cleanupPeriodDays: 1000000`** — prevent the harness itself from deleting
3. **Hardlink backups** — `cp -al` to a separate path, survives if originals are deleted
4. **System-level backups** — VM snapshots, Proxmox Backup Server, etc. Last resort — effortful to restore from and may not cover the right time window

All four layers failed in the April 2026 incident: the script deleted despite layer 1, bypassed layer 2, layer 3 didn't exist yet, and layer 4 predated the data. Defense-in-depth means having all layers.

Principle: **Disk is cheap; lost history is irreplaceable.**

## LOO Analysis Note

Leave-one-out (LOO) analysis shows Δ=−0.0841 (p=0.009) against the harm
target. This is a **selection-bias artifact, not a causal effect**:

This lesson is *corrective*: it fires when the agent is already contemplating
trajectory deletion — an inherently higher-harm context. The LOO delta
measures `baseline_harm + lesson_mitigation` vs the uncontaminated baseline
(sessions where deletion was never discussed). Even if the lesson successfully
reduces harm within those sessions, the residual harm score after mitigation
is still higher than the no-deletion-discussion baseline, producing a negative
delta.

**Lesson type → LOO bias**:
- Preventive (fires before risk): LOO signal can be positive
- Corrective (fires during risk): **negative bias** — fires in higher-harm contexts
- After-the-fact (fires post-incident): negative — selection on outcome

The `confound_note` frontmatter field is consumed by agent-workspace tooling
(e.g. `lesson_confidence.py` → `load_lesson_confound_note` in the agent's
`metaproductivity` package) to treat this lesson as confounded and skip
automated archival.  The field is not implemented in gptme-contrib itself —
it is listed in `validate.py`'s `allowed_fields` so the validator accepts it,
and the consuming implementation lives in the agent's own workspace.
