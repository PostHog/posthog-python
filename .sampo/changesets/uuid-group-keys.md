---
pypi/posthog: patch
---

Fix group feature flags that were off when the group key was a `uuid.UUID`, such as `groups={"organization": organization.id}`. Since 8.9.0, local evaluation treated a `UUID` key as a missing group. Conditions on that group didn't match, so these flags were usually `False`, and no request was sent to PostHog. Local evaluation now uses the text that a request sends for a `UUID`, `date` or `datetime` key. A key that is a `str` enum member now also gets the rollout of its value on Python 3.11 and newer, as it does in PostHog. Until you upgrade, pass the key as text, such as `str(organization.id)`.
