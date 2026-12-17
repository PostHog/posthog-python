---
pypi/posthog: patch
---

`posthog.ai.openai`: capture the name and input of custom tool calls in streamed Chat Completions. They stream in `custom` rather than `function`, so `$ai_output_choices` recorded them with an empty name and arguments; they are now captured in the same shape as non-streamed custom tool calls.
