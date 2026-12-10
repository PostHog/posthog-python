---
pypi/posthog: patch
---

`posthog.mcp`: credentials in relative URLs are now redacted from captured MCP events, the same way as in absolute URLs. This covers a scheme-relative `//user:pass@host/` and a path-relative reference with a query or fragment, such as `/callback?code=…`, `./cb?token=…`, `?access_token=…` or `#access_token=…`, whether it appears in prose, as a whole string, or nested in a URL field value. Bare paths such as `/docs/intro` are unchanged.

A URL nested in a field value is now redacted whole when decoding it would hide its credentials (an encoded `/` or `?` in a password, or a `+` in a signature). A field value that reads as a field list (`a=1&password=x`, `a=1; password=x`) is redacted, while a redirect path such as `/auth/login?r=/home` is kept. Empty field values are kept as written, so code such as `session?.token` is not redacted.
