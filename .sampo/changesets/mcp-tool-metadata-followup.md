---
pypi/posthog: patch
---

`posthog.mcp`: report the right `$mcp_tool_description` and `$mcp_tool_category` for calls pinned to a tool version on FastMCP 3, calls through FastMCP 3 application middleware, and cold calls to raw low-level servers that set `resolve_original_tool`.
