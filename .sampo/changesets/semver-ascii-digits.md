---
pypi/posthog: patch
---

Reject semver values with non-ASCII digits in local flag evaluation. A version such as `١٢.0.0` (Arabic-Indic) or `１２.0.0` (fullwidth) was read as `12.0.0`, so a `semver_*` filter could match a value that the flags service and the other SDKs treat as not a version. It now falls back to server evaluation like any other invalid version.
