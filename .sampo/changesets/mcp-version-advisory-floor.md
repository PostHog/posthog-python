---
pypi/posthog: patch
---

`posthog.mcp`: `instrument()` now warns when the installed MCP SDK is older than `mcp` 1.30 on the 1.x line or 2.2 on the 2.x line, because earlier releases have known security advisories. This is only a warning; `mcp` remains an unpinned peer dependency.
