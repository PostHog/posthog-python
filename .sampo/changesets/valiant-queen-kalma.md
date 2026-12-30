---
pypi/posthog: patch
---

Retrying `BulkUploadError.pending_results` now preserves offline evaluation item declarations and their model versions when later results refer to a shared item by ID. This keeps the retried request and its batch boundaries consistent with the original upload.
