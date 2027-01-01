---
pypi/posthog: patch
---

Local evaluation now reads a holdout from the top level of a flag in the newer configuration format and applies it before the flag's rules. A held-out user gets the flag's default value, even when a rule needs a person property the call did not pass. `$feature_flag_called` for a held-out user has no rule ID or rule type. A flag with a holdout inside an experiment rule falls back to a `/flags` request, or is unresolved with `only_evaluate_locally=True` and the reason `unsupported_definition`.
