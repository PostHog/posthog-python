---
pypi/posthog: minor
---

An AI event sent through `capture_ai` that is over the per-event size cap is now sent without its content instead of being dropped. The SDK removes `$ai_input`, `$ai_output`, `$ai_output_choices`, `$ai_input_state`, `$ai_output_state` and `$ai_tools` (those present), and adds `$ai_content_removal_reason` (`event_too_large`) and `$ai_event_bytes_before_removal`. If the event is still over the cap, or carries none of those properties, it is dropped as before. Events on the analytics lane are never stripped.

The AI lane now measures an event by the serialized size of its properties, as capture does, instead of the whole event. `capture_ai_max_event_bytes` defaults to 8 MiB, capture's per-event AI cap, and `$ai_event_bytes_before_removal` is the size of the properties before removal.
