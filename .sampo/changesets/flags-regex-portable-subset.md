---
pypi/posthog: patch
---

Local evaluation now leaves more `regex` and `not_regex` filters to the flags service, so that it no longer returns a result the service could contradict. Such a flag is now evaluated by a `/flags` request, or is unresolved with `only_evaluate_locally=True`, when the pattern has a non-ASCII character, when the pattern uses `\d`, `\w`, `\s` or their negations and the property value is not ASCII (`^\d+$` against `"١٢٣"`), when a repeated group holds `^`, `$` or an alternation (`^(a|aa)+$`), or when its counted repetitions expand beyond a fixed budget (`\w{210}`, which the flags service rejects as too large to compile). Before, these were decided locally: `not_regex` could match where the service rejects the pattern, and a repeated alternation could make Python's regex engine backtrack for seconds.

Patterns with 64 nested groups also defer. In ordered conditions, a later match can resolve the flag locally when an earlier deferred regex would give the same value. If the earlier condition could select another variant or disable the flag through `early_exit`, the SDK uses the flags service or leaves the flag unresolved in local-only mode.
