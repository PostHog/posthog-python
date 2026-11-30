---
pypi/posthog: patch
---
The client now reads the OS name and version once per process instead of on every captured event, which saves CPU per event (about 25 µs on macOS).
