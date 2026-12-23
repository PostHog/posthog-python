---
pypi/posthog: patch
---

Close the PostHog context of a Celery task that ends with `Ignore` or `Reject`. It was left open, so events captured in another task could get the wrong distinct ID.
