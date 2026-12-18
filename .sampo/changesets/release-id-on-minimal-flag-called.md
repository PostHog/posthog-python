---
pypi/posthog: patch
---

A minimized `$feature_flag_called` event now keeps `$release_id`. The property is static, low-cardinality runtime identity, so the capture contract keeps it on minimal events alongside `$lib` and `$os`, and flag reads stay attributable to the deploy they came from.
