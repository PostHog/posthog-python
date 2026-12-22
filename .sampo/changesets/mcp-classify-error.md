---
pypi/posthog: minor
---

Add `classify_error` to the MCP `instrument()` options and `error_expected` to `capture_tool_call()`, so a server can mark errors it returns by design. `$mcp_error_message` no longer includes the conversation handle that the SDK adds to an `isError` result.
