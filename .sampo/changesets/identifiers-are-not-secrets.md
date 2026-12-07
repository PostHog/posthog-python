---
pypi/posthog: patch
---

The last-resort secret detector no longer redacts lowercase or uppercase identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics replaced these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. A single-case value of up to 256 characters is now kept when each part is a word, one letter and a number (`p95`), or a number with a short unit (`30`, `7d`). Single-case passphrases whose number is a separate word, such as `vortex-17-jigsaw-quartz`, have the same shape and are now captured too. Passphrases with digits on their words, mixed-case tokens and capitalized passphrases are redacted as before.
