---
pypi/posthog: patch
---

Keep the candidates of a streamed Gemini response apart. With `candidate_count` above 1, the streamed pieces of every candidate were joined into one message in the order they arrived, and `$ai_stop_reason` came from whichever candidate finished last. `$ai_output_choices` now holds one message per candidate and `$ai_stop_reason` comes from the first candidate, the same as a response that is not streamed.
