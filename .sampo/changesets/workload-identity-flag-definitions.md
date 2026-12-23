---
pypi/posthog: minor
---

Add `workload_identity` to `Client`, which fetches local evaluation flag definitions with a short-lived PostHog token instead of a long-lived `secret_key`. The client exchanges the platform's OIDC token for a PostHog token and refreshes it before it expires. `posthog.file_subject_token(path)` reads the OIDC token from a file, such as a Kubernetes projected service account token, `posthog.gcp_subject_token()` gets it from the Google Cloud metadata server, and any callable that takes the audience can supply it from elsewhere. `WorkloadIdentity.on_exchange` reports each exchange as a `WorkloadExchangeEvent`. A failed exchange never stops flag evaluation. Event capture and remote flag evaluation still use the project API key.
