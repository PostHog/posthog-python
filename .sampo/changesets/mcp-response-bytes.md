---
pypi/posthog: minor
---

MCP analytics: record the size of each tool result as `$mcp_response_bytes` on `$mcp_tool_call`. It is the UTF-8 byte length of the result's `content` and `structuredContent` as compact JSON, measured before redaction and truncation and without anything the SDK adds. With `capture_responses=False` it is still sent, rounded up to the next 1,024 bytes so it does not give short answers away; delete it in `before_send` to send no size. `PostHogMCP.capture_tool_call` measures the `response` you pass.
