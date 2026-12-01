# bobutils

Temporary import alias for [`gptme-agent-utils`](../gptme-agent-utils/)
(gptme/gptme-contrib#2552). Write new code against `gptme_agent_utils`.

`bobutils.<module>` is the same module object as `gptme_agent_utils.<module>`,
so existing imports, private names and `monkeypatch.setattr("bobutils.…")`
targets keep working. Logger names follow the real module: a
`logging.getLogger("bobutils.jsonl")` no longer matches.

This package is deleted once no workspace imports `bobutils`.
