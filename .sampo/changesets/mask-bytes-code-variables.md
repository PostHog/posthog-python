---
pypi/posthog: patch
---

Redact more credentials in captured exception code variables. With `capture_exception_code_variables` enabled, an opaque session cookie or API key in an ASGI scope's headers or query string was sent unredacted, because secret detection skipped `bytes` and `bytearray` values. Byte strings are now checked like text, and so is each secret-looking token inside a longer string or an object's repr, such as `sessionid=<token>; theme=dark` or `Session(id='<token>')`. A two-item `(name, value)` tuple or list whose name matches a mask pattern has its value redacted, and a hyphenated name such as `x-api-key` matches the underscore patterns. Values named `cookie`, `cookies`, `set-cookie`, `session`, `sessionid`, `session_id`, `session_key`, `sid`, `csrf`, `xsrf`, `pass` or `pw` are redacted (`session` and `sid` only when the value is text, so a session object is still traversed).
