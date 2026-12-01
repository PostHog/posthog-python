---
pypi/posthog: patch
---

Local evaluation of config version 2 flags reads dates without a UTC offset and relative dates in the project's timezone, from the new `timezone` field of the flag definitions. When the definitions have no timezone, or one that does not resolve here (for example without the `tzdata` package on Windows), a rule that needs it no longer reads such a date in UTC: the flag falls back to a remote evaluation, or is unresolved with `only_evaluate_locally=True`. Dates with an offset and epoch numbers still evaluate locally. A `flag_definition_cache_provider` receives the field as `timezone`.
