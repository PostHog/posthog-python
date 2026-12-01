---
posthog: minor
---

The Django middleware no longer includes the query string in `$current_url`, matching the Flask and ASGI integrations. `$request_path` is unchanged. To record specific query parameters, add them with `POSTHOG_MW_EXTRA_PROPERTIES`.
