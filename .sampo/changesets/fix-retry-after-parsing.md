---
pypi/posthog: patch
---

Clamp negative `Retry-After` values to `0`, ignore non-finite values (`nan`, `inf`, `-inf`), treat naive UTC HTTP dates (such as `-0000`) as UTC, and handle `OverflowError` and `IndexError` from malformed `Retry-After` dates without crashing.
