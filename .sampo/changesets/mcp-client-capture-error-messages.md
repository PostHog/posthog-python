---
pypi/posthog: minor
---

`posthog.mcp`: add `capture_error_messages` to `PostHogMCP`; set to `False`, a failure sends `Tool <name> returned an error` as its text and keeps its type, stack and status.
