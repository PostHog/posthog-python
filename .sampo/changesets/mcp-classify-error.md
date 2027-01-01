---
pypi/posthog: minor
---

Add `classify_error` to the MCP `instrument()` options and `error_expected` to `capture_tool_call()`, so a server can mark errors it returns by design.

An explicit error type now has personal data redacted, and random-looking keys too when it is more than one word. A blank one counts as no type.
