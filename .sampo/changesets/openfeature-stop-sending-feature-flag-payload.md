---
pypi/openfeature-provider-posthog: minor
---

`$feature_flag_called` events captured when the provider resolves a flag no longer include `$feature_flag_payload`, because the posthog-python release that ships with this version stops sending it. PostHog's current event store drops this property. Resolved flag values, including payloads returned by object resolution, are unchanged.

Anything that reads `$feature_flag_payload` from these events stops receiving it: realtime destinations that read events before storage, self-hosted PostHog on the legacy event store, and `before_send` hooks or tests.
