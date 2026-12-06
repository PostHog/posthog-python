---
pypi/posthog: patch
---

`posthog.ai.openai`: declare `$ai_cache_reporting_exclusive: false` on generations that report cache reads or writes. OpenAI-shaped usage counts cached tokens inside `prompt_tokens` / `input_tokens`, but ingestion infers exclusive reporting from Claude model names, so Claude models called through OpenAI-compatible hosts such as OpenRouter had their cached tokens billed twice. A caller-supplied `$ai_cache_reporting_exclusive`, or input and cache token counts passed in `posthog_properties`, still take precedence: the SDK then declares nothing of its own, for streamed generations too (including Gemini's).
