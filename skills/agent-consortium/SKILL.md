---
name: agent-consortium
description: Orchestrate several full coding-agent harnesses (Codex, Antigravity/agy, Claude Code, gptme) on the same hard question. Each works independently with tools, then they critique each other's drafts, and the orchestrator writes one synthesized recommendation. Optionally, they then split execution into builder and reviewer roles. Use for plans, architecture and infra decisions where one model's blind spots are costly and the answer depends on live evidence, not just reasoning.
license: MIT
compatibility: "Requires at least two agent CLIs (codex, agy, claude, gptme) and optionally tmux"
metadata:
  author: erik
  version: "0.1.0"
  tags: [multi-agent, consensus, review, orchestration, planning]
  requires_tools: [shell]
  requires_skills: []
---

# Agent consortium

The agentic sibling of the [`gptme-consortium`](../../plugins/gptme-consortium/README.md) plugin.
`gptme-consortium` sends one question to several models through the API and has an arbiter
merge the answers in one shot. Use it when the answer can come from reasoning alone.

**agent-consortium** runs whole agent harnesses instead. Each one reads files, runs read-only
commands, queries live systems and searches the web before answering. Then each critiques the
other's draft, so concessions and leftover disagreements are explicit before anyone writes a
synthesis. Use it when the answer depends on evidence the models must gather themselves (logs,
metrics, configs, prices), and a wrong premise is expensive.

## When to use it

- A plan or design that one model wrote and that you want checked against reality.
- Decisions where the models' failure modes differ. Different vendors usually miss different things:
  one investigates the environment broadly, another catches accounting and test-design errors.
- Not for quick questions: a two-round consortium costs about 2 × (agents) full sessions. Use
  `gptme-consortium` or a single agent for those.

## Roles

- **Orchestrator** (you): writes the brief, dispatches, waits, reads every output in full, and
  writes the synthesis. Keep your own prior conclusions **out of the brief** unless you deliberately
  want them attacked, because the agents will anchor on them.
- **Members**: two or more harnesses on different model families, for example Codex (GPT), agy
  (Gemini), Claude Code (Claude) or gptme (any provider).

## Workflow

### 0. Brief (one file, shared by all)
Write `<dir>/brief.md`:
- the question and the artifact under review;
- the facts already measured, each with its source;
- the specific questions to answer;
- the rules: read-only except the member's own output file, no commits, nothing outward (no
  PRs, issues or messages), keep API use low, and tag every claim *measured (with source or
  command)* or *estimated*.

Ask for this output shape: recommendation first, then answers to the questions, then a concrete
**deciding test** (what, where, how long, pass/fail thresholds), then a phased plan, then open
questions for the decision-maker.

### 1. Independent round
Send every member the same prompt: "Read brief.md and do what it says. Work independently: do
not read anything under `<dir>/` except your own output file. Write to `<dir>/<member>.md`.
Reply with a 5-line summary." (`consortium.py send` appends the completion marker.)

### 2. Cross-critique round
Each member reads the other draft(s) and writes `<dir>/<member>-critique.md` with three parts:
- (a) where the other is right and what it now concedes;
- (b) where the other is wrong or unsupported, **verified with read-only checks**;
- (c) its revised recommendation and deciding test, in at most 20 lines.

Name the specific disagreements you saw in round 1 so the critiques are focused. Members must not
edit their round-1 file.

### 3. Stop or continue
Stop when the revised recommendations agree on the decision and differ only in parameters that
are the decision-maker's call. Run another round only if they still disagree on a fact that a
check could settle. Two rounds were enough in practice.

### 4. Synthesis (orchestrator)
Write one doc containing:
- the recommendation;
- a "where they converged" table that says **who conceded what**;
- the measured facts that drove the concessions;
- the deciding test with gates;
- the open decisions, and what each answer would change.

Spot-check any number the recommendation hinges on yourself. Both members can share a wrong
premise, for example a price estimate that an invoice would settle.

### 5. Execution (optional)
If the decision-maker approves the plan, split the work by strength rather than having both do
everything:
- give the **builder** role to the member that explored the environment best;
- give the **reviewer** role (adversarial review of the builder's harness and numbers) to the
  member whose critique caught the accounting or design errors.

Write a separate execution brief with hard limits (memory and disk caps, no privilege
escalation, a timebox with a stop rule) and a `progress.log` the builder appends to at each milestone.

## Driving the members

Pick one of two modes.

**A. Interactive panes (tmux).** The human opens each harness in a pane next to the orchestrator.
This is best when the human wants to watch or step in. `scripts/consortium.py` sends a prompt as
literal text plus Enter, and waits for a DONE marker in the pane and/or an output file:

```bash
S=skills/agent-consortium/scripts/consortium.py
$S panes                                      # list panes in this tmux window
$S send %50 "Read brief.md and do what it says ..."   # prints marker: DONE-<id>
$S send %51 --file round2-prompt.txt          # prompt read from a file (kept single-line)
$S wait %50=out/neon.md %51=out/astra.md --timeout 3h   # pane=file pairs; both must finish
```

Every `send` appends an instruction to end the reply with `DONE-<id>`, using a fresh id, and
records it per pane. `wait` treats a member as finished when its output file exists **and** the
pane shows that exact line. A DONE left over from an earlier round, or a member that created its
file early and is still editing it, doesn't count.

**B. Headless.** Use this for scripted or background runs:

```bash
codex exec -s workspace-write -o out/astra.last.md "$(cat prompt.txt)"   # Codex
agy -p --print-timeout 0 "$(cat prompt.txt)" > out/neon.last.md          # Antigravity
claude -p "$(cat prompt.txt)" > out/claude.last.md                       # Claude Code
gptme -n --non-interactive "$(cat prompt.txt)"                           # gptme
```

Run the members in parallel (background jobs) and join them afterwards. A fresh headless session
per round loses the round-1 context. Either use the harness's resume (`codex exec resume --last`,
`agy -c`) or have the round-2 prompt name the member's own round-1 file.

## Pitfalls

- **Anchoring.** Members that see the orchestrator's verdict tend to confirm it. Keep it out of the brief, or label it explicitly as a claim to attack.
- **Shared working tree.** Members edit nothing but their own files. Commits come from the
  orchestrator only, after the members are idle, so pre-commit stashing can't eat their work.
- **Members verify, the orchestrator decides.** A concession is information, not authority. The
  synthesis must still check the facts it hinges on.
- **Outward actions** (PRs, issues, messages, deploys) need the human's explicit per-item approval,
  even when the plan says to do them.
- **Quota.** Each member is a full session. Check usage (`agy usage`, `codex` status) before a third round.

## Example

A Firecracker snapshot-and-fork CI plan was reviewed by Gemini 4 Neon (agy) and GPT-6.3 Astra
(Codex), with Claude Code orchestrating. In round 1 Neon did the deeper host inventory, and Astra
did the critical-path accounting and designed paired controls. In round 2 Neon conceded four
points, the largest being that a same-commit snapshot saves zero setup for the first fork, and
Astra conceded two. The synthesis turned "build it" into "one paired trial day against warm-stack
controls". The orchestrator's own invoice check then corrected a cost estimate that both members
had shared.
