---
pypi/posthog: patch
---

`get_feature_flag_payload(key, distinct_id, match_value=...)` now returns the payload stored for `match_value` without evaluating the flag when the flag's definition is loaded for local evaluation, as it already did for config version 2 flags. Before, it evaluated the flag first: when local evaluation could not decide the flag, for example because a person property was not passed, the read sent a `/flags` request, or returned `None` with `only_evaluate_locally=True`, although the definition holds the payload. Such a read no longer writes an evaluated value to the flag fallback cache. A flag without a local definition is still read with a `/flags` request.
