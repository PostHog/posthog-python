---
pypi/posthog: patch
---

Stop dropping whole events when a property is a complex number. The value is now sent as `null`.
