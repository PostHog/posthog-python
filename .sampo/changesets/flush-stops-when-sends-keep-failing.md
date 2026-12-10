---
pypi/posthog: patch
---

`flush()` now returns when two uploads in a row fail without any upload succeeding. Before, an `on_error` callback that called `capture()` kept the queue from draining while the server was down, so `flush()` kept sending until its timeout, and `flush(timeout_seconds=None)` never returned. Events captured during the flush stay queued for the next flush.
