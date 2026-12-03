---
pypi/posthog: minor
---

`posthog.mcp`: add `capture_parameters`, `capture_responses` and `capture_error_messages` to `MCPAnalyticsOptions`.

All three default to `True`, so nothing changes unless you set one.

- `capture_parameters=False` sends no `$mcp_parameters` on any event, `$mcp_initialize` included. Argument names (`$mcp_input_keys`) are still sent.
- `capture_responses=False` sends no `$mcp_response` on `$mcp_tool_call`, and keeps only the `method` (and an elicitation's `mode`) of each request in `$mcp_input_requests`.
- `capture_error_messages=False` sends `Tool <name> returned an error` as `$mcp_error_message` and the `$exception` value. A failed `tools/list` or resource request names its method the same way.

An option that is off skips the payload before any work: the SDK does not serialize, sanitize or truncate it. Dropping the same properties in `before_send` still pays that cost on every call.
