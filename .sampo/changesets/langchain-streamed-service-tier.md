---
pypi/posthog: patch
---

`posthog.ai.langchain`: set `$ai_service_tier` for streamed and OpenAI Responses API calls. LangChain reports the served tier only on the message for these, so the handler left it out and flex and priority calls were priced at the standard rate.
