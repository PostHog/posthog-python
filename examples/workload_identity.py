"""Local evaluation with workload identity instead of a long-lived secret key.

The pod mounts a Kubernetes projected service account token issued for the
audience https://us.posthog.com, and a workload trust policy in the PostHog
project matches the pod's service account. On Google Cloud, use
``gcp_subject_token()`` instead of ``file_subject_token(...)``.

    POSTHOG_PROJECT_API_KEY=phc_... POSTHOG_PROJECT_ID=12345 \\
        POSTHOG_SUBJECT_TOKEN_FILE=/var/run/secrets/posthog/token \\
        python examples/workload_identity.py
"""

import os

from posthog import (
    Posthog,
    WorkloadExchangeEvent,
    WorkloadIdentity,
    file_subject_token,
)


def log_exchange(event: WorkloadExchangeEvent) -> None:
    if event.error is not None:
        print(
            f"Workload token exchange failed ({event.error.code}): "
            f"{event.error.message}; next retry at {event.next_retry}"
        )
    else:
        print(f"Workload token exchanged; it expires at {event.expires_at}")


posthog = Posthog(
    os.environ["POSTHOG_PROJECT_API_KEY"],
    host=os.environ.get("POSTHOG_HOST", "https://us.i.posthog.com"),
    workload_identity=WorkloadIdentity(
        project_id=os.environ["POSTHOG_PROJECT_ID"],
        subject_token=file_subject_token(
            os.environ.get(
                "POSTHOG_SUBJECT_TOKEN_FILE", "/var/run/secrets/posthog/token"
            )
        ),
        on_exchange=log_exchange,
    ),
)

posthog.load_feature_flags()
flags = posthog.evaluate_flags("user-123", only_evaluate_locally=True)
print("Locally evaluated flags:", flags.keys)
posthog.shutdown()
