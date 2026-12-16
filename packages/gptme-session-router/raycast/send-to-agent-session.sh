#!/bin/bash
# Raycast script command: send a request to the agent session it belongs to
# (session-router route). Sent at once when the router is confident; otherwise a
# picker opens in tmux. A notification arrives when the session answers.
# Install: symlink into a Raycast script-commands directory.
#
# Required parameters:
# @raycast.schemaVersion 1
# @raycast.title Send to Agent Session
# @raycast.mode compact
#
# Optional parameters:
# @raycast.icon 📨
# @raycast.packageName Agents
# @raycast.argument1 { "type": "text", "placeholder": "request" }
# @raycast.description Route a request to the running agent session it belongs to, or start a new one

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
# Raycast runs outside tmux: name the server so the picker and new windows land there.
if [ -z "$TMUX" ] && sock=$(tmux display-message -p '#{socket_path}' 2>/dev/null) && [ -n "$sock" ]; then
	export TMUX="$sock,0,0"
fi
out=$(session-router route --source raycast "$1" 2>&1)
rc=$?
echo "$out" | tail -n 1
exit $rc
