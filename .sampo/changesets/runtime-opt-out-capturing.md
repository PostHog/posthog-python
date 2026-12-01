---
pypi/posthog: minor
---
Added `opt_out_capturing()`, `opt_in_capturing()` and `is_opted_out()` on `Posthog`, `AsyncPosthog` and the module-level client. While opted out, capture calls are dropped silently with no network request; feature flag evaluation keeps working.
