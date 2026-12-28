---
pypi/posthog: patch
---

Fix inflated token counts on streamed OpenAI chat completions from providers that report the running usage total on every chunk, such as Perplexity. The totals were added together, so a 100-token prompt streamed in 5 chunks was recorded as 500 input tokens. `$ai_generation` events now record the latest total.
