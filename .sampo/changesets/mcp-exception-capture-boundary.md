---
pypi/posthog: patch
---

Report the capture boundary on the `$exception` an MCP tool failure sends: the event now carries `$exception_source: "mcp.tool_call"`, and `mechanism.synthetic` says whether anything was actually thrown, so a tool that returned an error result is told apart from one that raised.
