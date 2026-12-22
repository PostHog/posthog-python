---
pypi/posthog: patch
---

Align v1 local feature-flag semver evaluation with the flags service, v2 local evaluation, and `sdk-specs`. Non-ASCII digits (such as `١٢.0.0` or `１２.0.0`) and other invalid property versions now return `False` locally without falling back to `/flags`, invalid filter definitions stay inconclusive, leading zeros on ASCII numeric core components are normalized (`3.08` -> `3.8.0`), and pre-release, build metadata, and wildcard/range matching follow the flags service rules. `posthog.feature_flags.parse_semver` uses the same normalization and validation rules.
