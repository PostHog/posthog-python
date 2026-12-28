---
pypi/posthog: minor
---

Add local feature flag evaluation support for the `icontains_multi` and `not_icontains_multi` property operators in `posthog.feature_flags`. Flags using these operators now evaluate locally (including known-absent keys and explicit `None` properties) without falling back to `/flags`.
