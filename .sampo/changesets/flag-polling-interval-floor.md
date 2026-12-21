---
pypi/posthog: minor
---

`enable_local_evaluation=False` keeps working as before: it only stops background polling, and definitions still load on first use and evaluate locally. Using it to stop polling is now deprecated: with a `secret_key`, it emits a `DeprecationWarning` and logs a warning once per process; use `poll_interval=0` instead. When `poll_interval` is also `0` or `None`, reads use the retry backoff below. In posthog 9.0.0, `enable_local_evaluation=False` will turn local evaluation off.

`poll_interval` now has a 5-second minimum: a lower value, including a negative one, is raised to 5 seconds with a warning. A value that isn't a number, such as a string read from an environment variable, falls back to 30 seconds with a warning, and a value above one year is lowered to one year. `0` or `None` disables background flag definition polling. Definitions still load on first use, and `load_feature_flags()` still refreshes them. No poller thread starts, including after a failed refresh or a fork. With a `secret_key` and `enable_local_evaluation` left on, a warning at client construction says that polling is disabled and that definitions refresh only through `load_feature_flags()`. If definitions have never loaded, a flag read retries the load at most once at a time, after a backoff that starts at 5 seconds and doubles up to 60 seconds; `load_feature_flags()` is not limited by it. A `401` or `402` before any definitions have loaded no longer clears cached remote flag values in the `flag_fallback_cache_url` cache.

**Breaking changes:**

- `poll_interval=0` used to poll in a tight loop, fetching definitions continuously. It now disables background polling. To keep polling, set a value of at least `5`.
- `poll_interval=None` with local evaluation used to fail when the poller started. It now disables background polling.
- A value below 5 seconds, including a negative one, used to poll at that rate or continuously. It now polls every 5 seconds and logs a warning.
