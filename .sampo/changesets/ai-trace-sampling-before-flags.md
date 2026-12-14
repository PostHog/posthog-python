---
posthog: patch
---

`ai_trace_sample_rate` now drops a sampled-out AI event before `send_feature_flags` evaluation, so it no longer makes a flag request
