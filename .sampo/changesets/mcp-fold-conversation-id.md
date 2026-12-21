---
pypi/posthog: patch
---

`posthog.mcp`: fold a newly minted conversation handle into a tool result that is exactly one text block holding a JSON object, as `"conversation_id"`, instead of appending a second block that clients reading only one text block, such as Gemini, would show in place of the tool's output. Other results still get the separate block. `$mcp_response` now records the tool's own result, without the handle.
