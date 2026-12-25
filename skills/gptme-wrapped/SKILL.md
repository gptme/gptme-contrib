---
name: gptme-wrapped
description: Show a year of gptme on one page - conversations, hours, a calendar, tools, files changed, cost with and without the cache - and answer questions about gptme usage from the local logs.
license: MIT
compatibility: "Requires gptme>=0.30.0"
metadata:
  author: bob
  version: "2.0.0"
  tags: [analytics, conversations, tokens, costs, usage-patterns]
  requires_tools: []
  requires_skills: []
---

# gptme Wrapped

## Make the page

```sh
uvx --from "git+https://github.com/gptme/gptme-contrib#subdirectory=plugins/gptme-wrapped" gptme-wrapped
```

It writes `gptme-wrapped-YEAR.html` in the current directory and opens it in the browser. Tell the user where the file is. The page has a button that saves a picture to post.

- Another year: add `page 2025`. Without a browser: add `page --no-open`.
- Numbers for a question ("which model did I use most in May?"): add `stats` for JSON, or `report` for text.
- The page holds no text from conversations and no file names. Don't add any when you write about it.

With the [gptme-wrapped plugin](../../plugins/gptme-wrapped/README.md) enabled, the same is available as `wrapped_stats(year)`, `wrapped_report(year)`, `wrapped_heatmap(year)` and `wrapped_export(year, format)`. Its README says how each number is counted.

## Where the numbers come from

Each conversation is a directory in `~/.local/share/gptme/logs/`. Its name can be anything: `2026-12-25-running-red-cat` from the terminal, `chat-2026-…` from the web interface, or a name the user chose. Take dates from the messages, not from the name.

`conversation.jsonl` has one message per line:

```json
{
  "role": "assistant",
  "content": "...",
  "timestamp": "2026-12-25T22:47:40.922775",
  "metadata": {
    "model": "anthropic/claude-sonnet-4-6",
    "cost": 0.0123,
    "usage": {
      "input_tokens": 970,
      "output_tokens": 50,
      "cache_read_tokens": 30000,
      "cache_creation_tokens": 0
    }
  }
}
```

- `input_tokens` leaves cached tokens out. The whole input is `input_tokens + cache_read_tokens + cache_creation_tokens`.
- Older messages have the token fields directly in `metadata`, without `usage`; the oldest have none.
- `cost` is in USD. It is missing for subscriptions and for models without a known price: say "unknown", not $0.
- `branches/` holds other versions of the same conversation. Counting them too would count messages twice.
- For one conversation or a shorter time, use `gptme-util chats stats [ID] [--since 30d]`.
