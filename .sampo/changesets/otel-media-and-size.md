---
pypi/posthog: minor
---

`posthog.ai.otel`: an explicit `enable_full_ai_capture=False`, on the `client` passed to `PostHogSpanProcessor` or `PostHogTraceExporter` or at module level, now also replaces base64 media in exported spans with placeholders. Media is still sent by default. Spans too large for one request are now sent without their content, with `$ai_content_removal_reason`, and requests are split by size as well as by span count, so one large span no longer fails the others. A span still too large without its content is dropped with a warning. The `enable_full_ai_capture` default is now `None` (unset); the client attribute is still `False` when unset.
