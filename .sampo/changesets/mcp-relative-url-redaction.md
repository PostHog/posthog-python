---
pypi/posthog: patch
---

`posthog.mcp`: credentials in relative URLs are now redacted from captured MCP events, the same way as in absolute URLs. This covers a scheme-relative `//user:pass@host/` and a path-relative reference with a query or fragment, such as `/callback?code=…`, `./cb?token=…`, `?access_token=…` or `#access_token=…`, whether it appears in prose, as a whole string, or nested in a URL field value. Bare paths such as `/docs/intro` are unchanged.
