---
pypi/posthog: patch
---

The last-resort secret detector no longer redacts lowercase or uppercase identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics kept replacing these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. In a single-case value of up to 256 characters whose parts are words, one letter and a number (`p95`), or numbers with a short unit (`30`, `7d`), `_`, `-` and `.` no longer count as symbols. Single-case passphrases whose numbers are separate words, such as `vortex-17-jigsaw-quartz`, have the same shape and are now captured too. Passphrases with digits on their words, mixed-case tokens and capitalized passphrases are redacted as before.
