---
pypi/posthog: minor
---

`Client.last_successful_flag_poll` is a new read-only property holding the UTC time of the last poll that confirmed the local flag definitions are current: a 200 whose definitions were applied, or a 304 matching the ETag of the definitions already loaded. It stays put on network and API errors, on quota limiting, when `secret_key` is missing, on a response ignored as stale, and on definitions read from a `flag_definition_cache_provider`, so a value that stops moving means polling is failing. It is `None` until the first successful poll.
