---
pypi/posthog: patch
---

Stop dropping whole events when a property dict has a non-finite float key. The key is now written as `Infinity`, `-Infinity` or `NaN`, matching what `json` writes for such keys.
