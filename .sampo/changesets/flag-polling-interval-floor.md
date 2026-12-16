---
pypi/posthog: minor
---

`enable_local_evaluation=False` now turns local evaluation off completely, and `poll_interval` only controls background polling.

`poll_interval` now has a 5-second minimum: a lower value, including a negative one, is raised to 5 seconds with a warning. `0` or `None` disables background flag definition polling. Definitions still load on first use, and `load_feature_flags()` still refreshes them. No poller thread starts, including after a failed refresh or a fork. A warning at client construction says that polling is disabled and that definitions refresh only through `load_feature_flags()`. If definitions have never loaded, a flag read retries the load at most once at a time, after a backoff that starts at 5 seconds and doubles up to 60 seconds; `load_feature_flags()` is not limited by it.

**Breaking changes:**

- `poll_interval=0` used to poll in a tight loop, fetching definitions continuously. It now disables background polling. To keep polling, set a value of at least `5`.
- `poll_interval=None` with local evaluation used to fail when the poller started. It now disables background polling.
- A value below 5 seconds, including a negative one, used to poll at that rate or continuously. It now polls every 5 seconds and logs a warning.
- `enable_local_evaluation=False` used to stop only the background poller: with a `secret_key`, flag definitions still loaded on first use, flags were evaluated locally, and `load_feature_flags()` fetched them. It now turns local evaluation off: the client never loads or uses definitions, including ones set through `feature_flags`, flags are evaluated remotely through `/flags`, and `load_feature_flags()` logs a warning and does nothing. `/flags` requests are billed, so clients that set `enable_local_evaluation=False` only to stop the poller will see more billed requests, and `only_evaluate_locally` reads will return `None`. To keep local evaluation without background polling, use `poll_interval=0` instead.
