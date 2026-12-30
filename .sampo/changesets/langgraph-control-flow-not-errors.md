---
pypi/posthog: patch
---

Stop the LangChain callback handler from recording LangGraph interrupts and `Command.PARENT` handoffs as errors. Their spans now have no `$ai_is_error` or `$ai_error` and send no `$exception`, and an interrupted span lists what it is waiting on under `__interrupt__` in `$ai_output_state`. A `Command.PARENT` with no parent graph to take it is still an error on the trace.
