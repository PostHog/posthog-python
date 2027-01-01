---
pypi/posthog: patch
---

Send the value of an `enum.Enum` member used as an event property. Plain enum members, including those inside Pydantic models and dataclasses, were sent as `null`.
