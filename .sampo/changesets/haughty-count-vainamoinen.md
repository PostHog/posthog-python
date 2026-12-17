---
pypi/posthog: patch
---

`posthog.mcp`: stop listing every FastMCP tool on each call when parameter injection (`context`, `enable_conversation_id`, `capture_model`) is off, so custom middleware no longer sees an extra `tools/list` request per tool call.
