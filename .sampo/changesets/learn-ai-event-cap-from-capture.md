---
pypi/posthog: minor
---

The AI lane now follows the AI event cap PostHog reports for your project. Capture sends the cap in a `PostHog-Max-Event-Bytes` header on every AI endpoint response, and the SDK uses it as the AI event limit, raising or lowering it. It ignores a reported cap below 1,000,000 bytes. Until the first response, the limit is 12,000,000 bytes of serialized properties instead of 8 MiB.

`capture_ai_max_event_bytes` now defaults to unset and accepts 1 to 48,000,000. When set, the SDK uses the smaller of it and the reported cap, and logs one warning if the reported cap is lower. It is also a module setting, `posthog.capture_ai_max_event_bytes`.

An AI event PostHog refuses as too large (an `ai_event_too_big` drop, or a 413 for a request carrying only that event) is resent once without its content, with the same uuid, even when retries are off. `on_error` reports it only if the resend is refused too.
