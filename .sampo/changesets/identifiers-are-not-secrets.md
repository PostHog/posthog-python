---
pypi/posthog: patch
---

The last-resort secret detector no longer flags snake_case, kebab-case or Title_Snake_Case identifiers that contain a number, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics kept replacing these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and code variables in error tracking masked them. Random tokens split by separators, and known key formats, are still redacted.
