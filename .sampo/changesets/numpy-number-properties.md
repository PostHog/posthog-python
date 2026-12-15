---
pypi/posthog: patch
---

Stop dropping whole events when a property is a number that `json` cannot write, such as `numpy.int64`, `numpy.float32` or `fractions.Fraction`. These are now sent as plain integers and floats.
