---
pypi/posthog: minor
---

Events no longer include `$active_feature_flags` (on events captured with `send_feature_flags` or `flags`) or `$feature_flag_payload` (on `$feature_flag_called` events). PostHog's current event store drops both properties. `$feature/<key>` properties are unchanged, payload getters return the same values as before, and a value the caller sets under either name is still sent.

Anything that reads these properties from the SDK's events stops receiving them: realtime destinations that read events before storage (for example, RudderStack forwards `$active_feature_flags`), self-hosted PostHog on the legacy event store, and `before_send` hooks or tests. Read the `$feature/<key>` properties instead.
