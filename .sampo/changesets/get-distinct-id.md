---
pypi/posthog: minor
---

Added `posthog.get_distinct_id()` and `Client.get_distinct_id()`, a local read that returns the distinct ID the SDK would attribute an event to right now. It returns the current context's distinct ID when `identify_context()` has set one, and `None` when no ambient identity is available. It captures no event, makes no network request, and does not require the SDK to be configured.
