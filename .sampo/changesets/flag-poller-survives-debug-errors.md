---
pypi/posthog: patch
---

Keep polling for flag definitions after a `401` or `402` when `debug=True`. The error escaped the background poller thread and stopped it, so local evaluation stayed empty until restart, even after the key or quota was fixed. `load_feature_flags()` still raises these errors in debug mode, and now starts background polling even when its first load fails this way.
