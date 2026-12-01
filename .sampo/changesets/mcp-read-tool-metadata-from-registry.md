---
pypi/posthog: patch
---

`posthog.mcp`: read `$mcp_tool_description` and `$mcp_tool_category` on `$mcp_tool_call` events from the server's registered tool when the tool is called, instead of only from an earlier `tools/list`. A call that arrives before any listing, or after the registered tool changed, now reports the registered values, and a server that varies its listing no longer changes them depending on which listing came last. A raw low-level server has no registry, so it keeps using the last listing.
