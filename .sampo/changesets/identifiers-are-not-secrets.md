---
pypi/posthog: patch
---

The last-resort secret detector no longer redacts identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics kept replacing these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. `_`, `-` and `.` no longer count as symbols when every part between them is a word or a number. A value with that shape is redacted only if it mixes upper case, lower case and digits, so passphrases in a single case and some random keys split into word-like groups, such as `6xip-ieal-pd96-ur85-kah0`, are now captured too. Mixed-case tokens and capitalized passphrases are still redacted.
