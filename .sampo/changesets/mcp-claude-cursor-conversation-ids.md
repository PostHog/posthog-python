---
pypi/posthog: minor
---
MCP analytics now also groups tool calls into sessions by Claude's `com.anthropic/session`, Cursor's `gen_ai.conversation.id`, and the `openai/session` that OpenAI's hosted connector (`User-Agent` `openai-mcp/`) sends outside ChatGPT. These clients keep the `conversation_id` fallback for calls that carry no id.
