---
pypi/posthog: minor
---

`posthog.mcp`: record the optional capabilities a request declares in `_meta["io.modelcontextprotocol/clientCapabilities"]` (MCP revision 2026-07-28) as `$mcp_client_capabilities`, a sorted array of tokens such as `["elicitation", "elicitation.form", "sampling"]` built from the object's keys, never its values. It is read from each request's own `_meta` on every instrumented server and is sent on every MCP event for that request except `$exception`, including `[]` when the client declared nothing optional. Requests without the key are unchanged. `PostHogMCP.capture_tools_list`, `capture_initialize`, `capture_missing_capability` and `capture_feedback` take a new `request_meta` argument, and `capture_tool_call` and `capture_input_required` set the property from the `request_meta` they already accept.
