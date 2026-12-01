---
pypi/posthog: minor
---

feat(emails): `emails.send` from code takes `headers`, email headers that PostHog puts on the email, and `tags`, names and values that PostHog adds to the email's events as `$email_tags`. A template send refuses both before any request.
