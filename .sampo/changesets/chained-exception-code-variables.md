---
pypi/posthog: patch
---

Attach code variables from the right frames on chained exceptions. With `capture_exception_code_variables` enabled, a cause, context or exception group member was given the variables of the outermost exception's frames instead of its own.
