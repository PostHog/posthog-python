---
pypi/posthog: patch
---

Local evaluation of `semver_*` feature flag filters now matches `/flags`. Pre-release and build suffixes are no longer ignored, leading zeros are accepted (`3.08`), and invalid versions, including `1.2.3.4` and `V1.2.3`, return `False` without a `/flags` request. `posthog.feature_flags.parse_semver` follows the same parsing rules.
