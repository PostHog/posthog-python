---
pypi/posthog: patch
---

`posthog.ai.gemini`: capture `$ai_tools` when `config` is passed as a dict (`GenerateContentConfigDict`), as google-genai accepts. Only a `GenerateContentConfig` object recorded its tools before; credentials in dict tools are masked the same way.
