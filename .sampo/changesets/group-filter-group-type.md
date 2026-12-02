---
pypi/posthog: patch
---

Local evaluation now reads each property filter from the properties the flags service routes it to. In a group condition, a `person` filter and a person cohort leaf read the person properties and person known-absent keys. A `group` filter whose `group_type_index` names another group type reads that group type's properties and known-absent keys. A `group` filter without `group_type_index` in a person condition is inconclusive (`unsupported_definition`) and falls back to `/flags`. Group properties passed for a group type without a key in `groups` are now kept for local evaluation and sent to `/flags`.
