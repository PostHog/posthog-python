---
pypi/posthog: patch
---

`posthog.ai`: token counts passed in `posthog_properties` now win on streamed generations, as they already did on non-streamed ones. A streamed Anthropic or Gemini call replaced the caller's `$ai_cache_read_input_tokens`, `$ai_cache_creation_input_tokens` and `$ai_reasoning_tokens` with the counts the stream reported, and a streamed OpenAI call replaced `$ai_cache_creation_input_tokens`, while the event still said `$ai_tokens_source: "passthrough"`.
