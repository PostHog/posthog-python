---
pypi/posthog: minor
---

`poll_interval` now has a 5-second minimum: a lower value, including a negative one, is raised to 5 seconds with a warning. `0` or `None` disables background flag definition polling; definitions still load on first use and `load_feature_flags()` still refreshes them, but no poller thread starts, including after a failed refresh or a fork.
