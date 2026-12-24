---
pypi/posthog: patch
---

Capture the text of a Gemini `system_instruction` passed as a `Content`, a `Part` or a list of parts. `$ai_input` recorded the Python representation of these objects, such as `parts=[Part(text='Be brief.')] role=None`, instead of their content. They are now recorded as content blocks, like the input messages. A string is recorded as before.
