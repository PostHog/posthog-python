---
pypi/posthog: patch
---

`posthog.ai.otel`: spans too large for one OpenTelemetry request are now sent without their content, with `$ai_content_removal_reason`, instead of failing the whole request, and requests are split by size as well as by span count, so one large span no longer fails the others. A span still too large without its content is dropped with a warning.
