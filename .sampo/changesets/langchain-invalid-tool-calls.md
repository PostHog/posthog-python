---
pypi/posthog: patch
---

Capture LangChain tool calls whose arguments are not valid JSON, such as calls cut off by the token limit. LangChain keeps these in `invalid_tool_calls`, and the callback handler left them out of `$ai_input` and `$ai_output_choices`. They are now recorded with the other tool calls, with the arguments as the model returned them.
