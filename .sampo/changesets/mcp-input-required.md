---
pypi/posthog: minor
---

`posthog.mcp`: record `input_required` rounds as `$mcp_input_required`, not as tool calls.

On the 2026-07-28 MCP revision, a tool can ask the user for input, such as an approval. Each question was counted as a tool call, so one approved call counted twice.

- `instrument()` sends `$mcp_input_required` for each question, with what was asked in `$mcp_input_requests`. The call that finishes is the only `$mcp_tool_call`, with the user's choice (`accept`, `decline` or `cancel`) in `$mcp_input_responses`.
- Emails, phone numbers, card numbers and credentials in a question's `message` are masked. Pre-filled form values, what the user typed and `requestState` are never sent. Other kinds of requests, such as sampling, keep only their `method`.
- A question sent to a client too old to receive it is a failed `$mcp_tool_call` with `$mcp_error_type: "input_required"`.
- Custom dispatchers read `PreparedToolResult.input_requests`, record questions with the new `PostHogMCP.capture_input_required()`, and pass `input_responses=` to `capture_tool_call()`.
- `capture_tool_call()` logs a warning and sends nothing when its `response` is a question, unless `is_error=True`.
