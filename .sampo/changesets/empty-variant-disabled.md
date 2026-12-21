---
pypi/posthog: patch
---

Read a flag whose value is the empty string as disabled, as the SDK specs require. `get_feature_flag_result` and `FeatureFlagResult.from_flag_details` now return `enabled=False` with `variant=""`, and `feature_enabled` and `FeatureFlagEvaluations.is_enabled` return `False`, for `/flags?v=4`, legacy v1 and `/flags?v=2` (`{"enabled": true, "variant": ""}`) responses. `get_feature_flag`, `get_all_flags`, `get_all_flags_and_payloads()["featureFlags"]` and `FeatureFlagEvaluations.get_flag` return `""` (previously `True` from the first three), `$feature_flag_called` and `$feature/<key>` report `""`, and the flag is left out of `$active_feature_flags`. `get_all_flags_and_payloads()["featureFlagPayloads"]` and `get_feature_payloads()` omit payloads for such flags, as for other disabled flags.
