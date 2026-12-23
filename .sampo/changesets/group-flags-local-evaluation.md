---
pypi/posthog: minor
---

Local evaluation now evaluates flags in the newer configuration format that are assigned by a group. Such a flag reads the group's key from `groups` and its filters read `group_properties`. When the call passes no usable key for the flag's group type, the flag is off with the reason `missing_group_key`, and no `/flags` request is sent. A usable key is a string that is not empty, a whole number or a `UUID`. A flag still falls back to a `/flags` request, or is unresolved with `only_evaluate_locally=True`, when a filter needs a group property the call did not pass (reason `missing_context`), or when the flag definitions do not name the flag's group type (reason `unsupported_definition`). Before, every flag of this kind fell back, or was unresolved with the reason `unsupported_definition`.
