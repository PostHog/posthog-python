---
posthog: minor
---

Add `ai_trace_sample_rate` option and `POSTHOG_AI_TRACE_SAMPLE_RATE` environment variable to sample AI observability events (`$ai_*`) by trace ID across `Client`, `AsyncClient` / `AsyncPosthog`, and module-level `posthog` setup using deterministic SHA-1 hashing matching feature flag bucketing.
