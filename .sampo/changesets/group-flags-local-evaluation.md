---
pypi/posthog: minor
---

Local evaluation now evaluates flags in the newer configuration format that are assigned by a group. Such a flag reads the group's key from `groups` and its filters read `group_properties`. When the call passes no usable key for the flag's group type, the flag is off with the reason `missing_group_key`, and no `/flags` request is sent. A usable key is a string that is not empty, or a whole number. When a filter needs a group property the call did not pass, or when the flag definitions have no `group_type_mapping`, the flag falls back to a `/flags` request, or is unresolved with `only_evaluate_locally=True` and the reason `missing_context`. Before, every flag of this kind fell back, or was unresolved with the reason `unsupported_definition`.
