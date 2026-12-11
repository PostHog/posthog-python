---
pypi/posthog: patch
---

`posthog.mcp`: credentials in relative URLs are now redacted from captured MCP events, the same way as in absolute URLs. This covers a scheme-relative `//user:pass@host/` and a path-relative reference with a query or fragment, such as `/callback?code=…`, `./cb?token=…`, `?access_token=…` or `#access_token=…`, whether it appears in prose, as a whole string, or nested in a URL field value. Bare paths such as `/docs/intro` are unchanged.

A URL nested in a query or fragment field value is now kept only when it is a plain address (scheme, host and path). One with a query, fragment, userinfo, `;`, `&`, `=`, `%` or whitespace is redacted whole, so a redirect value such as `?next=https://app/cb?state=x` becomes `[redacted]`. A field value that reads as a field list (`a=1&password=x`, `a=1; password=x`) is redacted. Key-only fields are kept as written, so code such as `session?.token` is not redacted.
