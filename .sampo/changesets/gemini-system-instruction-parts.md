---
pypi/posthog: patch
---

Format a Gemini `system_instruction` passed as a `Content`, a `Part`, a `File` or a list of parts before recording it in `$ai_input`, instead of passing the raw `google-genai` object or dict through. Text-only instructions, including a list of strings, are recorded as one string. Instructions with media or other parts are recorded as content blocks. Plain string instructions are recorded as before.
