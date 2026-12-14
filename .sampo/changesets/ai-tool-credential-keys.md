---
pypi/posthog: patch
---

`posthog.ai`: more tool credentials are replaced with `[REDACTED]` in `$ai_tools` and in OpenTelemetry tool definitions. A Google Interactions MCP tool (`"type": "mcp_server"`) now has its `headers` and `authorization` masked, like an `mcp` tool. Gemini credential keys and tool fields are matched whatever their case or separators, so `API_KEY`, `api-key` and `Auth-Config` are masked like `api_key` and `authConfig`. A tool dict with one of the Gemini tool fields the capture-ai spec lists (`googleMaps`, `retrieval`, ...) is now treated as a Gemini tool even when google-genai isn't imported, which the LangChain and OpenTelemetry paths can hit. Function declarations are still left as sent. A tool entry that can't be read (too deeply nested, cyclic, or whose `model_dump()` fails) is captured as a stub with only its `type` instead of raising into the provider call.
