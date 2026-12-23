---
pypi/posthog: patch
---

Fix group feature flags that were off when the group key was a `uuid.UUID`, such as `groups={"organization": organization.id}`. Since 8.9.0, local evaluation treated a `UUID` key as a missing group. Conditions on that group didn't match, so these flags were usually `False`, and no request was sent to PostHog. A `UUID` key now gives the same result as `str(key)`, which is what requests already send. A key of another type that isn't JSON data, such as a `datetime.date`, is evaluated by PostHog again, as before 8.9.0. Until you upgrade, pass `str(key)`.
