---
pypi/posthog: patch
---

`get_remote_config_payload()` now returns the decoded payload when the endpoint answers with a JSON string holding the payload's JSON text, instead of returning that text. A decoded string is parsed as JSON once more, and a string that is not JSON comes back unchanged. The same applies to `AsyncClient.get_remote_config_payload()`. Callers that worked around this with their own `json.loads()` on the returned string should drop it.
