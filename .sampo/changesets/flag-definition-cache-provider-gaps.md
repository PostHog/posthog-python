---
pypi/posthog: patch
---

`flag_definition_cache_provider`: a client with a provider and no `secret_key` now evaluates flags locally from the provider cache. It reads the cache on load and on each poll, including after fork, without calling `should_fetch_flag_definitions()` or `on_flag_definitions_received()` and without requesting definitions from PostHog. A cache miss or read error keeps the loaded definitions. `enable_local_evaluation=False` and `disabled=True` still turn local evaluation off. When `should_fetch_flag_definitions()` returns False and the cache read fails, a client with definitions loaded now keeps them instead of fetching from PostHog. Each awaited async provider call now times out after 10 seconds, is cancelled, and is handled like a provider error, so a hung provider can no longer block polling, the first load or shutdown.
