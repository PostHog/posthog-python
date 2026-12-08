---
pypi/posthog: patch
---

Local evaluation now leaves a flag in the newer configuration format to the flags service when its boolean default is null, or when a `gt`, `gte`, `lt` or `lte` filter value is a string that is not a finite decimal number, such as `"abc"`, `"Infinity"` or `"1e999"`. Such a flag falls back to a `/flags` request, or is unresolved with `only_evaluate_locally=True` and the reason `unsupported_definition`, as for any other definition the SDK cannot read.
