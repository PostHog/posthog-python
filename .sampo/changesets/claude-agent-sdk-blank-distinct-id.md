---
pypi/posthog: patch
---
The Claude Agent SDK integration now treats a whitespace-only distinct ID as missing, so its events use the trace ID and stay personless instead of each getting a random ID.
