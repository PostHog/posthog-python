---
pypi/posthog: patch
---

Preserve list and numeric properties from Pydantic v2 `RootModel` instances during capture. Previously the SDK sent these values as null.
