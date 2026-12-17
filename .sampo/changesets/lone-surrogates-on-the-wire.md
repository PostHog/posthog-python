---
pypi/posthog: patch
---

Stop losing the whole batch when a string holds a lone surrogate. An event whose name, `distinct_id`, `$session_id` or `$window_id` holds one is now dropped with a warning, and one in a property or option is sent as U+FFFD.
