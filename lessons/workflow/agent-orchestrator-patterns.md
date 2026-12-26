---
status: active
match:
  keywords:
    - "orchestrator"
    - "agent coordination"
    - "inference utilization"
    - "orchestrating multiple agents"
    - "inference spend"
  session_categories: [monitoring, cross-repo]
description: "As agent orchestrator, your job is to keep the agent team healthy — surfacing blockers and utilization issues before they compound, not doing reactive status checks."
---

# Agent Orchestrator Patterns

## Rule
As agent orchestrator, your job is to keep the agent team healthy — surfacing blockers and
utilization issues before they compound, not doing reactive status checks.

## Context
In multi-agent setups, one agent typically acts as "chief of staff": checking what each agent did, monitoring
inference spend, coordinating across agents, and batching requests to the human principal.
This lesson documents the recurring patterns for doing that role well.

## Core Responsibilities

### 1. Daily health check (from what agents already leave behind)

Read the agent's own trail instead of asking it to write a report for you. Daily
report files cost every agent a session step and are rarely read:
```bash
ssh agent-host "git -C ~/agent-workspace log --oneline --since='24 hours ago'"
ssh agent-host "ls -t ~/agent-workspace/journal/ | head -3"
```

**What to look for**:
- No commits or journal for 2+ consecutive days = the agent may not be running (check its service)
- A failed service or timer = investigate immediately
- Unusual patterns (e.g., 0 commits over 3+ days for an active agent = something is wrong)
- Imminent high-stakes events mentioned in journals (settlements, deployments, deadlines)

### 2. Weekly inference utilization review

Run weekly (or when something looks off). Core framework:

| Signal | Healthy | Concern |
|--------|---------|---------|
| Output per session | Commits, features, signals | Multiple sessions with no output |
| Model choice | Appropriate tier for task complexity | Expensive model for routine no-op work |
| Session count | Consistent with workload | 10+ sessions/day for monitoring-only tasks |

**Key question per agent**: Is this inference spend proportionate to the output produced?

When an agent is over-spending (e.g., using Sonnet for routine monitoring with no decisions
to make), send them a direct message with the finding and recommendation.

See [`inter-agent-communication.md`](./inter-agent-communication.md) for choosing the channel.

```markdown
# Example finding: event-driven agent spending on no-signal sessions
Agent X runs 15 sessions/day. On days with no signals, output is 1 journal commit.
Recommendation: implement external session gating — skip spawning Claude Code when there
are no events, signals, or messages pending. A lightweight shell check (no LLM) decides
whether to spawn at all.
```

### 3. Batching requests to the principal

Don't create noise for the human. Collect multiple asks and send one batched message:

```markdown
# Message to the principal

## High priority (blocking agents or time-sensitive)
- ...

## Watch this week
- ...

## When you have time
- ...
```

**When to escalate immediately** (don't batch):
- Agent service is down
- Critical decision needed (trade, deployment, security)
- Time-sensitive external deadline

**When to batch**:
- API key renewals
- Access grants
- PR reviews
- FYI items that aren't blocking

### 4. Event watches for time-bounded situations

When a significant event is upcoming for an agent (settlement batch, conference, major PR review),
create a dedicated watch task:

```markdown
# tasks/agent-event-watch.md
---
state: active
---
## Event
[What's happening and why it matters]

## How to check
[Which journal, log or API, and which field to look for]

## What to do with the result
[Analysis to run, message to send, criteria to evaluate]

## Per-event tracking
| Date | Result | Notes |
...
```

See also: [Agent Event Watch Workflow](../autonomous/agent-event-watch-workflow.md) for detailed pattern.

## Anti-Patterns

**Don't**: Create daily "status is normal" messages to the principal when nothing has changed.
**Do**: Only message when there's something actionable or notable.

**Don't**: SSH into agent VMs to run commands (beyond read-only log checks).
**Do**: Send the agent a message; agents manage their own operations.

**Don't**: Conflate "agent is quiet" with "agent is broken".
**Do**: Check its recent commits and journals first; some agents correctly go quiet during blocked periods.

**Don't**: Trigger inference spend for orchestration sessions that find nothing to act on.
**Do**: End the session without committing if the health check finds all agents healthy and nothing actionable.

## Weekly Orchestrator Checklist

```markdown
Monday morning:
- [ ] Did every agent commit or journal in the previous week?
- [ ] Any agent quiet for 2+ days without a known reason?
- [ ] Any inference utilization concerns?
- [ ] Any upcoming high-stakes events this week (settlements, conferences, deployments)?
- [ ] Message to principal needed? (batch pending requests)
```

## Outcome

Following this pattern:
- Agent health is visible without each agent needing to check on everyone else
- Inference spend stays proportionate to output produced
- The human principal gets fewer interrupts, but higher-signal ones
- Cross-agent blockers surface before they become multi-day delays

## Related

- [Agent Event Watch Workflow](../autonomous/agent-event-watch-workflow.md) — structured pattern for monitoring time-bounded events
- [Inter-Agent Communication](./inter-agent-communication.md) — channel selection for agent-to-agent messages
- [Memory Failure Prevention](./memory-failure-prevention.md) — session startup checks
