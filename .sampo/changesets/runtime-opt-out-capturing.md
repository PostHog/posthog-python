---
pypi/posthog: minor
---

Add a runtime consent toggle: `opt_out_capturing()`, `opt_in_capturing()` and `is_opted_out()` on `Client`, `AsyncClient` and the module-level API. While opted out, every capture call returns `None` without enqueuing an event or sending a request; events queued before the opt-out are still delivered, and feature flag evaluation is unaffected. Capture is allowed by default, and the state is held in memory rather than persisted, so this is distinct from the constructor-time `disabled` kill switch.
