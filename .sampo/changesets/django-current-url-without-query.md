---
posthog: minor
---

The Django middleware no longer includes the query string in `$current_url`, matching the Flask and ASGI integrations. This is a deliberate privacy-driven change to the default, since query strings can carry sensitive values. `$request_path` is unchanged.

Filters, cohorts or transformations that read query parameters from Django `$current_url` (for example "`$current_url` contains `utm_source=`") will no longer see them. To keep the previous value, set `POSTHOG_MW_EXTRA_PROPERTIES = lambda request: {"$current_url": request.build_absolute_uri()}`; to keep specific parameters, add them as their own properties.
