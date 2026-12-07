---
pypi/posthog: patch
---

The last-resort secret detector no longer counts `_`, `-` and `.` as symbols, so identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`, are no longer redacted. MCP analytics kept replacing these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. A separator now changes nothing: a value is judged as if it had none, so all-lowercase values with digits pass with or without separators, and mixed-case tokens and passphrases are still redacted.
