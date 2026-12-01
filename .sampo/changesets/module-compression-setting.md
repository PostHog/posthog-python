---
posthog: minor
---

Add a module-level `compression` setting, so the global client can set analytics request-body compression like an explicit `Posthog` client's `capture_compression`. It takes precedence over `POSTHOG_CAPTURE_COMPRESSION`. It is not named `capture_compression` because that would shadow the `posthog.capture_compression` module.
