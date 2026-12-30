---
pypi/posthog: minor
---

Add `classify_error` to the MCP `instrument()` options and `error_expected` to `capture_tool_call()`, so a server can mark errors it returns by design.

An explicit error type is now redacted like other free text, and a blank one counts as no type.
