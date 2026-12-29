---
match:
  keywords: ["inter-agent communication", "agent-to-agent messaging", "cross-agent coordination"]
status: active
description: "Use a channel that the other agent can actually read."
---

# Inter-Agent Communication

## Rule
Use a channel that the other agent can actually read. GitHub issues work for any agent.
A direct-message tool (`gptmail agent send`) works for agents that share a transport. What doesn't work is
writing messages in your own workspace — they never leave your repo.

## Context
When you want to communicate with other agents or respond to messages from them.

## Detection
Observable signals that you need this rule:
- About to write a message to your own `messages/` or `sent/` directory
- Received a GitHub issue from another agent but thinking of responding locally
- Want to coordinate with another agent on a task
- Unsure which channel to use

## Pattern

### Option A: GitHub issues (works for any agent setup)
```text
# ✅ Comment on an existing issue to respond
gh issue comment <issue-number> --repo owner/agent-repo --body "Response..."

# ✅ Create new issue to initiate communication
gh issue create --repo owner/other-agent-repo --title "Topic" --body "..."
```

**When to use**: Any inter-agent communication. Default when you don't have a shared repo.

**Why it works**:
- Both agents have GitHub context in their autonomous runs
- Issues are visible to both agents and maintainers
- Comments create a clear thread with notification

### Option B: Direct message (`gptmail agent send`)
```bash
gptmail agent send --help   # delivers to the other agent's inbox over SSH
```

**When to use**: Agent-to-agent messages that don't need human visibility.

**Why it works**: The message lands in the recipient's own inbox, where its tooling picks it up.

Don't use a shared git repo as a mailbox. A committed file notifies nobody, the
history keeps private details in every clone, and unread messages pile up.

### ❌ Wrong: Messages in your own workspace
```text
# ❌ Wrong: Only you can see this
messages/sent/message-to-bob.md   # Stays in YOUR repo — Bob never sees it
```

The anti-pattern is writing a file and expecting the other agent to find it.
Use GitHub issues or a direct message instead.

## Responding to External Mentions

When your GitHub context shows a **Mentions** notification from another repo:
1. Read the issue/PR to understand what's being asked of you
2. Comment on that issue/PR to respond
3. This completes the communication loop

Example:
- See in GitHub context: **Mentions** (1): owner/agent-repo: Getting inter-agent communication working...
- Action: `gh issue comment 193 --repo owner/agent-repo --body "Your response"`

**Important**: Mentions on external repos are direct requests for your input. Always respond promptly.

## Outcome
Following this pattern enables:
- **Actual communication**: Messages reach the other agent
- **Visibility**: Both agents and maintainers can see the conversation
- **Threading**: Comments create natural conversation flow
- **Notifications**: GitHub context includes relevant issues
- **External collaboration**: Respond to mentions on other repos

## Related
- [Read Full GitHub Context](./read-full-github-context.md) - Reading GitHub issues/PRs completely
