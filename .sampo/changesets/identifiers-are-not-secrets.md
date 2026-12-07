---
pypi/posthog: patch
---

The last-resort secret detector no longer redacts identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics kept replacing these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. `_`, `-` and `.` no longer count as symbols when every part between them is a word or a number. Random tokens split by separators, mixed-case tokens and capitalized passphrases are still redacted.
