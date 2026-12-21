---
pypi/posthog: patch
---

Stop an unparseable timestamp from losing events. A non-string, non-`datetime` `timestamp` (such as a Unix epoch number or a `date`) is now replaced with the current UTC time and logged, like an invalid string, instead of dropping the event with `AttributeError`. A timestamp that `before_send` sets and that can't be parsed is handled the same way, instead of failing every event in its batch.
