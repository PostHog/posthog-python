---
pypi/posthog: minor
---

MCP analytics: record the size of each tool result as `$mcp_response_bytes` on `$mcp_tool_call`. It is the UTF-8 byte length of the result's `content` and `structuredContent` as compact JSON, measured before redaction and truncation and without anything the SDK adds. The number is also sent with `capture_responses=False`, without any of the result's content.
