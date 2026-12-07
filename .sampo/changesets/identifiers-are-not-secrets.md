---
pypi/posthog: patch
---

The last-resort secret detector no longer redacts lowercase or uppercase identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics kept replacing these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. In a single-case value of up to 256 characters whose parts are words or numbers, `_`, `-` and `.` no longer count as symbols. Passphrases in a single case with a digit, and some random lowercase keys split into word-like groups such as `6xip-ieal-pd96-ur85-kah0`, have the same shape and are now captured too. Mixed-case tokens and capitalized passphrases are redacted as before.
