---
posthog: minor
---

Add `posthog.integrations.logging.PosthogLoggingHandler`, a standard `logging.Handler` that sends log records to error tracking, so `logger.error()` and `logger.exception()` calls show up without a `capture_exception()` at each call site. Add it to a logger, or name it in Django's `LOGGING` setting. It captures `ERROR` and above by default.

A record with an exception is captured as that exception, with its own traceback. A record without one is captured as an exception named after its logging call site, such as `Logger error (myapp.payments.charge)`, with the log message as its value and a stack that ends at the logging call, so messages that interpolate ids land in one issue. Events carry `$exception_level` from the record's level, `$exception_source` `python.logging`, `mechanism.type` `logger`, and the `logger_name` and `log_message` properties.

An exception already captured, for example by the Django middleware, is not sent again when it is also logged. The handler never captures the SDK's own log records, and it follows the client's `enable_exception_autocapture_rate_limiting` options. Without a `client` argument it uses the global client, looked up for each record, and drops records until `posthog.api_key` is set.
