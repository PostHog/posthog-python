---
pypi/posthog: patch
---

Stop `capture` raising `OverflowError` when a property value is a number beyond float range, such as a huge `Fraction`. It is now sent as `null`, matching a huge `Decimal` or a non-finite float property, and the rest of the event is kept.
