---
pypi/posthog: patch
---

Route a PostHog Cloud app host to its region's ingestion host however the origin is spelled. A host configured as `https://EU.posthog.com:443/` (uppercase hostname, explicit default port) was kept as the app host instead of becoming `https://eu.i.posthog.com`, so capture went to the app host. Custom hosts, and Cloud hosts with a path prefix or a non-default port, are still kept as configured.
