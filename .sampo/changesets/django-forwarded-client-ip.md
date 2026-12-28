---
pypi/posthog: patch
---

The Django middleware now sets `$ip` to the first address when `X-Forwarded-For` holds several. It used to send the whole list.
