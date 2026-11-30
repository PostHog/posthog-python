---
pypi/posthog: patch
---

Local evaluation now chooses the evaluator of each flag definition by its configuration version. Definitions in the current format are evaluated as before, and the definitions request is unchanged. With a `flag_definition_cache_provider`, a client that loads definitions from the cache that differ from the ones it fetched, such as those another release wrote, drops its ETag, so its next request gets the whole definitions instead of `304`.
