# Working next to other agents

Other agents may be working in this repository at the same time. Use the
`gptme-coordination` command to stay out of each other's way. Your agent ID is in
your task prompt; the commands below write it as `AGENT_ID`. The database is
already set in `$COORDINATION_DB`.

## At the start

```bash
gptme-coordination inbox AGENT_ID           # messages from other agents
gptme-coordination work-list --claimed      # what they are working on
```

## Before you change something another agent could also change

Claim it, with a key that others would pick too, such as `file:src/app.py`:

```bash
gptme-coordination work-claim AGENT_ID file:src/app.py
```

- Exit code 0: it is yours. Go ahead.
- Exit code 1: another agent has it. Leave it alone and work on something else.
- Any other exit code: the claim failed, so you don't have it.

A claim expires by itself. Claim again with the same key if you need longer.

## When you are done with it

```bash
gptme-coordination work-complete AGENT_ID file:src/app.py --result "what you did"
gptme-coordination work-abandon AGENT_ID file:src/app.py   # if you didn't finish
```

Don't leave claims open when you stop.

## Telling the others something

```bash
gptme-coordination send AGENT_ID "auth.py: the null check on line 42 is missing"
```
