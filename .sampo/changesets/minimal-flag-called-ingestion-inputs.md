---
pypi/posthog: patch
---

Minimal `$feature_flag_called` events now keep the ingestion inputs `$ip`, `$cookieless_mode`, `$raw_user_agent`, `$host`, `$timezone` and `$cookieless_extra` whenever the full event carries them. Previously the allowlist stripped the visitor `$ip` that a request integration such as the Django middleware attaches, so with GeoIP enabled (`disable_geoip=False`) ingestion resolved the flag call's GeoIP location from the app server's IP, and a cookieless event lost the inputs ingestion needs to keep it.
