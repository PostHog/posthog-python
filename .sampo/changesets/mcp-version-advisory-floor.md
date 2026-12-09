---
pypi/posthog: patch
---

`posthog.mcp`: `instrument()` now warns when the installed MCP SDK is older than `mcp` 1.30 on the 1.x line or 2.2 on the 2.x line. Earlier releases are affected by security advisories, including GHSA-qx49-fqc8-xw99, GHSA-w4fh-qvv9-3v23, GHSA-5h93-6whr-6q8j, GHSA-rwrf-2pqf-9j8j, and GHSA-84m7-p3x7-pcfv. This is only a warning; `mcp` remains an unpinned peer dependency.
