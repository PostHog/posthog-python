---
pypi/posthog: minor
---
MCP analytics now also groups tool calls into sessions by Claude's `com.anthropic/session`, Cursor's `gen_ai.conversation.id`, and the `openai/session` that OpenAI's hosted connector (`User-Agent` `openai-mcp/`) sends outside ChatGPT. These clients keep the `conversation_id` fallback for calls that carry no id.

A call from one of these clients that carries its id moves to a new `$session_id` (`$mcp_session_source: "client_metadata"`), has no `$mcp_conversation_id`, and no longer gets a `conversation_id` text block, so a conversation in flight at upgrade starts a new session. The `openai-mcp/` row comes before Codex and VS Code, so a request with an `openai-mcp/` `User-Agent` reads only `openai/session`, even when its client name is `codex-mcp-client` or `Visual Studio Code`.
