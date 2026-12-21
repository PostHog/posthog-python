---
pypi/posthog: patch
---

Read a flag whose value is the empty string as disabled, as the SDK specs require. `get_feature_flag_result` now returns `enabled=False` with `variant=""`, `feature_enabled` and `FeatureFlagEvaluations.is_enabled` return `False`, and `$feature_flag_called` reports `$feature_flag_response` as `""` instead of `true`.
