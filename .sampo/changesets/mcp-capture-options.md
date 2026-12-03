---
pypi/posthog: minor
---

`posthog.mcp`: add `capture_parameters`, `capture_responses` and `capture_error_messages` to `MCPAnalyticsOptions`. All three default to `True`; one set to `False` skips building that payload, not only sending it.
