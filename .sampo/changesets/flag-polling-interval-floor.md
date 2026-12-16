---
pypi/posthog: minor
---

`poll_interval` now has a 5-second minimum: a lower value, including a negative one, is raised to 5 seconds with a warning. `0` or `None` disables background flag definition polling. Definitions still load on first use, and `load_feature_flags()` still refreshes them. No poller thread starts, including after a failed refresh or a fork.

**Breaking changes:**

- `poll_interval=0` used to poll in a tight loop, fetching definitions continuously. It now disables background polling. To keep polling, set a value of at least `5`.
- `poll_interval=None` with local evaluation used to fail when the poller started. It now disables background polling.
- A value below 5 seconds, including a negative one, used to poll at that rate or continuously. It now polls every 5 seconds and logs a warning.
