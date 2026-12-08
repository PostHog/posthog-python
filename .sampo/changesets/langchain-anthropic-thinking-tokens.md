---
pypi/posthog: patch
---

The LangChain callback handler now captures Anthropic thinking tokens as `$ai_reasoning_tokens` with langchain-anthropic before 1.5.5. Those versions leave them out of `usage_metadata`, so the handler reads `output_tokens_details.thinking_tokens` from the raw Anthropic usage when no other reasoning count is reported.
