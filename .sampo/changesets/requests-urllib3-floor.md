---
pypi/posthog: patch
---

Raise the minimum `requests` version to 2.32.4 (from 2.7) and declare `urllib3>=1.26`, which the SDK imports directly. Older `requests` releases are affected by known CVEs.
