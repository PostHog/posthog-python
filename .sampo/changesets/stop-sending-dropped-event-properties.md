---
pypi/posthog: patch
---

Events no longer include properties PostHog does not store: `$active_feature_flags` on events captured with `send_feature_flags` or `flags`, and `$feature_flag_payload` on `$feature_flag_called` events. `$feature/<key>` properties are unchanged, payload getters return the same values as before, and a value the caller sets under either name is still sent.
