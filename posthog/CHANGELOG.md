# posthog

## 8.21.1 — 2026-12-30

### Patch changes

- [0b8eb2ff](https://github.com/posthog/posthog-python/commit/0b8eb2ff3118bc6a0f811820eb8f770c89009060) Retrying `BulkUploadError.pending_results` now preserves offline evaluation item declarations and their model versions when later results refer to a shared item by ID. This keeps the retried request and its batch boundaries consistent with the original upload. — Thanks @yevmarusenko for your first contribution 🎉!
- [65248330](https://github.com/posthog/posthog-python/commit/6524833091e4fc9b54a7d2ad1213cb6d01a84a4d) Fix a crash in the OpenAI wrappers when a provider answers without `choices` or `output`. Some OpenAI-compatible providers, such as OpenRouter, report an upstream failure as an HTTP 200 whose body holds only an `error`, and the wrapper raised `TypeError: 'NoneType' object is not iterable` instead of returning that response. The response now reaches the caller, and the `$ai_generation` event is captured with empty output. — Thanks @Satyanderkaushik2004 for your first contribution 🎉!
- [dfebf1ee](https://github.com/posthog/posthog-python/commit/dfebf1ee2e17c2104cbf5b9f404d3eda112a2310) `posthog.ai`: token counts passed in `posthog_properties` now win on streamed generations, as they already did on non-streamed ones. A streamed Anthropic or Gemini call replaced the caller's `$ai_cache_read_input_tokens`, `$ai_cache_creation_input_tokens` and `$ai_reasoning_tokens` with the counts the stream reported, and a streamed OpenAI call replaced `$ai_cache_creation_input_tokens`, while the event still said `$ai_tokens_source: "passthrough"`. — Thanks @zuraiz-anjum for your first contribution 🎉!
- [07733b9f](https://github.com/posthog/posthog-python/commit/07733b9f508376b26e3ea2eb2d3060e4885558e7) Stop an unparseable timestamp from losing events. A non-string, non-`datetime` `timestamp` (such as a Unix epoch number or a `date`) is now replaced with the current UTC time and logged, like an invalid string, instead of dropping the event with `AttributeError`. A timestamp that `before_send` sets and that can't be parsed is handled the same way, instead of failing every event in its batch. — Thanks @AHKSammich!
- [cee5915d](https://github.com/posthog/posthog-python/commit/cee5915dbf6e89679a17297f6e02230037d19b4f) `posthog.ai.langchain`: capture cache read, cache write and reasoning tokens for OpenAI flex and priority calls. langchain-openai prefixes these counts with the service tier (such as `flex_cache_read`), so the handler left them out. — Thanks @anna-poutanen!
- [0d298cb3](https://github.com/posthog/posthog-python/commit/0d298cb3284827388900de985cafff3a2e1d877c) Close the PostHog context of a Celery task that ends with `Ignore` or `Reject`. It was left open, so events captured in another task could get the wrong distinct ID. — Thanks @irisfield for your first contribution 🎉!
- [bfa27f28](https://github.com/posthog/posthog-python/commit/bfa27f2871eef92abbed0e58490f34bbcfc9d2c7) Read a flag whose value is the empty string as disabled, as the SDK specs require. `get_feature_flag_result` and `FeatureFlagResult.from_flag_details` now return `enabled=False` with `variant=""`, and `feature_enabled` and `FeatureFlagEvaluations.is_enabled` return `False`, for `/flags?v=4`, legacy v1 and `/flags?v=2` (`{"enabled": true, "variant": ""}`) responses. `get_feature_flag`, `get_all_flags`, `get_all_flags_and_payloads()["featureFlags"]` and `FeatureFlagEvaluations.get_flag` return `""` (previously `True` from the first three), `$feature_flag_called` and `$feature/<key>` report `""`, and the flag is left out of `$active_feature_flags`. `get_all_flags_and_payloads()["featureFlagPayloads"]` and `get_feature_payloads()` omit payloads for such flags, as for other disabled flags. — Thanks @AHKSammich!
- [1312fcfe](https://github.com/posthog/posthog-python/commit/1312fcfe0c73e222ba5f0f85febbe6afcb7a029b) Stop dropping whole events when a property dict has a non-finite float key. The key is now written as `Infinity`, `-Infinity` or `NaN`, matching what `json` writes for such keys. — Thanks @Harsh23Kashyap!

## 8.21.0 — 2026-12-29

### Minor changes

- [4b57eac8](https://github.com/posthog/posthog-python/commit/4b57eac8a01da15c8333d20f95291cb5a550f764) Add `workload_identity` to `Client`, which fetches local evaluation flag definitions with a short-lived PostHog token instead of a long-lived `secret_key`. The client exchanges the platform's OIDC token for a PostHog token and refreshes it before it expires. `posthog.file_subject_token(path)` reads the OIDC token from a file, such as a Kubernetes projected service account token, `posthog.gcp_subject_token()` gets it from the Google Cloud metadata server, and any callable that takes the audience can supply it from elsewhere. `WorkloadIdentity.on_exchange` reports each exchange as a `WorkloadExchangeEvent`. A failed exchange never stops flag evaluation. Event capture and remote flag evaluation still use the project API key. — Thanks @rafaeelaudibert!
- [e2bb076a](https://github.com/posthog/posthog-python/commit/e2bb076aa4619e83c2020e348bc00c73921cc7c7) Add local feature flag evaluation support for the `icontains_multi` and `not_icontains_multi` property operators in `posthog.feature_flags`. Flags using these operators now evaluate locally (including known-absent keys and explicit `None` properties) without falling back to `/flags`. — Thanks @jadibdev for your first contribution 🎉!

### Patch changes

- [6aa9c5b2](https://github.com/posthog/posthog-python/commit/6aa9c5b29c18620e16f427ecb4de09c4bf317e52) Local evaluation of `semver_*` feature flag filters now matches `/flags`. Pre-release and build suffixes are no longer ignored, leading zeros are accepted (`3.08`), and invalid versions, including `1.2.3.4` and `V1.2.3`, return `False` without a `/flags` request. `posthog.feature_flags.parse_semver` follows the same parsing rules. — Thanks @imharjot for your first contribution 🎉!
- [f7cd1180](https://github.com/posthog/posthog-python/commit/f7cd1180832db639c160adabf92b832dfcb46d65) Clamp negative `Retry-After` values to `0`, ignore non-finite values (`nan`, `inf`, `-inf`), treat naive UTC HTTP dates (such as `-0000`) as UTC, and handle `OverflowError` and `IndexError` from malformed `Retry-After` dates without crashing. — Thanks @zuhalsicim for your first contribution 🎉!
- [7e749865](https://github.com/posthog/posthog-python/commit/7e7498656207d05a471e9af8dbe0fb583b68ec45) The Django middleware now sets `$ip` to the first address when `X-Forwarded-For` holds several. It used to send the whole list. — Thanks @n1ftyn1k for your first contribution 🎉!
- [af6e1e22](https://github.com/posthog/posthog-python/commit/af6e1e2291554c9a4dd3741ae65140be3231884b) Report cache write tokens from OpenAI Agents generation and response spans as `$ai_cache_creation_input_tokens`, and declare them inclusive. Until now they were left out, so PostHog priced them as plain input tokens. — Thanks @davidcelekli for your first contribution 🎉!
- [4ca43581](https://github.com/posthog/posthog-python/commit/4ca43581e7a58c6d8e2f0e1a3d48bf1bfb9631f9) Fix inflated token counts on streamed OpenAI chat completions from providers that report the running usage total on every chunk, such as Perplexity. The totals were added together, so a 100-token prompt streamed in 5 chunks was recorded as 500 input tokens. `$ai_generation` events now record the latest total. — Thanks @falakahuja for your first contribution 🎉!
- [3320a678](https://github.com/posthog/posthog-python/commit/3320a678c9f3b835681835fa63f65c29dfc6a26f) Mark dequeued async capture events done on cancellation so queue draining and shutdown can complete. — Thanks @p1162808122-debug for your first contribution 🎉!
- [d59fd916](https://github.com/posthog/posthog-python/commit/d59fd916f9ae28919fa96ed9422b330857adb40a) Existing integrations using the global client now omit prompts and responses when you enable `posthog.privacy_mode`.
  This covers OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents, and the Claude Agent SDK.
  
  When a LangChain agent starts in privacy mode, PostHog leaves `_posthog_root_input` empty in checkpoints.
  It also skips separate `$exception` events even with exception autocapture on. — Thanks @bernatixer!
- [ddde95f0](https://github.com/posthog/posthog-python/commit/ddde95f0b47357fd53996fcb432eadf35dd5163b) `posthog.ai.langchain`: set `$ai_service_tier` for streamed and OpenAI Responses API calls. LangChain reports the served tier only on the message for these, so the handler left it out and flex and priority calls were priced at the standard rate. — Thanks @anna-poutanen for your first contribution 🎉!
- [0aa48f7b](https://github.com/posthog/posthog-python/commit/0aa48f7bb4743bf5fc1edb0aaeb469be99a5b65b) Fix group feature flags that were off when the group key was a `uuid.UUID`, such as `groups={"organization": organization.id}`. Since 8.9.0, local evaluation treated a `UUID` key as a missing group. Conditions on that group didn't match, so these flags were usually `False`, and no request was sent to PostHog. Local evaluation now uses the text that a request sends for a `UUID`, `date` or `datetime` key. A key that is a `str` enum member now also gets the rollout of its value on Python 3.11 and newer, as it does in PostHog. Until you upgrade, pass the key as text, such as `str(organization.id)`. — Thanks @andehen!
- [35a4fe86](https://github.com/posthog/posthog-python/commit/35a4fe8636932b48f1cfc289a1ee10eb8ed506e8) Redact more credentials in captured exception code variables. With `capture_exception_code_variables` enabled, an opaque session cookie or API key in an ASGI scope's headers or query string was sent unredacted, because secret detection skipped `bytes` and `bytearray` values. Byte strings are now checked like text, and so is each secret-looking token inside a longer string or an object's repr, such as `sessionid=<token>; theme=dark` or `Session(id='<token>')`. A two-item `(name, value)` tuple or list whose name matches a mask pattern has its value redacted, and a hyphenated name such as `x-api-key` matches the underscore patterns. Values named `cookie`, `cookies`, `set-cookie`, `session`, `sessionid`, `session_id`, `session_key`, `sid`, `csrf`, `xsrf`, `pass` or `pw` are redacted (`session` and `sid` only when the value is text, so a session object is still traversed). — Thanks @marandaneto!
- [1d179ad4](https://github.com/posthog/posthog-python/commit/1d179ad4e0ecf8baefa30b2bd4f87065e93ecf63) `posthog.mcp`: fold a newly minted conversation handle into a tool result that is exactly one text block holding a JSON object, as `"conversation_id"`, instead of appending a second block that clients reading only one text block, such as Gemini, would show in place of the tool's output. Other results still get the separate block. `$mcp_response` now records the tool's own result, without the handle. — Thanks @lucasheriques!
- [4ee71706](https://github.com/posthog/posthog-python/commit/4ee71706d749dd8e0e7c0a1fe1d4d6ec8d8f9f9a) Route a PostHog Cloud app host to its region's ingestion host however the origin is spelled. A host configured as `https://EU.posthog.com:443/` (uppercase hostname, explicit default port) was kept as the app host instead of becoming `https://eu.i.posthog.com`, so capture went to the app host. Custom hosts, and Cloud hosts with a path prefix or a non-default port, are still kept as configured. — Thanks @abdullahtools90-hub for your first contribution 🎉!

## 8.20.1 — 2026-12-21

### Patch changes

- [f0a8cd2e](https://github.com/posthog/posthog-python/commit/f0a8cd2ea18203adffa6cbfb018d1eff0cb6bc44) `flag_definition_cache_provider`: a client with a provider and no `secret_key` now evaluates flags locally from the provider cache. It reads the cache on load and on each poll, including after fork, without calling `should_fetch_flag_definitions()` or `on_flag_definitions_received()` and without requesting definitions from PostHog. A cache miss or read error keeps the loaded definitions, and while the poller runs, flag reads on a client that has none loaded yet leave the retry to the poller instead of reading the cache themselves. `enable_local_evaluation=False` and `disabled=True` still turn local evaluation off. When `should_fetch_flag_definitions()` returns False and the cache read fails, a client with definitions loaded now keeps them instead of fetching from PostHog; one whose definitions were only cleared, such as by a 401 or 402, still fetches. Each awaited async provider call now times out after 10 seconds, is cancelled, and is handled like a provider error, so a hung provider can no longer block polling, the first load or shutdown. Every provider method now runs on a separate thread with the same 10-second limit, one call at a time: until a timed-out call has ended, later calls fail straight away and are handled like provider errors. For an async method, the call lasts until executor work it started, such as `asyncio.to_thread()`, has ended too. Client shutdown now bounds stopping the poller and the provider's `shutdown()`: while a provider call is running, both share one 10-second limit; otherwise `shutdown()` gets 10 seconds of its own. When a timed-out call is still running then, the provider's `shutdown()` runs once that call ends, and no other provider method after it. Once shutdown starts, even before definitions are first loaded, a poll still running makes no further provider calls and no longer fetches definitions from PostHog, a fetch already in flight skips storing its result in the provider, and a load that finishes afterwards no longer starts a poller. Malformed cache data, such as an empty dict, `flags` that is not a list of flag dicts with non-blank string keys and `filters` dicts (or `null`, read as empty filters like the API), or a `group_type_mapping` or `cohorts` that is not a dict, is now logged and treated as a cache miss, and no longer replaces or half-updates the loaded definitions. A missing `group_type_mapping` or `cohorts` loads as empty, and a `flags_v2` that is not a list, such as `null`, counts as omitted. — Thanks @marandaneto!

## 8.20.0 — 2026-12-21

### Minor changes

- [8f1fd11c](https://github.com/posthog/posthog-python/commit/8f1fd11c3b01c0bbfbd2e4fc81cfbff1d3b40b63) `enable_local_evaluation=False` keeps working as before: it only stops background polling, and definitions still load on first use and evaluate locally. Using it to stop polling is now deprecated: with a `secret_key`, it emits a `DeprecationWarning` and logs a warning once per process; use `poll_interval=0` instead. When `poll_interval` is also `0` or `None`, reads use the retry backoff below. In posthog 9.0.0, `enable_local_evaluation=False` will turn local evaluation off.
  
  `poll_interval` now has a 5-second minimum: a lower value, including a negative one, is raised to 5 seconds with a warning. A value that isn't a number, such as a string read from an environment variable, falls back to 30 seconds with a warning, and a value above one year is lowered to one year. `0` or `None` disables background flag definition polling. Definitions still load on first use, and `load_feature_flags()` still refreshes them. No poller thread starts, including after a failed refresh or a fork. With a `secret_key` and `enable_local_evaluation` left on, a warning at client construction says that polling is disabled and that definitions refresh only through `load_feature_flags()`. If definitions have never loaded, a flag read retries the load at most once at a time, after a backoff that starts at 5 seconds and doubles up to 60 seconds; `load_feature_flags()` is not limited by it. A `401` or `402` before any definitions have loaded no longer clears cached remote flag values in the `flag_fallback_cache_url` cache.
  
  **Breaking changes:**
  
  - `poll_interval=0` used to poll in a tight loop, fetching definitions continuously. It now disables background polling. To keep polling, set a value of at least `5`.
  - `poll_interval=None` with local evaluation used to fail when the poller started. It now disables background polling.
  - A value below 5 seconds, including a negative one, used to poll at that rate or continuously. It now polls every 5 seconds and logs a warning. — Thanks @marandaneto!

## 8.19.1 — 2026-12-18

### Patch changes

- [c82fb4c0](https://github.com/posthog/posthog-python/commit/c82fb4c056c94df389594e4c654dd2c593f4f483) Keep polling for flag definitions after a `401` or `402` when `debug=True`. The error escaped the background poller thread and stopped it, so local evaluation stayed empty until restart, even after the key or quota was fixed. `load_feature_flags()` still raises these errors in debug mode, and now starts background polling even when its first load fails this way. — Thanks @turnipdabeets!

## 8.19.0 — 2026-12-18

### Minor changes

- [be83d2b6](https://github.com/posthog/posthog-python/commit/be83d2b6f719d4892942036416d4dae4133d9478) `Client.last_successful_flag_poll` is a new read-only property holding the UTC time of the last poll that confirmed the local flag definitions are current: a 200 whose definitions were applied, or a 304 matching the ETag of the definitions already loaded. It stays put on network and API errors, on quota limiting, when `secret_key` is missing, on a response ignored as stale, and on definitions read from a `flag_definition_cache_provider`, so a value that stops moving means polling is failing. It is `None` until the first successful poll. — Thanks @dpgaharwal!

## 8.18.2 — 2026-12-18

### Patch changes

- [1bd5d562](https://github.com/posthog/posthog-python/commit/1bd5d5628b00c6b522ea40eb4ce5f09829056112) `posthog.mcp`: report the right `$mcp_tool_description` and `$mcp_tool_category` for calls pinned to a tool version on FastMCP 3, calls through FastMCP 3 application middleware, and cold calls to raw low-level servers that set `resolve_original_tool`. — Thanks @soleroa for your first contribution 🎉!

## 8.18.1 — 2026-12-18

### Patch changes

- [96bf8304](https://github.com/posthog/posthog-python/commit/96bf830422e6fdf8fd3c0a20daecbd46e035df91) Stop losing the whole batch when a string holds a lone surrogate. An event whose name, `distinct_id`, `$session_id` or `$window_id` holds one is now dropped with a warning, and one in a property or option is sent as U+FFFD. — Thanks @eli-r-ph!

## 8.18.0 — 2026-12-18

### Minor changes

- [064d7d3c](https://github.com/posthog/posthog-python/commit/064d7d3c11b0fa439e30b5a0c58dde7c0c8c6026) The AI lane now follows the AI event cap PostHog reports for your project. Capture sends the cap in a `PostHog-Max-Event-Bytes` header on every AI endpoint response, and the SDK uses it as the AI event limit, raising or lowering it. It ignores a reported cap below 1,000,000 bytes. Until the first response, the limit is 12,000,000 bytes of serialized properties instead of 8 MiB.
  
  `capture_ai_max_event_bytes` now defaults to unset and accepts 1 to 48,000,000. When set, the SDK uses the smaller of it and the reported cap, and logs one warning if the reported cap is lower. It is also a module setting, `posthog.capture_ai_max_event_bytes`.
  
  An AI event PostHog refuses as too large (an `ai_event_too_big` drop, or a 413 for a request carrying only that event) is resent once without its content, with the same uuid, even when retries are off. `on_error` reports it only if the resend is refused too. — Thanks @carlos-marchal-ph!

## 8.17.12 — 2026-12-17

### Patch changes

- [789989b2](https://github.com/posthog/posthog-python/commit/789989b211ea546f61d0dd656dd8aeaba395681e) Avoid retrying async feature flag requests when the connection is refused. — Thanks @shuaiyafei!

## 8.17.11 — 2026-12-17

### Patch changes

- [8a818ef2](https://github.com/posthog/posthog-python/commit/8a818ef20a2e95920fa39c5338efa7a1d782b390) Stop dropping whole events when a property is a complex number. The value is now sent as `null`. — Thanks @Harsh23Kashyap!
- [02ed09d7](https://github.com/posthog/posthog-python/commit/02ed09d79c2893f807be473803f3b9bc5f4f0131) `posthog.ai.openai`: capture the name and input of custom tool calls in streamed Chat Completions. They stream in `custom` rather than `function`, so `$ai_output_choices` recorded them with an empty name and arguments; they are now captured in the same shape as non-streamed custom tool calls. — Thanks @MaiAditya!

## 8.17.10 — 2026-12-17

### Patch changes

- [0828a154](https://github.com/posthog/posthog-python/commit/0828a154fba8982a5f184e4a78ef3b3dddc528e9) `posthog.ai.otel`: spans too large for one OpenTelemetry request are now sent without their content, with `$ai_content_removal_reason`, instead of failing the whole request, and requests are split by size as well as by span count, so one large span no longer fails the others. A span still too large without its content is dropped with a warning. — Thanks @carlos-marchal-ph!

## 8.17.9 — 2026-12-17

### Patch changes

- [d4222156](https://github.com/posthog/posthog-python/commit/d422215680000414228edc194be0949e27f5890f) `posthog.mcp`: stop listing every FastMCP tool on each call when parameter injection (`context`, `enable_conversation_id`, `capture_model`) is off, so custom middleware no longer sees an extra `tools/list` request per tool call. — Thanks @askadityapandey for your first contribution 🎉!

## 8.17.8 — 2026-12-16

### Patch changes

- [bfabb0cb](https://github.com/posthog/posthog-python/commit/bfabb0cbd2e05892ac4e7751c9355d13c7a4ec43) `posthog.ai.gemini`: capture `$ai_tools` when `config` is passed as a dict (`GenerateContentConfigDict`), as google-genai accepts. Only a `GenerateContentConfig` object recorded its tools before; credentials in dict tools are masked the same way. — Thanks @MaiAditya!

## 8.17.7 — 2026-12-16

### Patch changes

- [e78387a4](https://github.com/posthog/posthog-python/commit/e78387a4785b027fdc749d87a268e6ad20743457) `posthog.mcp`: read `$mcp_tool_description` and `$mcp_tool_category` on `$mcp_tool_call` events from the server's registered tool when the tool is called, instead of only from an earlier `tools/list`. A call that arrives before any listing, or after the registered tool changed, now reports the registered values, and a server that varies its listing no longer changes them depending on which listing came last. A raw low-level server has no registry, so it keeps using the last listing. — Thanks @soleroa for your first contribution 🎉!

## 8.17.6 — 2026-12-15

### Patch changes

- [0106b7af](https://github.com/posthog/posthog-python/commit/0106b7afb9cdd5f72ec233f6d6aaf53ed78b76b1) `flush()` now returns when two uploads in a row fail without any upload succeeding. Before, an `on_error` callback that called `capture()` kept the queue from draining while the server was down, so `flush()` kept sending until its timeout, and `flush(timeout_seconds=None)` never returned. Events captured during the flush stay queued for the next flush. — Thanks @4evnq for your first contribution 🎉!
- [485c2635](https://github.com/posthog/posthog-python/commit/485c2635b095b0359c04aed2b79cab517acd8419) Stop dropping whole events when a property is a number that `json` cannot write, such as `numpy.int64`, `numpy.float32` or `fractions.Fraction`. These are now sent as plain integers and floats. — Thanks @Shubham0523 for your first contribution 🎉!

## 8.17.5 — 2026-12-15

### Patch changes

- [edd5998d](https://github.com/posthog/posthog-python/commit/edd5998dd3a9ebed9a8cff6719ff86a239f29f25) Report the served service tier of a streamed OpenAI Responses call from the terminal response, not the requested tier (such as `auto`) that `response.created` echoes. — Thanks @utsxvrai for your first contribution 🎉!
- [d0bac1af](https://github.com/posthog/posthog-python/commit/d0bac1afdc24b7076c431967f92a217b1db428d5) fix(ai): the LangChain callback handler now uses the context distinct ID instead of falling back to a personless run ID — Thanks @pcbeingused33!

## 8.17.4 — 2026-12-15

### Patch changes

- [124a7974](https://github.com/posthog/posthog-python/commit/124a7974e43edeb0533ac84aae9563986bcebdd0) Local evaluation of version 1 flags reads dates as the flags service does when the flag definitions give the project's timezone. A date, or a date and time without a UTC offset, in a filter or in a person or group property is read as a wall clock in that timezone, and a relative date such as `-7d` counts back on its wall clock. A `date` property value is midnight there, and a `datetime` without a timezone is a wall clock there, as in a remote evaluation. A wall clock that a daylight saving transition repeats is its earlier instant, and one that a transition skips makes the condition inconclusive, so the flag falls back to remote evaluation. So does a number in a string, such as `20240601`, which the flags service reads as Unix seconds. Without a timezone, or with one that does not resolve here, dates are read in UTC as before. — Thanks @andehen!

## 8.17.3 — 2026-12-14

### Patch changes

- [76e7f3b2](https://github.com/posthog/posthog-python/commit/76e7f3b28e9b9137cb5b00ddf43598cfd4236f91) `posthog.ai`: more tool credentials are replaced with `[REDACTED]` in `$ai_tools` and in OpenTelemetry tool definitions. A Google Interactions MCP tool (`"type": "mcp_server"`) now has its `headers` and `authorization` masked, like an `mcp` tool. Gemini credential keys and tool fields are matched whatever their case or separators, so `API_KEY`, `api-key` and `Auth-Config` are masked like `api_key` and `authConfig`. A tool dict with one of the Gemini tool fields the capture-ai spec lists (`googleMaps`, `retrieval`, ...) is now treated as a Gemini tool even when google-genai isn't imported, which the LangChain and OpenTelemetry paths can hit. Function declarations are still left as sent. A tool entry that can't be read (too deeply nested, cyclic, or whose `model_dump()` fails) is captured as a stub with only its `type` instead of raising into the provider call. — Thanks @https-shubhamsahu for your first contribution 🎉!

## 8.17.2 — 2026-12-14

### Patch changes

- [dcf0f9da](https://github.com/posthog/posthog-python/commit/dcf0f9daccc9704cf949879841042c4ef545986e) fix(ai): OpenAI and Gemini embedding events now use the context distinct ID instead of falling back to a personless trace ID — Thanks @pcbeingused33!

## 8.17.1 — 2026-12-14

### Patch changes

- [a29075ad](https://github.com/posthog/posthog-python/commit/a29075ad5f68e34424fcce87f73612fbf7d9ab3e) `ai_trace_sample_rate` now drops a sampled-out AI event before `send_feature_flags` evaluation, so it no longer makes a flag request — Thanks @marandaneto!

## 8.17.0 — 2026-12-13

### Minor changes

- [d91e30c6](https://github.com/posthog/posthog-python/commit/d91e30c62f098896728c5dce83efcfd8a73d7b1c) Add `ai_trace_sample_rate` option and `POSTHOG_AI_TRACE_SAMPLE_RATE` environment variable to sample AI observability events (`$ai_*`) by trace ID across `Client`, `AsyncClient` / `AsyncPosthog`, and module-level `posthog` setup using deterministic SHA-1 hashing matching feature flag bucketing. — Thanks @Shubham-dev-stack for your first contribution 🎉!

## 8.16.1 — 2026-12-11

### Patch changes

- [1792a06d](https://github.com/posthog/posthog-python/commit/1792a06d5b58720682f680fb4c5ad26c391f8d4d) `posthog.mcp`: credentials in relative URLs are now redacted from captured MCP events, the same way as in absolute URLs. This covers a scheme-relative `//user:pass@host/` and a path-relative reference with a query or fragment, such as `/callback?code=…`, `./cb?token=…`, `?access_token=…` or `#access_token=…`, whether it appears in prose, as a whole string, or nested in a URL field value. Bare paths such as `/docs/intro` are unchanged.
  
  A URL nested in a query or fragment field value is now kept only when it is a plain address (scheme, host and path). One with a query, fragment, userinfo, `;`, `&`, `=`, `%` or whitespace is redacted whole, so a redirect value such as `?next=https://app/cb?state=x` becomes `[redacted]`. A field value that reads as a field list (`a=1&password=x`, `a=1; password=x`) is redacted. Key-only fields are kept as written, so code such as `session?.token` is not redacted. — Thanks @lucasheriques!

## 8.16.0 — 2026-12-10

### Minor changes

- [be8fb0be](https://github.com/posthog/posthog-python/commit/be8fb0bebe32cf987384cd4f762ea542b93acafc) `posthog.mcp`: record the optional capabilities a request declares in `_meta["io.modelcontextprotocol/clientCapabilities"]` (MCP revision 2026-07-28) as `$mcp_client_capabilities`, a sorted array of tokens such as `["elicitation", "elicitation.form", "sampling"]` built from the object's keys, never its values. It is read from each request's own `_meta` on every instrumented server and is sent on every MCP event for that request except `$exception`, including `[]` when the client declared nothing optional. Requests without the key are unchanged. `PostHogMCP.capture_tools_list`, `capture_initialize`, `capture_missing_capability` and `capture_feedback` take a new `request_meta` argument, and `capture_tool_call` and `capture_input_required` set the property from the `request_meta` they already accept. — Thanks @gesh!

## 8.15.6 — 2026-12-09

### Patch changes

- [73f92a87](https://github.com/posthog/posthog-python/commit/73f92a87a8a87ed17ff55cfa3eb336822c30d6a2) Keep OpenTelemetry exports to PostHog at 100 AI spans per request, so large flushes are no longer rejected. — Thanks @ioannisj!

## 8.15.5 — 2026-12-09

### Patch changes

- [5b19d596](https://github.com/posthog/posthog-python/commit/5b19d5961fc76a824d36bd99c8e1d87a49942648) `posthog.mcp`: `instrument()` now warns when the installed MCP SDK is older than `mcp` 1.30 on the 1.x line or 2.2 on the 2.x line, because earlier releases have known security advisories. This is only a warning; `mcp` remains an unpinned peer dependency. — Thanks @marandaneto!
- [a51f772c](https://github.com/posthog/posthog-python/commit/a51f772c78424728d1d0b06be227e640237db160) Raise the minimum `requests` version to 2.32.4 (from 2.7) and declare `urllib3>=1.26`, which the SDK imports directly. Older `requests` releases are affected by known CVEs. — Thanks @marandaneto!

## 8.15.4 — 2026-12-09

### Patch changes

- [6b174943](https://github.com/posthog/posthog-python/commit/6b174943c1f5bb6eceb921fe3427dec59f3b0ec9) `posthog.ai.openai`, `posthog.ai.anthropic`: `copy()` and `with_options()` on the wrapped clients, including Azure, Bedrock and Vertex, now return a client that captures through the same PostHog client as the original. Before, the copy used the global PostHog client and its settings, and created that client if it did not exist yet. — Thanks @carlos-marchal-ph!

## 8.15.3 — 2026-12-09

### Patch changes

- [8d964e2a](https://github.com/posthog/posthog-python/commit/8d964e2abbcf6016c57584bc722f1d164ce41121) `posthog.ai.openai`: declare `$ai_cache_reporting_exclusive: false` on generations that report cache reads or writes. OpenAI-shaped usage counts cached tokens inside `prompt_tokens` / `input_tokens`, but ingestion infers exclusive reporting from Claude model names, so Claude models called through OpenAI-compatible hosts such as OpenRouter had their cached tokens billed twice. A caller-supplied `$ai_cache_reporting_exclusive`, or input and cache token counts passed in `posthog_properties`, still take precedence: the SDK then declares nothing of its own, for streamed generations too (including Gemini's). — Thanks @MaiAditya!

## 8.15.2 — 2026-12-08

### Patch changes

- [8cb0f3fc](https://github.com/posthog/posthog-python/commit/8cb0f3fc7883eb82635f541e55e785d8ab9ee8f8) The LangChain callback handler now captures Anthropic thinking tokens as `$ai_reasoning_tokens` with langchain-anthropic before 1.5.5. Those versions leave them out of `usage_metadata`, so the handler reads `output_tokens_details.thinking_tokens` from the raw Anthropic usage when no other reasoning count is reported. — Thanks @ioannisj!

## 8.15.1 — 2026-12-08

### Patch changes

- [6174f1d5](https://github.com/posthog/posthog-python/commit/6174f1d58b9f9bc3944352868740dd80e7ca7f01) Local evaluation now leaves a flag in the newer configuration format to the flags service when its boolean default is null, or when a `gt`, `gte`, `lt` or `lte` filter value is a string that is not a finite decimal number, such as `"abc"`, `"Infinity"` or `"1e999"`. Such a flag falls back to a `/flags` request, or is unresolved with `only_evaluate_locally=True` and the reason `unsupported_definition`, as for any other definition the SDK cannot read. — Thanks @andehen!

## 8.15.0 — 2026-12-08

### Minor changes

- [1c905349](https://github.com/posthog/posthog-python/commit/1c905349e1ec98fc447d8246a6278d9b6d7c66fe) `posthog.mcp`: add `capture_error_messages` to `PostHogMCP`; set to `False`, a failure sends `Tool <name> returned an error` as its text and keeps its type, stack and status. — Thanks @lucasheriques!

## 8.14.1 — 2026-12-07

### Patch changes

- [614bb21f](https://github.com/posthog/posthog-python/commit/614bb21f85cfc23b3d2cb6cafe3723d4e518dfb4) The last-resort secret detector no longer redacts lowercase identifiers with a number in them, such as `orders_shipped_within_30_days` or `checkout_latency_seconds_p95`. MCP analytics replaced these with `[redacted]` in `$mcp_parameters`, `$mcp_response` and `$mcp_intent`, and error tracking masked them in code variables. A lowercase value of up to 256 characters is now kept when each part is a word of up to 16 letters, one letter and a number (`p95`), a number (`30`), or a number of up to four digits with a short unit (`7d`). Lowercase passphrases and keys whose numbers are separate words, such as `vortex-17-jigsaw-quartz`, have the same shape and are now captured too. Uppercase values, passphrases with digits on their words, mixed-case tokens and capitalized passphrases are redacted as before. — Thanks @lucasheriques!

## 8.14.0 — 2026-12-07

### Minor changes

- [4f0a82bf](https://github.com/posthog/posthog-python/commit/4f0a82bf4aca6f52c90461a1fec35b6cfb68e028) Local evaluation now asks for flag definitions with `v=2`, on the first load and on every poll, so it receives flags in the newer configuration format and evaluates them locally. A flag it cannot evaluate locally falls back to a remote request in the default mode and has no value with `only_evaluate_locally`, as for any other flag it cannot resolve. For a project without such flags the definitions response does not change. — Thanks @andehen!

## 8.13.0 — 2026-12-04

### Minor changes

- [fd7a5d58](https://github.com/posthog/posthog-python/commit/fd7a5d581af7236ee516d4a7c84b1a037657facf) Send the same transactional email to up to 100 recipients in one request with `emails.batch()`, one email each, from a template with `template_data` per recipient or from content in your code. More than 100 recipients raises `ValueError` before anything is sent. The client gives each recipient an idempotency key that every retry reuses, and returns a result per recipient: `queued`, `failed` or `unconfirmed`. A request that fails as a whole, such as a `413` `content_too_large`, raises `EmailBatchError` with every recipient's result. — Thanks @Silthus!
- [78f3aa29](https://github.com/posthog/posthog-python/commit/78f3aa2902c0a24e14efb573111254abb47b0d79) Schedule a transactional email with `scheduled_at` on `emails.send()`, up to 7 days ahead, on PostHog Cloud. A naive `datetime`, a string without an offset, or a client whose host isn't PostHog Cloud (`scheduling_requires_cloud`) raises before any request. The client rounds the time up to the millisecond and checks that PostHog confirmed it, raising `schedule_not_confirmed` with the email's `message_id` otherwise. Send results now carry `status` and `scheduled_at`. — Thanks @Silthus!

## 8.12.4 — 2026-12-04

### Patch changes

- [8f790c02](https://github.com/posthog/posthog-python/commit/8f790c029d9947d11abde6dbf254eca378851d4d) Tool spans that report an error now always carry `$ai_error`: in privacy mode it is the fixed label `ToolError`, and outside it media is redacted (even with full AI capture on) and empty content gives the same label. Claude Agent SDK tool inputs are redacted when the span is sent, so privacy and media capture settings changed while a tool ran apply. Closing the `query()` stream early now sends tool spans still waiting for a result, LangChain `PostHogMiddleware` tool spans set `$ai_span_type: "tool"` and report a returned error `ToolMessage` the same way as `CallbackHandler`, and Claude Agent SDK `tool_result` blocks in the next generation's `$ai_input` carry `is_error`. — Thanks @DanielVisca!

## 8.12.3 — 2026-12-04

### Patch changes

- [d25050cf](https://github.com/posthog/posthog-python/commit/d25050cf7d78e65b4a7cabe7f6b5b56c8464d1a7) `get_feature_flag_payload(key, distinct_id, match_value=...)` now returns the payload stored for `match_value` without evaluating the flag when the flag's definition is loaded for local evaluation, as it already did for config version 2 flags. Before, it evaluated the flag first: when local evaluation could not decide the flag, for example because a person property was not passed, the read sent a `/flags` request, or returned `None` with `only_evaluate_locally=True`, although the definition holds the payload. Such a read no longer writes an evaluated value to the flag fallback cache. A flag without a local definition is still read with a `/flags` request. — Thanks @andehen!

## 8.12.2 — 2026-12-04

### Patch changes

- [b6e8568b](https://github.com/posthog/posthog-python/commit/b6e8568bb7d7d03513b351aa16d6415fdbe729f7) Local evaluation now leaves more `regex` and `not_regex` filters to the flags service, so that it no longer returns a result the service could contradict. Such a flag is now evaluated by a `/flags` request, or is unresolved with `only_evaluate_locally=True`, when the pattern has a non-ASCII character, when the pattern uses `\d`, `\w`, `\s` or their negations and the property value is not ASCII (`^\d+$` against `"١٢٣"`), when a repeated group holds `^`, `$` or an alternation (`^(a|aa)+$`), or when its counted repetitions expand beyond a fixed budget (`\w{210}`, which the flags service rejects as too large to compile). Before, these were decided locally: `not_regex` could match where the service rejects the pattern, and a repeated alternation could make Python's regex engine backtrack for seconds.
  
  Patterns with 64 nested groups also defer. In ordered conditions, a later match can resolve the flag locally when an earlier deferred regex would give the same value. If the earlier condition could select another variant or disable the flag through `early_exit`, the SDK uses the flags service or leaves the flag unresolved in local-only mode. — Thanks @andehen!

## 8.12.1 — 2026-12-04

### Patch changes

- [ad8f597a](https://github.com/posthog/posthog-python/commit/ad8f597a127d4a02fa80bf583f8e3ca11876b370) Local evaluation of config version 2 flags reads dates without a UTC offset and relative dates in the project's timezone, from the new `timezone` field of the flag definitions. When the definitions have no timezone, or one that does not resolve here (for example without the `tzdata` package on Windows), a rule that needs it no longer reads such a date in UTC: the flag falls back to a remote evaluation, or is unresolved with `only_evaluate_locally=True`. Dates with an offset and epoch numbers still evaluate locally. A `flag_definition_cache_provider` receives the field as `timezone`. — Thanks @andehen!

## 8.12.0 — 2026-12-04

### Minor changes

- [92e5724c](https://github.com/posthog/posthog-python/commit/92e5724cbb96da82c9d6cf4566cc718ee51fa2b7) `posthog.mcp`: add `capture_parameters`, `capture_responses` and `capture_error_messages` to `MCPAnalyticsOptions`. All three default to `True`; one set to `False` skips building that payload, not only sending it. — Thanks @lucasheriques!

## 8.11.2 — 2026-12-04

### Patch changes

- [e97c901c](https://github.com/posthog/posthog-python/commit/e97c901c05e393483258b047244979fe754d60ae) Keep remote config flag keys within a single URL path segment in sync and async clients. — Thanks @shuaiyafei for your first contribution 🎉!

## 8.11.1 — 2026-12-03

### Patch changes

- [26a6ab32](https://github.com/posthog/posthog-python/commit/26a6ab32176ebe9da417b433b8a2da82c449200e) fix(ai): OpenAI Agents SDK and Claude Agent SDK processors now use the active context distinct ID instead of falling back to a personless trace ID — Thanks @utkarshpatwa393-sys for your first contribution 🎉!

## 8.11.0 — 2026-12-03

### Minor changes

- [6c5cb73a](https://github.com/posthog/posthog-python/commit/6c5cb73a6cd36cbed9ca6fec4160806312661bc8) `posthog.mcp`: record `input_required` rounds as `$mcp_input_required`, not as tool calls.
  
  On the 2026-07-28 MCP revision, a tool can ask the user for input, such as an approval. Each question was counted as a tool call, so one approved call counted twice.
  
  - `instrument()` sends `$mcp_input_required` for each question, with what was asked in `$mcp_input_requests`. The call that finishes is the only `$mcp_tool_call`, with the user's choice (`accept`, `decline` or `cancel`) in `$mcp_input_responses`.
  - Emails, phone numbers, card numbers and credentials in a question's `message` are masked. Pre-filled form values, what the user typed and `requestState` are never sent. Other kinds of requests, such as sampling, keep only their `method`.
  - A question sent to a client too old to receive it is a failed `$mcp_tool_call` with `$mcp_error_type: "input_required"`.
  - Custom dispatchers read `PreparedToolResult.input_requests`, record questions with the new `PostHogMCP.capture_input_required()`, and pass `input_responses=` to `capture_tool_call()`.
  - `capture_tool_call()` logs a warning and sends nothing when its `response` is a question, unless `is_error=True`. — Thanks @gesh!

## 8.10.1 — 2026-12-02

### Patch changes

- [70b45239](https://github.com/posthog/posthog-python/commit/70b45239f67c6c01fae041be9173ffb4446b4b93) Minimal `$feature_flag_called` events now keep the ingestion inputs `$ip`, `$raw_user_agent`, `$host`, `$timezone` and `$cookieless_extra` whenever the full event carries them. Previously the allowlist stripped the visitor `$ip` that a request integration such as the Django middleware attaches, so with GeoIP enabled (`disable_geoip=False`) ingestion resolved the flag call's GeoIP location from the app server's IP, and a cookieless event lost the inputs ingestion needs to keep it. — Thanks @haacked!

## 8.10.0 — 2026-12-02

### Minor changes

- [e930a035](https://github.com/posthog/posthog-python/commit/e930a03521f5de2dc60e2817338158795d85229b) feat(emails): `emails.send` from code takes `headers`, email headers that PostHog puts on the email, and `tags`, names and values that PostHog adds to the email's events as `$email_tags`. A template send refuses both before any request. — Thanks @mayteio!

## 8.9.1 — 2026-12-02

### Patch changes

- [eeb99487](https://github.com/posthog/posthog-python/commit/eeb99487d11854461012d2488127aa3863898095) Local evaluation now reads each property filter from the properties the flags service routes it to. In a group condition, a `person` filter and a person cohort leaf read the person properties and person known-absent keys. A `group` filter whose `group_type_index` names another group type reads that group type's properties and known-absent keys. A `group` filter without `group_type_index` in a person condition is inconclusive (`unsupported_definition`) and falls back to `/flags`. Group properties passed for a group type without a key in `groups` are now kept for local evaluation and sent to `/flags`. — Thanks @marandaneto!

## 8.9.0 — 2026-12-02

### Minor changes

- [e53e7bce](https://github.com/posthog/posthog-python/commit/e53e7bce802ca1698e7d43f072aaf19db1f3fe29) The Django middleware no longer includes the query string in `$current_url`, matching the Flask and ASGI integrations. This is a deliberate privacy-driven change to the default, since query strings can carry sensitive values. `$request_path` is unchanged.
  
  Filters, cohorts or transformations that read query parameters from Django `$current_url` (for example "`$current_url` contains `utm_source=`") will no longer see them. To keep the previous value, set `POSTHOG_MW_EXTRA_PROPERTIES = lambda request: {"$current_url": request.build_absolute_uri()}`; to keep specific parameters, add them as their own properties. — Thanks @LukasReschke for your first contribution 🎉!
- [7a4fe28d](https://github.com/posthog/posthog-python/commit/7a4fe28d996aeb7526c43e1328025d1670f0e01a) Add `person_property_keys_known_absent` and `group_property_keys_known_absent` to flag evaluation. Local evaluation treats a listed key as absent, so `is_not_set` and negated operators match without a `/flags` request, and a listed `$feature_enrollment/<flag key>` means not enrolled. Remote requests send the listed keys. Each list allows at most 1000 keys; a longer list raises `ValueError` and nothing is sent. With these keys in the `send_feature_flags` options of `capture()`, an invalid list is logged and the event is not sent; with `debug=True`, `capture()` raises instead. — Thanks @marandaneto!

### Patch changes

- [7a4fe28d](https://github.com/posthog/posthog-python/commit/7a4fe28d996aeb7526c43e1328025d1670f0e01a) Local evaluation now treats an empty-string, `None`, boolean, list or dict group key as no group key, as the flags service does. Conditions aggregated on that group type are skipped locally without a `/flags` request, so a flag with only such conditions resolves as `false`, directly or as a dependency. Before, an empty string was used as the bucketing key and the other kinds fell back to `/flags`. — Thanks @marandaneto!
- [7a4fe28d](https://github.com/posthog/posthog-python/commit/7a4fe28d996aeb7526c43e1328025d1670f0e01a) Local evaluation now evaluates a flag dependency as if the referenced flag were evaluated directly with the same inputs. It uses the referenced flag's own aggregation, properties and bucketing value, as the flags service does. Before, a person flag that depended on a group flag evaluated the group flag with the person's properties and distinct ID, and could return a different value than `/flags`. A group dependency whose group isn't passed now skips its group conditions locally instead of falling back to `/flags`, resolving as `false` when it has no matching person condition and no holdout above 0%. — Thanks @marandaneto!
- [7a4fe28d](https://github.com/posthog/posthog-python/commit/7a4fe28d996aeb7526c43e1328025d1670f0e01a) Local evaluation of a group flag without a usable group key now skips only its group conditions, as the flags service does. Its conditions aggregated on the person still run and can enable the flag, directly or as a dependency. A group flag with a holdout above 0% and no usable group key is inconclusive (`missing_context`) and falls back to `/flags`. — Thanks @marandaneto!

## 8.8.0 — 2026-12-02

### Minor changes

- [fcaabffd](https://github.com/posthog/posthog-python/commit/fcaabffd129d4878f0904e7fcb1bf0e721a6e554) An AI event sent through `capture_ai` that is over the per-event size cap is now sent without its content instead of being dropped. The SDK removes `$ai_input`, `$ai_output`, `$ai_output_choices`, `$ai_input_state`, `$ai_output_state` and `$ai_tools` (those present), and adds `$ai_content_removal_reason` (`event_too_large`) and `$ai_event_bytes_before_removal`. If the event is still over the cap, or carries none of those properties, it is dropped as before. Events on the analytics lane are never stripped.
  
  The AI lane now measures an event by the serialized size of its properties, as capture does, instead of the whole event. `capture_ai_max_event_bytes` defaults to 8 MiB, capture's per-event AI cap, and `$ai_event_bytes_before_removal` is the size of the properties before removal. — Thanks @carlos-marchal-ph!

## 8.7.2 — 2026-12-01

### Patch changes

- [bba57a8c](https://github.com/posthog/posthog-python/commit/bba57a8c44a3341b917641b881ed365fbf2d4f4c) MCP analytics sessions now follow the transport rules of the sdk-specs "Session identity" requirement:
  
  - Every sessionless HTTP request gets a `$session_id` of its own. That covers a stateless server without the session middleware, and a request that sends no `Mcp-Session-Id` after another client's request did. Before, these requests shared the process session with every other caller, and an unwired stateless route reported each pod's first request as an `$mcp_initialize`. That fallback is gone, so such a server reports one session per request until the middleware is added. The runtime warning names the fix, and no longer fires for 2026-07-28 requests, which no middleware can group.
  - A call's events all use the session resolved when the call arrived, so a stdio call longer than 30 minutes no longer changes session midway.
  - A one-client connection's session rotates once 30 or more minutes pass between the end of one tool call and the arrival of the next. A `tools/list` or resource request no longer keeps the session alive.
  - The deprecated SSE transport groups a connection's requests by its `session_id` query parameter, read only on a connection that completed a handshake. — Thanks @lucasheriques!

## 8.7.1 — 2026-12-01

### Patch changes

- [1ddfe8b1](https://github.com/posthog/posthog-python/commit/1ddfe8b1521abae07f46250dcb7dac77547494bb) `set()` and `set_once()` no longer add `$context_tags` to the properties dict you pass them when called inside a context. — Thanks @eli-r-ph!
- [e29419a2](https://github.com/posthog/posthog-python/commit/e29419a2ff42b587d680ec15596ef6a62ddf16a1) The Claude Agent SDK integration now treats a whitespace-only distinct ID as missing, so its events use the trace ID and stay personless instead of each getting a random ID. — Thanks @eli-r-ph!
- [41c49fa7](https://github.com/posthog/posthog-python/commit/41c49fa7d5cee25d4394b1b533a4e6225ff42e15) The client now reads the OS name and version once per process instead of on every captured event, which saves CPU per event (about 25 µs on macOS). — Thanks @eli-r-ph!

## 8.7.0 — 2026-12-01

### Minor changes

- [5af082f1](https://github.com/posthog/posthog-python/commit/5af082f11029a9d7514d4f1ae5b7ecdce0c1ac97) Add a module-level `compression` setting, so the global client can set analytics request-body compression like an explicit `Posthog` client's `capture_compression`. It takes precedence over `POSTHOG_CAPTURE_COMPRESSION`. It is not named `capture_compression` because that would shadow the `posthog.capture_compression` module. — Thanks @marandaneto!

## 8.6.1 — 2026-12-01

### Patch changes

- [b17930d5](https://github.com/posthog/posthog-python/commit/b17930d5965e6cdea21a5df1303c13a944c4c7e1) Local evaluation now chooses the evaluator of each flag definition by its configuration version. Definitions in the current format are evaluated as before, and the definitions request is unchanged. With a `flag_definition_cache_provider`, a client that loads definitions from the cache that differ from the ones it fetched, such as those another release wrote, drops its ETag, so its next request gets the whole definitions instead of `304`. — Thanks @andehen!

## 8.6.0 — 2026-11-30

### Minor changes

- [002c21fb](https://github.com/posthog/posthog-python/commit/002c21fb85ff710d151ead479c126d59c3e74dd3) MCP analytics now also groups tool calls into sessions by Claude's `com.anthropic/session`, Cursor's `gen_ai.conversation.id`, and the `openai/session` that OpenAI's hosted connector (`User-Agent` `openai-mcp/`) sends outside ChatGPT. These clients keep the `conversation_id` fallback for calls that carry no id.
  
  A call from one of these clients that carries its id moves to a new `$session_id` (`$mcp_session_source: "client_metadata"`), has no `$mcp_conversation_id`, and no longer gets a `conversation_id` text block, so a conversation in flight at upgrade starts a new session. The `openai-mcp/` row comes before Codex and VS Code, so a request with an `openai-mcp/` `User-Agent` reads only `openai/session`, even when its client name is `codex-mcp-client` or `Visual Studio Code`. — Thanks @lucasheriques!

## 8.5.0 — 2026-11-30

### Minor changes

- [493462be](https://github.com/posthog/posthog-python/commit/493462be93192dda70a290940805d5a28db81476) MCP analytics now groups tool calls into sessions by the client's own conversation id in `_meta`: ChatGPT's `openai/session`, Codex's `sessionId`, and VS Code's `vscode.conversationId`, each read only from the client its `User-Agent` or client name identifies. The client's id wins over a conversation handle and a transport session. ChatGPT gets no `conversation_id` argument and no handle, so its tool schemas and results stay unchanged. Events from `instrument()` now carry `$mcp_session_source` (`client_metadata`, `conversation`, `transport` or `generated`), so session fragmentation can be measured. `PostHogMCP.prepare_tool_list` and `prepare_tool_call` take the request's `headers` (and `client_info`), and `capture_tool_call` takes `request_meta`.
  
  A custom event from `McpAnalytics.capture()` inside a tool call now carries that call's session, source and identity, and is sent when the call ends, like the call's own event: a server that stops while a call is still running loses both, and `flush()` does not send them early. A ChatGPT call with no usable `openai/session` on a stateless HTTP server without the session middleware now gets a session of its own, even with conversation anchoring off, where before it shared the process session with every other caller; the middleware warning names the fix. — Thanks @lucasheriques!

## 8.4.3 — 2026-11-30

### Patch changes

- [017cef23](https://github.com/posthog/posthog-python/commit/017cef23e8bdcaefdfe9b4b38a75512691be1a51) Stop shipping the SDK test suite in the `posthog` and `posthoganalytics` wheels, build releases with `uv build` instead of the deprecated `setup.py` commands, and use `inspect.iscoroutinefunction` in the Django middleware fallback for environments without `asgiref`. — Thanks @marandaneto!

## 8.4.2 — 2026-11-30

### Patch changes

- [13a4549e](https://github.com/posthog/posthog-python/commit/13a4549e46cf7939172a413028d0b74a5d4381ef) The prompt fetch error messages now say that a project secret API key (`phs_`) with the `llm_prompt:read` scope works as well as a personal API key. The server has accepted both since November 2026. — Thanks @jurajmajerik!

## 8.4.1 — 2026-11-30

### Patch changes

- [8cfff02d](https://github.com/posthog/posthog-python/commit/8cfff02dc38b190075a8485887a4665542d93a0b) `capture_exception` (and `capture` with `capture_trace_context`) now adds `$trace_sampled` next to the active OpenTelemetry span's `$trace_id` and `$span_id`. An unsampled trace still has a valid trace ID, so the SDK attaches it, but the trace itself is never exported. `$trace_sampled` tells readers such as error tracking's trace tab whether a stored trace can exist before they look it up. Like the trace and span IDs, it is only added when the event, context tags and super properties set neither `$trace_id` nor `$span_id`. — Thanks @DanielVisca!
- [ad033e13](https://github.com/posthog/posthog-python/commit/ad033e1311638a1cd95175b111ddb3740326c05d) MCP analytics: bound capture work and close feedback leaks. `$mcp_intent` and the `send_feedback` fields are redacted only as far as truncation can keep, so a megabyte-long intent no longer stalls capture for seconds, and the start of long text is kept as before. Captured tool arguments are limited to 100 entries and depth 10 before they are sanitized, credential-named arguments are captured as `[redacted]` without being read, and deeply nested arguments no longer raise. Object `$mcp_feedback_<name>` extras redact identifiers and known credential formats in keys, identifiers in numbers, are limited to 100 entries and depth 10, and capture non-JSON values as text. — Thanks @lucasheriques!

## 8.4.0 — 2026-11-27

### Minor changes

- [32c0ab34](https://github.com/posthog/posthog-python/commit/32c0ab3494209a22b94503526bfaa58e622da90b) Support selecting a run-level scorer version when creating an offline evaluation experiment. Manage experiment formulas and their suite defaults through the sync and async scorer clients. — Thanks @Radu-Raicea!

## 8.3.0 — 2026-11-26

### Minor changes

- [e104bb8a](https://github.com/posthog/posthog-python/commit/e104bb8abcce613811921fe52a816d9ef3471a03) `McpAnalytics.flush()`, on the handle `instrument()` returns, now flushes the posthog client after it waits for in-flight MCP captures, so the captured events are sent. It never raises: a failed client flush is logged. On a per-request runtime, `await analytics.flush()` alone is enough; you no longer need a separate `posthog.flush()`. — Thanks @lucasheriques!

## 8.2.8 — 2026-11-26

### Patch changes

- [d569130a](https://github.com/posthog/posthog-python/commit/d569130acf358daa555a5ab331ca1d5bbc624d9c) Local flag evaluation treats a filter type it cannot evaluate, such as a cohort's `person_metadata` filter on first seen, as inconclusive instead of matching it against a person property with the same key. A later condition can still decide the flag, and otherwise it falls back to `/flags`. — Thanks @srednoff888-art for your first contribution 🎉!

## 8.2.7 — 2026-11-25

### Patch changes

- [71d0e2a4](https://github.com/posthog/posthog-python/commit/71d0e2a4ec578df7eb2c973886fa861fa30f9c34) Record failed OpenAI Responses API stream events as generation errors in the sync and async clients. The original event still reaches the caller, and privacy mode preserves safe provider error codes while redacting the error message. — Thanks @Artyfowl1710 for your first contribution 🎉!

## 8.2.6 — 2026-11-25

### Patch changes

- [b4945ca2](https://github.com/posthog/posthog-python/commit/b4945ca23d0de5db5ccf1a3f55b4009c398b1af0) `$ai_tools` masks the credentials in Gemini tool definitions with `[REDACTED]`, with or without privacy mode: every `api_key`, `api_auth`, `auth_config`, and `headers` inside a tool's config, such as `retrieval.external_api`, `google_maps`, `exa_ai_search`, `parallel_ai_search`, and `mcp_servers`. Function declarations are not masked. The tools you pass in are not modified. — Thanks @bernatixer!

## 8.2.5 — 2026-11-25

### Patch changes

- [7366e5b2](https://github.com/posthog/posthog-python/commit/7366e5b229a85bb87aff47ebd049775ea6b867ee) `posthog.ai.anthropic`: keep server tool blocks (`server_tool_use`, `web_search_tool_result`, and other block types the wrapper doesn't format) in `$ai_output_choices` for streamed responses, with the server tool's streamed input. Non-streamed responses already recorded these blocks, so a streamed web search generation showed only the final text and lost the query and results. — Thanks @sarankumar1325!

## 8.2.4 — 2026-11-25

### Patch changes

- [187b3771](https://github.com/posthog/posthog-python/commit/187b377174b9db1212f84f9a838f33e72d15f607) Spans that `PostHogSpanProcessor` and `PostHogTraceExporter` redact, in privacy mode or to mask remote MCP credentials, now keep the counts of attributes, events and links the SDK dropped under its span limits. The redacted copy previously reported 0, as the context copy did before #1266. — Thanks @fahad2932 for your first contribution 🎉!

## 8.2.3 — 2026-11-24

### Patch changes

- [82c9004c](https://github.com/posthog/posthog-python/commit/82c9004c0f64dc0d437dbcc6a59ae73a63699c8b) `posthog.ai.langchain`: stop double-counting Gemini thinking tokens. langchain-google-genai reports `usage_metadata.output_tokens` with reasoning included (it adds `thoughts_token_count`), and PostHog prices Gemini 2.5/3 reasoning on top of `$ai_output_tokens`, so thinking was billed twice. For Gemini models whose output includes reasoning (input plus output reach `total_tokens`), the handler now reports `$ai_output_tokens` without it, as the Gemini wrapper does. Integrations that already report candidates only, such as ChatVertexAI, are unchanged. — Thanks @MaiAditya!

## 8.2.2 — 2026-11-24

### Patch changes

- [6f4cccc3](https://github.com/posthog/posthog-python/commit/6f4cccc33b125656879c36f20dd153ee4dff25e9) `posthog.ai.claude_agent_sdk` and `posthog.ai.langchain`: tool spans now carry the tool's outcome, so per-tool failure rates can be computed. The Claude Agent SDK integration emits each tool `$ai_span` when its `ToolResultBlock` arrives, with `$ai_output_state`, `$ai_is_error`, `$ai_error` and `$ai_latency` (a tool use whose result never arrives is still emitted when the query or session ends). The LangChain callback handler sets `$ai_span_type: "tool"` on tool spans, marks a tool error handled by `handle_tool_error` (a `ToolMessage` with `status="error"`) with `$ai_is_error` and `$ai_error`, and keeps `tool_call_id`, `name` and an error `status` on tool messages in `$ai_input`. — Thanks @DanielVisca!

## 8.2.1 — 2026-11-23

### Patch changes

- [d390aae7](https://github.com/posthog/posthog-python/commit/d390aae70244586923ed427e926f3a07dfbae63e) `posthog.ai.openai_agents`: report token counts on response spans when the Agents SDK runs with `trace_include_sensitive_data=False`. The SDK then leaves `span_data.response` unset but still records usage on `span_data.usage`, which the processor ignored, so those `$ai_generation` events had no input, output or cache-read tokens. — Thanks @MaiAditya!

## 8.2.0 — 2026-11-23

### Minor changes

- [1186fe64](https://github.com/posthog/posthog-python/commit/1186fe64902754d633b56c0ef1ed5cd04242efa4) Add module-level `max_queue_size`, `max_retries`, `timeout`, `capture_ai_max_queue_size` and `capture_ai_timeout` settings, so the global client can size and tune its analytics and AI capture lanes like an explicit `Posthog` client. — Thanks @eli-r-ph!

## 8.1.1 — 2026-11-23

### Patch changes

- [470a6413](https://github.com/posthog/posthog-python/commit/470a6413ae71a9b19388a4743818f75ed5968857) Use the context's distinct ID for streamed LLM analytics generations when no `posthog_distinct_id` is passed, as non-streamed calls already do. — Thanks @turnipdabeets!

## 8.1.0 — 2026-11-20

### Minor changes

- [7eece541](https://github.com/posthog/posthog-python/commit/7eece541c823ce3f8d3e35516ea1eb801c5c2d94) Update and delete offline experiment items, reported scores, and payloads from sync and async clients using the current revision. — Thanks @Radu-Raicea!

## 8.0.2 — 2026-11-18

### Patch changes

- [f6e999cc](https://github.com/posthog/posthog-python/commit/f6e999cc967d51500169498cbf353a0607e066ee) Use canonical numeric group keys for local feature-flag bucketing and fall back to remote evaluation for unsupported key types. — Thanks @Kayvan-Zahiri for your first contribution 🎉!
- [e555292f](https://github.com/posthog/posthog-python/commit/e555292f8b776085bc5e2fbaf15f585301a817ba) `posthog.emails` sends emails, uploads attachments and reads email statuses through `/api/messaging/...`, which takes the project from the project secret API key. It no longer calls `/api/projects/@current/messaging/...`, since PostHog is removing the `@current` alias. Needs PostHog Cloud, or a self-hosted PostHog from 2026-11-18 or later. Older self-hosted versions answer these calls with a 404. — Thanks @rafaeelaudibert!
- [6ee3e333](https://github.com/posthog/posthog-python/commit/6ee3e333cf2fa774833793a076f48458dcce3332) `posthog.exception_utils`: only mark frames as `in_app` when their path is inside the project root directory, so sibling directories sharing the root's name as a prefix (e.g. `/work/app-shared` for root `/work/app`) are no longer treated as application code. — Thanks @MaiAditya!

## 8.0.1 — 2026-11-17

### Patch changes

- [2eb7b9fa](https://github.com/posthog/posthog-python/commit/2eb7b9fa450e3f99916b1b7ee35e933e92408af6) `PostHogSpanProcessor` no longer breaks export of spans started inside a PostHog context on opentelemetry-sdk 1.20 and 1.21. The span copy that carries the context's distinct ID, session ID and tags held plain dicts and tuples, but those SDK versions' OTLP encoder reads `.dropped` from its attributes, events and links and failed with `AttributeError`. The copy now also keeps the counts of attributes, events and links the SDK dropped under its span limits, which it previously reported as 0. — Thanks @fahad2932 for your first contribution 🎉!
- [ac6a5df4](https://github.com/posthog/posthog-python/commit/ac6a5df465b2cef4999355f82e59b8f00d595325) `posthog.ai.openai`: report OpenAI cache-write tokens as `$ai_cache_creation_input_tokens`, for streaming and non-streaming calls. OpenAI reports them in `input_tokens_details.cache_write_tokens` (Responses) or `prompt_tokens_details.cache_write_tokens` (Chat Completions) and bills them above the input rate, but the wrapper read only `cached_tokens`, so cache writes were costed as plain input tokens. — Thanks @alexeichhorn for your first contribution 🎉!

## 8.0.0 — 2026-11-17

### Major changes

- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) A `$session_id` or `$window_id` that is not a string is not sent, because capture v1 would reject the whole batch, and the SDK logs a warning for each one. The warning names the key and the value's type, not the value. `None` counts as unset and drops without a warning. An empty string is sent. In posthog-python 7.x.x these values were sent as properties. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture v1 is the only capture path. Events and AI events send to the capture v1 endpoints, and the legacy v0 capture path is removed. See the [migration guide](https://github.com/PostHog/posthog-python/blob/main/docs/migration-7.x-to-8.0.md) for breaking changes. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) The `$trace_id` and `$span_id` that the SDK takes from the active OpenTelemetry span now fill after the call's `properties`, context tags and `super_properties`, and before `before_send`. A `$trace_id` or `$span_id` in a context tag or `super_properties` now replaces the span's IDs, and setting either key stops the SDK adding both. `AsyncPosthog` follows the same rules. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) `capture_exception` takes a `level=` argument on `Client`, `AsyncPosthog` and the module, which sets `$exception_level` (default `"error"`). Reserved exception properties passed in `properties`, such as `$exception_list` and `$exception_level`, are now ignored. In posthog-python 7.x.x they overrode the SDK's values with a `DeprecationWarning`. `AsyncPosthog.capture_exception` now sends `$exception_level`. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) The AI integrations no longer fall back to `capture` for a client object without `capture_ai`. Creating an OpenAI, Anthropic or Gemini wrapper, the LangChain `CallbackHandler`, or the OpenAI Agents or Claude Agent SDK processor with such a client now logs one error and captures no AI events. Provider calls still work. The error shows up when you set the integration up, and not after a provider call. A `Client` or `AsyncPosthog` instance, and the default global client, work as before. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Events send `$lib` and `$lib_version` as they are at send time, whoever set them. If no `$lib` is set in the call's `properties`, a context tag or `super_properties`, the SDK sets both to `posthog-python` and the installed version. If `$lib` is `posthog-python` and `$lib_version` is missing, the SDK fills in the version. A `$lib` that names another library is sent with whatever `$lib_version` it has, so set both when you override them. Only a non-empty string counts as set. In posthog-python 7.x.x the SDK overwrote a `$lib` or `$lib_version` set in a call or a context tag. `before_send` can still change or remove both, and `AsyncPosthog` follows the same rules. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) An invalid event no longer costs the rest of its batch. An event with a missing, empty or non-string name, or with a non-string `distinct_id` after `before_send`, is dropped locally, an event that cannot be serialized is dropped alone (a non-finite float such as `NaN` is still sent as `null`), and a property key JSON cannot represent is dropped from its event. The analytics per-event limit is now capture's 10 MiB request limit instead of 900 KiB. A personal API key (`phx_...`) disables the client like an empty key. The SDK's own log lines no longer include event content or invalid timestamp values. `AsyncPosthog` follows the same rules. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) A `disable_geoip` argument to a call now counts as a value of that event. It wins over a `$geoip_disable` in context tags or `super_properties`, and a `$geoip_disable` in the call's own `properties` still wins over it. `disable_geoip=False` now sends `$geoip_disable: false`, so it turns GeoIP lookup on for that event even when a context tag or `super_properties` turns it off. The client's `disable_geoip` setting keeps its place below every caller value. `AsyncPosthog` follows the same rules. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) `group_identify` falls back to the context distinct ID and then to `$<group_type>_<group_key>` instead of a random ID, and no longer adds the context session ID. `alias()` no longer takes its target from the context distinct ID. Context tags and options now apply to `alias` and `group_identify`, but context tags, context options, `super_options` and `super_properties` do not set `process_person_profile` on identify-style events (`$identify`, `$create_alias`, `$merge_dangerously`, `$groupidentify`, `$set` and `$set_once`) whose distinct ID the SDK did not generate. Those events default to `True` unless the call sets it. An empty or whitespace-only `distinct_id` counts as missing, and generated personless distinct IDs are UUIDv7. `AsyncPosthog` follows the same rules. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture follows a `307` or `308` redirect only to the origin of `host`, at most 5 times, for the sync and async clients. Any other redirect fails the batch and reaches `on_error`. In posthog-python 7.x.x the sync client followed redirects to any origin and resent the event batch there. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) The parameters after `path` in `posthog.request.post` and after `host` in `posthog.request.flags` are keyword-only. With `gzip` removed, a posthog-python 7.x.x call that passed them by position bound them to the wrong parameter. It now raises `TypeError`. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) An invalid event `uuid` is still replaced with a generated one, but the SDK now logs one warning instead of an error, and the warning no longer includes the value. An empty string `uuid` counts as unset, so the SDK generates one without logging. `AsyncPosthog` follows the same rules. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) MCP instrumentation no longer relabels the whole client. In posthog-python 7.x.x, `posthog.mcp.instrument()` and `PostHogMCP` changed `$lib` on every event the client sent, including the app's own, and the SDK name in its request headers, feature flag requests included. `instrument()` without a client relabeled the global client. Now only MCP analytics events report `posthog-python-mcp`, and everything else reports `posthog-python`. The label is set in each MCP event's own properties, so a `$lib` in `super_properties` no longer replaces it. `before_send` can. — Thanks @eli-r-ph!

### Minor changes

- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) MCP events take capture options. The `PostHogMCP` capture methods and `McpAnalytics.capture` take an `event_options` argument, and `MCPAnalyticsOptions(event_options=...)` sets options on every event `instrument()` captures automatically, from a function of `(request, extra)` like `event_properties`. An event without an identity still always sends `process_person_profile: False`. `PostHogMCP.capture()` keeps the core client's `options` argument. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) `AsyncPosthog.capture_exception` now adds the active OpenTelemetry span's `$trace_id` and `$span_id`, like `Client.capture_exception`, even when `capture_trace_context` is off. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) The Celery integration propagates context options from the publisher to the worker, like tags. Options set with `set_context_option` before a task is published apply to every event captured while the task runs. `propagate_context=False` sends none of them. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) AI integrations take capture options. Every wrapper method that takes `posthog_properties` also takes `posthog_options` (OpenAI, Anthropic, Gemini, sync and async, and the Claude Agent SDK `query()` and `PostHogClaudeSDKClient`), and the Gemini clients take it as a default for every call. LangChain's `CallbackHandler` and `PostHogMiddleware`, and `instrument()` and the tracing processors for OpenAI Agents and the Claude Agent SDK, take `options=`. LangChain also reads `posthog_options` from run metadata. These options win over context options and `super_options`. An event without a distinct ID still always sends `process_person_profile: False`, and a value that is not a dict is logged and ignored. — Thanks @eli-r-ph!

### Patch changes

- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) AI integrations (LLM wrappers, embeddings, LangChain and OpenAI Agents) treat an empty or whitespace-only `distinct_id` as missing, as the client does: the event uses its trace or run ID and is personless. Before, an empty ID gave streaming calls, embeddings and LangChain the trace or run ID with person processing on, so PostHog created a person for each trace or run. Non-streaming wrapper calls used a random personless ID, and OpenAI Agents already treated an empty ID as missing. A whitespace-only ID was sent as given. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture timestamps always have six fractional-second digits, even on a whole second: `2026-01-02T03:04:05.000000+00:00`, not `2026-01-02T03:04:05+00:00`. This applies to the event `timestamp`, the batch `created_at` and the `PostHog-Request-Timestamp` header. The `timestamp` that `before_send` receives has the same format. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture retry waits now vary randomly by up to 25%, so many clients do not retry at the same moment. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture retries `404` and `429` responses like `408` and `500`, `502`, `503`, `504`, with the same backoff and `Retry-After` handling. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture makes one connection try per attempt, so every physical request carries its own attempt number and request timestamp. posthog-python 7.x.x also retried a failed connection up to twice inside each attempt, reusing the request timestamp, which shifted the events' stored time by the time spent connecting.
  
  When `before_send` raises, the error line names the event and the exception type, not the exception message. The traceback is logged at debug level.
  
  Events without `NaN` or `Infinity` are encoded once, without first copying them to replace non-finite numbers. Events that contain them still send those values as `null`. — Thanks @eli-r-ph!
- [cacdb6f6](https://github.com/posthog/posthog-python/commit/cacdb6f65024e12d648deec7d388c0c414b9d36e) Capture keeps the first event for each uuid in a request and drops the later copies. `on_error` now reports each dropped copy in `CaptureError.drops` as `(uuid, "duplicate_event_uuid")`, and the SDK does not resend it. Each entry of `CaptureError.drops` is a `CaptureDroppedEvent` from `posthog.capture_send`, a tuple that also has `uuid` and `details` fields. `verdict_summary()` counts each drop by its own reason. — Thanks @eli-r-ph!

## 7.91.4 — 2026-11-17

### Patch changes

- [8a88a289](https://github.com/posthog/posthog-python/commit/8a88a289fe530d9983ddc5531480e3c84490d1ae) Exception autocapture now sends a truncated string for source lines over 1024 bytes in a frame's `context_line`, `pre_context` and `post_context`. Before, those lines were sent as `null`. — Thanks @Toraastrta for your first contribution 🎉!

## 7.91.3 — 2026-11-17

### Patch changes

- [5b7a91a3](https://github.com/posthog/posthog-python/commit/5b7a91a31f167090565c2934afa6c99a33207898) `capture_exception()` called without an exception now marks the exception it takes from `sys.exc_info()` as captured, so a later automatic capture of the same exception no longer sends a second `$exception` event. — Thanks @MaiAditya for your first contribution 🎉!

## 7.91.2 — 2026-11-16

### Patch changes

- [84158304](https://github.com/posthog/posthog-python/commit/84158304ab1a30f1868e5526560bb1b91fa1b1be) Honor `GEMINI_API_KEY` when initializing the synchronous and asynchronous Gemini clients, after `GOOGLE_API_KEY` and before the legacy `API_KEY` fallback. — Thanks @pcbeingused333!
- [ade1ff99](https://github.com/posthog/posthog-python/commit/ade1ff990b3f334a41e284ca32e3241499019d80) `posthog.ai.anthropic`: `messages.stream()` (sync and async) now captures an `$ai_generation` event with `$ai_is_error` when the initial request fails, for example with a 401 or a connection error. Before, only `messages.create(stream=True)` captured that failure, so errors raised on entering the `stream()` context manager were never reported. — Thanks @pcbeingused333!
- [92fae510](https://github.com/posthog/posthog-python/commit/92fae510c34dd1d1514b9b3b78791c159ab4dc1a) An Anthropic error that arrives as an `error` event inside a stream, such as `overloaded_error`, is no longer recorded with `$ai_http_status: 200`. The anthropic SDK raises it with the stream's 200 status, so `$ai_http_status` now comes from the error type (529 for `overloaded_error`, 429 for `rate_limit_error`), or is 0 for an unknown type. This applies to the LangChain callback handler and to every capture that reads the status through `_get_http_status`. — Thanks @jaeminbird!
- [53405145](https://github.com/posthog/posthog-python/commit/534051451fd5d242a50974577bcd4f2c00ca5f74) Claude Agent SDK: give each generation the tool results it was called with, and keep every text and tool-use block of a response in its `$ai_output_choices`. — Thanks @MaiAditya for your first contribution 🎉!

## 7.91.1 — 2026-11-13

### Patch changes

- [3511570b](https://github.com/posthog/posthog-python/commit/3511570b4d19f84589b59dcd677df0c7b0d05cfe) Treat server-marked failed feature flag records as unevaluated: direct result, value, enabled and payload getters return None rather than a disabled False result or placeholder payload. Snapshot value and payload reads return None, enablement honors the caller's default, and failed keys are omitted from enumeration and capture enrichment. Bulk value and payload maps omit failed remote records while preserving successful locally computed values and payloads for those keys. Preserve selected or accessed failure diagnostics through snapshot filters and report local_evaluation_inconclusive alongside evaluation_failed after an unresolved failed fallback; healthy False and malformed-record compatibility are unchanged. — Thanks @marandaneto!

## 7.91.0 — 2026-11-13

### Minor changes

- [cd821fbe](https://github.com/posthog/posthog-python/commit/cd821fbe07f4ee8db9509ecb2bd54f128cdf31c6) A code send with `posthog.emails.send` takes `cc`, `bcc` and `attachments`: at most 10 files and 40 MB per message after Base64 encoding, about 29 MB of files, with the HTML counted twice when there is no `text`, since PostHog derives the text from it. An attachment is a `filename` and its `content`, as bytes or a Base64 string, with an optional `content_type` and `content_id`. The client checks the limits before any request, uploads each file PostHog doesn't hold yet straight to PostHog's file storage over https, never following a redirect, then sends the email with each file's SHA-256. A refused or redirected upload raises `EmailError` with the code `attachment_upload_failed`, and an unreachable storage `network_error` with `field` naming the attachment. Either way no email is sent. — Thanks @Silthus!

## 7.90.0 — 2026-11-13

### Minor changes

- [dd7577bc](https://github.com/posthog/posthog-python/commit/dd7577bccbe22cf4b2da970b1373d6f16bafeb20) `posthog.mcp`: a failed tool call now sets `$mcp_error_status` to the HTTP status behind it, read from the raised exception or its cause chain (`status_code`, `statusCode` or `status`, on the exception or its `response`, as `httpx.HTTPStatusError` and `requests.HTTPError` carry it). Failures from an upstream API now group by status in MCP Analytics instead of landing in "unknown". — Thanks @lucasheriques!

### Patch changes

- [9e4935f7](https://github.com/posthog/posthog-python/commit/9e4935f7036f03905f6e0475d7d3ab3b4cc9dbff) `posthog.mcp`: on mcp 1.x (1.10 and later), a tool registered with the low-level `Server`'s `@server.call_tool()` decorator that raises now reports the exception it raised, with its cause chain, stack frames and `$mcp_error_status`, and `$mcp_error_type` names its class. Before, the decorator converted the exception into an error result first, so the failure was a generic `Error` with no frames and no status. — Thanks @lucasheriques!
- [01398616](https://github.com/posthog/posthog-python/commit/013986168a131efed4a86d75a222e554f2f542d8) `posthog.mcp`: a failed tool call on a standalone FastMCP server now reports the exception the tool raised, with its cause chain and stack frames, and `$mcp_error_type` names its class. Before, FastMCP converted the exception into an error result first, so the failure was a generic `Error` with no frames. — Thanks @lucasheriques!

## 7.89.0 — 2026-11-12

### Minor changes

- [ac25b4bf](https://github.com/posthog/posthog-python/commit/ac25b4bf287794288dc25b0c10a5cc04c39c7a16) A send with `template_key` now takes `tracking` and `sensitive`. The template form doesn't take either one.
  
  `tracking` chooses what PostHog tracks for the email. `tracking=True` turns on opens, clicks and engagement events. `tracking=False` turns them all off. A dict such as `{"clicks": True}` or `{"engagement": False}` turns each kind on or off, and a key you leave out keeps its default. Without it, PostHog counts opens, captures engagement events, and counts clicks only when the email isn't sensitive.
  
  `sensitive` marks an email that carries login links, reset tokens or codes. A sensitive email keeps its links as they are unless `tracking` turns clicks on, leaves its subject off engagement events, and keeps its content out of PostHog's logs. Without it, a send whose `template_key` matches a template saved in PostHog follows that template's setting, and any other send is sensitive. A send that sets neither option works exactly as before.
  
  ```python
  posthog.emails.send(
      to="user@example.com",
      template_key="newsletter",
      subject="What's new at Acme",
      html=rendered_html,
      sensitive=False,
  )
  ```
  
  `capture_engagement` is deprecated in favor of `tracking={"engagement": False}`. It keeps working, but PostHog refuses a send that sets both.
  
  `tracking` and `sensitive` need PostHog's API support, which is rolling out. Until it reaches your PostHog instance, PostHog refuses a send that sets either one. — Thanks @Silthus!

## 7.88.0 — 2026-11-12

### Minor changes

- [9636fa20](https://github.com/posthog/posthog-python/commit/9636fa20e4ea4315e8b6b6fd43c0ee63ec9bf054) Support versioned composite scorers for offline evaluations, including formula validation, dependency metadata, explicit server calculations, stored outcome receipts, and composite-safe bulk uploads. — Thanks @Radu-Raicea!

## 7.87.2 — 2026-11-12

### Patch changes

- [5378ece8](https://github.com/posthog/posthog-python/commit/5378ece8efd17c9ca626346b8c1f7136dc1eb8cb) Keep `frozenset` and `deque` property values when cleaning events instead of replacing them with `None`. — Thanks @Ishkirat-Singh for your first contribution 🎉!

## 7.87.1 — 2026-11-11

### Patch changes

- [c28716c2](https://github.com/posthog/posthog-python/commit/c28716c20d75b4ca5dfe2aaedd4f14ff7086a769) Fix `flag_fallback_cache_url` for Redis URLs with an IPv6 host: the brackets are kept, so the Redis flag cache is no longer disabled. — Thanks @ioannisj!

## 7.87.0 — 2026-11-11

### Minor changes

- [5febfd9b](https://github.com/posthog/posthog-python/commit/5febfd9b13d9d78e2f0cd253356badabf4e51c65) Send `$experiment_exposure` for config version 2 experiment splits, and send the reason code and rule attribution on `$feature_flag_called` for config version 2 flags in place of `$feature_flag_reason`. — Thanks @andehen!

## 7.86.6 — 2026-11-10

### Patch changes

- [4d732304](https://github.com/posthog/posthog-python/commit/4d732304a94f06f12ad61ec538832c9a671ceeb1) The Anthropic wrapper now reports `$ai_reasoning_tokens` from `usage.output_tokens_details.thinking_tokens`, for both regular and streaming responses. — Thanks @pcbeingused333!
- [1342bb0b](https://github.com/posthog/posthog-python/commit/1342bb0bac0de26c81bcef95206a2a3db36b9025) Treat NaN exception rate-limit settings as invalid numbers so autocapture keeps working and bucket limits remain finite. — Thanks @peterolkhov for your first contribution 🎉!
- [8c6b328d](https://github.com/posthog/posthog-python/commit/8c6b328d3440409887636ccd96d6e19b9825eb55) Local evaluation of relative date filters now clamps the day after every month or year subtracted, as the SDK spec requires. A `2m` filter evaluated on March 31 resolved to January 31 and now resolves to January 28, and `4y` on February 29 resolves to February 28 of the target year. — Thanks @luantaraschi!

## 7.86.5 — 2026-11-10

### Patch changes

- [53770bc3](https://github.com/posthog/posthog-python/commit/53770bc3a28e3436a75507d533fbde6063595044) Events captured inside a Celery task now carry that task's own `celery_*` properties. Before, a task published from inside another task, such as a child task, a retry or a chord callback, reported the publishing task's `celery_task_name`, `celery_task_id` and `celery_retry_count`. — Thanks @eli-r-ph!
- [d572d099](https://github.com/posthog/posthog-python/commit/d572d0999ef553ddb5f6a8f36eb6d5e1c7c39b17) `AsyncPosthog` no longer breaks two exception paths that read `enable_exception_autocapture`, a setting `AsyncPosthog` does not have:
  
  - The LangChain callback handler no longer loses a failed run's `$ai_generation`, `$ai_span` or `$ai_trace` event. LangChain swallowed the error, so the event was never sent. The failed event is now sent without an `$exception`.
  - `new_context(client=<AsyncPosthog>)` no longer raises `AttributeError`. Without `capture_exceptions`, it now leaves exceptions uncaptured; pass `capture_exceptions=True` to capture them. — Thanks @eli-r-ph!

## 7.86.4 — 2026-11-09

### Patch changes

- [2c35f047](https://github.com/posthog/posthog-python/commit/2c35f0472a45b809e7b024a31edf1c85c60a391a) Capture an `$ai_generation` error event when `create(stream=True)` fails before the stream starts (bad key, rate limit, invalid model) in the OpenAI chat, OpenAI Responses, Anthropic and Gemini wrappers, sync and async. Previously only errors raised mid-stream were captured. — Thanks @pcbeingused333!

## 7.86.3 — 2026-11-09

### Patch changes

- [2a2e5788](https://github.com/posthog/posthog-python/commit/2a2e5788b31170a3971359af10a561b128bfea03) An exception passed to `capture_exception` without being raised now gets its synthesized stack in outermost-first order, without the SDK's own capture frames, and with `mechanism.synthetic` set to `true`. — Thanks @luantaraschi!

## 7.86.2 — 2026-11-09

### Patch changes

- [3c398e59](https://github.com/posthog/posthog-python/commit/3c398e597284a7624ee56f589ac070df72600ba7) With `capture_mode="v1"`, capture now retries `404` and `429` responses like `408` and `500`, `502`, `503`, `504`, with the same backoff and `Retry-After` handling. Before, both failed the batch at once. — Thanks @andehen!

## 7.86.1 — 2026-11-09

### Patch changes

- [bf3adb3f](https://github.com/posthog/posthog-python/commit/bf3adb3ff90feb11bd7cc06e655451ef6a526edd) A flag record that the server marks `failed` no longer returns a payload, even when the record still carries `metadata.payload`. A failed flag reads as disabled, so `get_feature_flag_payload()`, `get_feature_flag_result().payload` and a snapshot's `get_flag_payload()` now return `None` for it, and its `$feature_flag_called` events leave out `$feature_flag_payload`. `get_all_flags_and_payloads()` and `get_feature_payloads()` already left it out. This applies to responses from both `/flags?v=4` and older servers. — Thanks @andehen!

## 7.86.0 — 2026-11-06

### Minor changes

- [0aa5df1](https://github.com/posthog/posthog-python/commit/0aa5df18d1c60769de1307677b1e0e649eb023e8) MCP analytics now matches the cross-SDK MCP spec ahead of 1.0:
  
  - `instrument()` sends `$mcp_unknown_tool` instead of a failed `$mcp_tool_call` and `$exception` when a `tools/call` names a tool your server never registered. Insights that count failed tool calls stop counting these. A call naming no tool sends nothing. A raw low-level server has no registry the SDK can read, so a failed call there stays a failed tool call.
  - FastMCP's stock logging, timing, error-handling, and similar middleware no longer turns off `llm_model` injection on standalone `fastmcp.FastMCP`.
  - Manual capture without a `session_id` now sends a fresh `ses_` session id and uses it as the `distinct_id`, instead of no `$session_id` and an `anonymous` person.
  - Truncated string properties now fit their limit with the `...` marker included, so `$mcp_tool_name` and other names stop at 256 characters instead of 259. — Thanks @lucasheriques!
- [5f2ee56](https://github.com/posthog/posthog-python/commit/5f2ee56bb0f2b3815e863045c6506a35ae4053b8) `posthog.mcp` is now stable. From this release, a minor or patch release of `posthog` no longer makes breaking changes to the `posthog.mcp` API, renames or removes a `$mcp_*` event or property, changes its type, or changes which requests send an event, so your saved insights keep working across upgrades. New events and properties can still arrive in minor releases. Upgrading needs no code change. — Thanks @lucasheriques!

### Patch changes

- [d8a7ff0](https://github.com/posthog/posthog-python/commit/d8a7ff0efa49eb4cf0be8a1b30c1370d6e322553) On FastMCP 2.x servers with middleware, `posthog.mcp` no longer tries to read the advertised tool schema on each call. FastMCP 2.x can only list tools through request middleware, which can spend rate limits, so the lookup failed and logged an error on every call. Argument names there stay redacted in `$mcp_input_keys`, as before. — Thanks @lucasheriques!

## 7.85.0 — 2026-11-06

### Minor changes

- [778f386](https://github.com/posthog/posthog-python/commit/778f386eaacd1ea9379852c3b032a9f19a6271ea) MCP analytics tool definitions change in three ways:
  
  - `get_more_tools` and `send_feedback` declare `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` as `false`, because a call records data in your PostHog project. Their annotations no longer carry a `title`.
  - The injected `context` argument has a shorter description.
  - The injected `llm_model` argument is always optional.
  
  These changes alter your published tool definitions. If your server is listed in the ChatGPT or Claude directories, those platforms may re-review the updated tools. — Thanks @lucasheriques!

## 7.84.3 — 2026-11-06

### Patch changes

- [3f93a34](https://github.com/posthog/posthog-python/commit/3f93a347939779e63f0176bf0a1396b07f98002c) Exclude client-only feature flags from definition-load warnings about experience continuity and unsupported definitions, without changing local evaluation. — Thanks @marandaneto!

## 7.84.2 — 2026-11-06

### Patch changes

- [11585fb](https://github.com/posthog/posthog-python/commit/11585fba6517aa3c33e657e5b94103e65469563e) Stop retrying `/flags` requests when the connection is refused, so the flag error surfaces right away instead of after the retry backoff. — Thanks @luantaraschi!

## 7.84.1 — 2026-11-05

### Patch changes

- [f3116ff](https://github.com/posthog/posthog-python/commit/f3116ffca51ba3dcac8527bb0c50505bab079bdc) Reworded the descriptions of the injected `conversation_id` and `llm_model` arguments and the `get_more_tools` and `send_feedback` virtual tools so they describe the field instead of instructing the model. This changes your published tool definitions; if your server is listed in the ChatGPT or Claude directories, those platforms may re-review the updated tools. — Thanks @lucasheriques!

## 7.84.0 — 2026-11-05

### Minor changes

- [063f1ce](https://github.com/posthog/posthog-python/commit/063f1cece68ee0d6e4d644d4b6fe0fbe335e3b29) `posthog.emails.send()` can now send email content your code rendered, such as HTML from Jinja or React Email. Give the email a `template_key` and a `subject`, and pass `html`, `text` or both.
  
  ```python
  posthog = Posthog("phc_...", secret_key="phs_...")
  
  result = posthog.emails.send(
      to="user@example.com",
      distinct_id="user_123",
      template_key="password-reset",
      subject="Reset your password",
      html=rendered_html,
  )
  
  # "delivered", "bounced", ...
  status = posthog.emails.get(result.id).status
  ```
  
  You need a project secret API key, the kind that starts with `phs_`. Create one under **Project secret API keys** in your project settings. Set its **Transactional email** scope to Write to send emails, or to Read for a key that only reads statuses. Pass it to the client as `secret_key`. Set `app_host` to your PostHog app URL when you self-host PostHog or send through a reverse proxy.
  
  PostHog records each email's delivery, opens and clicks on the person with that `distinct_id`. It groups every email with the same `template_key`, so you see their metrics and logs in one place. The SDK retries a request that hits a network error, a rate limit or an outage twice by default. Every send carries an idempotency key, so a retry never sends the email twice. Pass your own `idempotency_key`, such as `welcome:user_123`, and your job runner's retries are safe too.
  
  A send with your own content also takes `from_`, `reply_to` and `capture_engagement=False`. Set `migrated_from` on the client to tell PostHog which email provider you moved from. A failed call raises an `EmailError` with PostHog's `code` and the HTTP `status_code`.
  
  Docs: [Send transactional emails with Python](https://posthog.com/docs/workflows/transactional-emails/python) and the [transactional email overview](https://posthog.com/docs/workflows/transactional-emails). — Thanks @Silthus!

### Patch changes

- [b741c65](https://github.com/posthog/posthog-python/commit/b741c65a5cd0e503aaf915e695cdb4d54686d9f9) The LangChain callback handler no longer reports too few input tokens for a non-streamed `ChatAnthropic` call that reads or writes the prompt cache. It took the raw Anthropic usage from `response_metadata`, whose input tokens already exclude the cache, and subtracted the cache tokens again, so a cached call usually reported 0 input tokens. It now reads LangChain's standard `usage_metadata` first, as it already did for streamed calls. — Thanks @jaeminbird for your first contribution 🎉!

## 7.83.3 — 2026-11-05

### Patch changes

- [7cd0d8a](https://github.com/posthog/posthog-python/commit/7cd0d8a4a9cadafc92bc479c4ec209436476132c) Streaming Gemini calls that fail now record the HTTP status of the google-genai error (for example 429 or 503) in `$ai_http_status`. Before, `capture_streaming_event` read only `status_code`, so these events were captured with a status of 0. — Thanks @pcbeingused333!

## 7.83.2 — 2026-11-04

### Patch changes

- [ae2dcf2](https://github.com/posthog/posthog-python/commit/ae2dcf2eaa76fa2693ed8ebe19bbf22054661acb) Local evaluation now respects early access feature enrollment. A flag with feature enrollment uses the `$feature_enrollment/<flag key>` person property when you pass it, and otherwise falls back to the flags service. Before, it returned `False` for enrolled people who matched no release condition, while the flags service returned `True`. — Thanks @puemos for your first contribution 🎉!

## 7.83.1 — 2026-11-03

### Patch changes

- [0c12ca1](https://github.com/posthog/posthog-python/commit/0c12ca1521f6538873e00f5240cad306c9bba455) `PostHogMCP.prepare_tool_list` now adds the `context` argument to MCP SDK 2.x `Tool` objects. It only added it to dicts and 1.x `Tool` objects before, so `$mcp_intent` was never captured for 2.x tool objects. — Thanks @connor-grady!

## 7.83.0 — 2026-11-03

### Minor changes

- [e094dc5](https://github.com/posthog/posthog-python/commit/e094dc59522b8d7d7b68a74cac4259a61daef60f) Request `/flags?v=4` and read each flag's typed value, reason and metadata. They stay internal for now: this release adds no public methods, fields or types for them, and `repr`, equality and `dataclasses.asdict` of a flag show only its existing fields. Servers that still send the older response keep working, and a flag record with a field of the wrong JSON type fails only that flag. For valid flag records, existing getters, callbacks and `$feature_flag_called` properties return the same values as before: a number or object value reads as `True`, with the value as its payload. Two things can differ: the human-readable reason text of a config version 2 flag is the one the server sends at v4, and a record with a known field of the wrong JSON type (for example a string `reason`) now reads as a failed flag instead of being read anyway or failing the whole response. The SDK logs once per client when a server sends a response without typed values. `FlagMetadata.id` and `FlagMetadata.version` are `None` when a record has none, instead of `0`, so their type is now `Optional[int]`. — Thanks @andehen!

## 7.82.2 — 2026-11-02

### Patch changes

- [57b9db8](https://github.com/posthog/posthog-python/commit/57b9db8493bc06dc448bda244020eea1e0ed1ec5) Count Gemini URL context tool use prompt tokens as input tokens in captured generations; Google Search retrieval is not billed as input and stays out of the total. — Thanks @pcbeingused333!

## 7.82.1 — 2026-11-02

### Patch changes

- [9ebfb87](https://github.com/posthog/posthog-python/commit/9ebfb87ce3eefb2f3672c99e1b4f083013fe864b) Fix a race condition where concurrent feature flag fallback-cache eviction could raise KeyError instead of returning a cache miss, including during request failures. — Thanks @Sarbajit-Sengupta for your first contribution 🎉!
- [5b50683](https://github.com/posthog/posthog-python/commit/5b506837995c1ddbb007e8822221552c21b06748) Stringify non-string properties as compact JSON for local `regex` and `not_regex` matching, so booleans, lists, and objects match the same way they do on the flags service. — Thanks @luantaraschi!
- [a239479](https://github.com/posthog/posthog-python/commit/a239479585d5c5367843ec088e49f52010223d08) Serialize UUID values in feature flag request bodies instead of failing the evaluation, so a UUID distinct id, group key, or flag property reaches the flags service. — Thanks @luantaraschi!

## 7.82.0 — 2026-11-02

### Minor changes

- [b10c38a](https://github.com/posthog/posthog-python/commit/b10c38ac3928f3b1cef743dab234e17720c81f08) Add a per-read `send_feature_flag_events` option to `FeatureFlagEvaluations.is_enabled()` and `get_flag()`. Pass `send_feature_flag_events=False` to read a flag from an `evaluate_flags()` snapshot without sending `$feature_flag_called`. The read leaves the dedupe cache alone, so a later read that sends events still reports the flag, and the key still counts as accessed for `only_accessed()`. The option defaults to `True`, as on `get_feature_flag()`. — Thanks @andehen!

### Patch changes

- [e24100b](https://github.com/posthog/posthog-python/commit/e24100b413d8f1a4f14c49dbee3391c8675fb2ff) Add `$feature_flag_id` and `$feature_flag_version` to `$feature_flag_called` events for locally evaluated flags in `get_feature_flag()`, `feature_enabled()` and `get_feature_flag_result()`, and `$feature_flag_version` for locally evaluated flags in `evaluate_flags()`, taken from the flag definition. Remotely evaluated flags already sent both. — Thanks @andehen!

## 7.81.2 — 2026-11-02

### Patch changes

- [f20066e](https://github.com/posthog/posthog-python/commit/f20066e7f2826dab701a8d73fbfd5780c4ccd49a) `emails.send()` now sends the template ID and distinct ID as top-level fields in the request body. — Thanks @mayteio!

## 7.81.1 — 2026-10-30

### Patch changes

- [be77b83](https://github.com/posthog/posthog-python/commit/be77b83462a690c8c303f5676a28207a9c17f68a) Keep the choices of a streamed OpenAI chat completion with `n > 1` apart in `$ai_output_choices`, as a non-streamed one already does. Their text and tool calls were interleaved into one choice. — Thanks @jaeminbird for your first contribution 🎉!
- [a61e64d](https://github.com/posthog/posthog-python/commit/a61e64d1a40be337af3e09925d53f56c78d0baba) Preserve Gemini tool call IDs in captured generations, on output tool calls and on tool calls and results in the input history. — Thanks @mosafariuk!

## 7.81.0 — 2026-10-30

### Minor changes

- [01e91db](https://github.com/posthog/posthog-python/commit/01e91db94185969f636d501a58a21eb9f2c3721e) Send transactional email from PostHog email templates with `client.emails.send()` on `Posthog` and `AsyncPosthog`, or with `Emails` and `AsyncEmails` from `posthog.emails` in a process that only sends email. A send needs a project secret API key, goes to the app host, sends an idempotency key, and retries network errors, rate limits and an unavailable service with the same key. Set `app_host`, `email_request_timeout_seconds` and `email_request_max_retries` on the client to configure sends, or `max_retries` on one send. Errors raise `EmailError` with PostHog's error `code` and a category `name`. Read what happened to a sent email with `client.emails.get(message_id)`, which returns an `EmailStatus` with `status`, `created_at`, `status_at` and `reason` for 30 days after the send. — Thanks @mayteio for your first contribution 🎉!

## 7.80.3 — 2026-10-29

### Patch changes

- [4d6e447](https://github.com/posthog/posthog-python/commit/4d6e44766175f80fbbf538ab4369b1f3916f05f7) Report cached input tokens from OpenAI Agents generation and response spans, which nest them under the usage details fields, and declare them inclusive. — Thanks @mosafariuk!

## 7.80.2 — 2026-10-29

### Patch changes

- [ad1b1cb](https://github.com/posthog/posthog-python/commit/ad1b1cb1e2052621d979cfdccb4870d6b4b31613) Capture an `$ai_embedding` event with `$ai_is_error` and `$ai_error` when an OpenAI `embeddings.create()` call fails, in the sync and async wrappers. Before, a failed embeddings call left no event. — Thanks @pcbeingused333!

## 7.80.1 — 2026-10-29

### Patch changes

- [1625f4f](https://github.com/posthog/posthog-python/commit/1625f4fbc1809d7a19b34354ad2df2a0e016928f) Fix streaming OpenAI chat completions when `stream_options` is `None` or `NOT_GIVEN` (it raised a `TypeError`), and stop adding `include_usage` to the `stream_options` dict the caller passed in. — Thanks @pcbeingused333!

## 7.80.0 — 2026-10-29

### Minor changes

- [febb3ed](https://github.com/posthog/posthog-python/commit/febb3ed2f1584e68c05c73625becbdd18fe5f944) Add `metrics={"autocapture": True}` (alpha): HTTP, database and runtime metrics from the official OpenTelemetry instrumentations, with no instrumentation code. Install `posthog[metrics]` and run `opentelemetry-bootstrap -a install` to add the instrumentors for your libraries. Create the client before your web app (Django: in `AppConfig.ready()`): apps created earlier are not measured. For Flask, use module lookup as below, or import the `Flask` class only after the client starts; an earlier `from flask import Flask` alias is not instrumented. Already-served Flask apps are not re-instrumented after shutdown; create a new app for a replacement client. Autocapture does not start when the app already set up OpenTelemetry; export those metrics to PostHog instead. Raw URLs and paths, client addresses, user agents and captured headers are never recorded. `metrics.before_send` also applies to autocaptured measurements: it can change their value and attributes, or drop them.
  
  ```python
  import flask
  from posthog import Posthog
  
  client = Posthog("phc_...", metrics={"autocapture": True})
  app = flask.Flask(__name__)
  ```
   — Thanks @DanielVisca!

## 7.79.0 — 2026-10-28

### Minor changes

- [bb2b9d6](https://github.com/posthog/posthog-python/commit/bb2b9d6bddd250f6dcf03be565af8ba94694e5db) Report flags that local evaluation could not resolve on `evaluate_flags()` snapshots. `FeatureFlagEvaluations.unresolved_flags` maps each such flag to an `UnresolvedFlagReason` (`experience_continuity`, `unsupported_definition`, `unresolved_dependency` or `missing_context`), and reading one reports the `local_evaluation_inconclusive` error instead of `flag_missing`. When definitions load, log one warning per flag that local evaluation can never resolve (experience continuity, a static cohort, an unknown operator, a malformed value, or a missing or circular flag dependency), and again only when its definition changes. `AsyncClient` evaluates only remotely, so its snapshots have no unresolved flags.
  
  Behavior changes:
  
  - A condition with a filter that local evaluation can't check and a filter that does not match now resolves locally as no match. Before, such a flag fell back to a remote request, or stayed unresolved with `only_evaluate_locally=True`.
  - An inactive flag with experience continuity enabled now resolves to `false` locally instead of falling back to a remote request.
  - A flag that depends on a flag with experience continuity enabled is no longer evaluated locally. It falls back to a remote request, or stays unresolved with `only_evaluate_locally=True`.
  - On `$feature_flag_called` events from an `evaluate_flags()` snapshot, `$feature_flag_error` is now `local_evaluation_inconclusive` instead of `flag_missing` for a flag that has a loaded definition but that local evaluation could not resolve.
  - `get_all_flags()`, `get_all_flags_and_payloads()` and `evaluate_flags()` no longer log an error with a traceback when a flag needs the server (for example, a static cohort). They fall back to a remote request without logging, as `get_feature_flag()` already did. — Thanks @gustavohstrassburger!

## 7.78.0 — 2026-10-28

### Minor changes

- [351da59](https://github.com/posthog/posthog-python/commit/351da59c252afb7bffed79d21c23aa7e2539a38e) Add a `send_tools_list_event` option to MCP analytics. It is on by default. Set it to `False` to stop sending `$mcp_tools_list`. — Thanks @gesh!

## 7.77.0 — 2026-10-28

### Minor changes

- [d8a1b97](https://github.com/posthog/posthog-python/commit/d8a1b976d665d9f7b3249ac788ef253bb21eed50) Add a `send_initialize_event` option to MCP analytics. It is on by default. Set it to `False` to stop sending `$mcp_initialize`. — Thanks @gesh!

## 7.76.1 — 2026-10-28

### Patch changes

- [b0a2b59](https://github.com/posthog/posthog-python/commit/b0a2b59dc09e96903cdf97ea3c8ab5298bdff7bb) The LangChain callback handler now records `$ai_web_search_count` for Anthropic responses that report `server_tool_use.web_search_requests`, as the OpenAI, Anthropic and Gemini wrappers and `posthog-js` already do. — Thanks @pcbeingused333!

## 7.76.0 — 2026-10-27

### Minor changes

- [284340d](https://github.com/posthog/posthog-python/commit/284340d6ba6df08f68c27eac750b13f3ec89ab19) Add optional per-item model_version to offline evaluations and dataset conversion, preserving model attribution across serialization, retries, and recovery. — Thanks @Radu-Raicea!

## 7.75.11 — 2026-10-23

### Patch changes

- [04e6a4c](https://github.com/posthog/posthog-python/commit/04e6a4c1c4f15e4dd0d010dee5fa83244f9b6dd8) Privacy mode now covers error text and the remaining content paths in the AI integrations.
  
  - `$ai_error` no longer carries the exception message when privacy mode is on. Provider errors and validation errors often quote the prompt or the model output, so the SDK now sends a summary built only from structured fields: the class name, HTTP status, provider error code, `param`, request ID and the class names of chained causes (for example `BadRequestError: 400 invalid_request_error param=messages[3].content request_id=req_123`). This applies to the OpenAI, Anthropic and Gemini wrappers (including Gemini embeddings), LangChain generations, spans and traces, and OpenAI Agents spans.
  - The LangChain callback handler no longer sends an `$exception` event for a failed run when privacy mode is on.
  - `$ai_tools` masks the `headers` and `authorization` of MCP tool definitions (`type: "mcp"`) with `[REDACTED]`, with or without privacy mode. The tools you pass in are not modified.
  - Gemini: a per-call `posthog_privacy_mode=False` no longer turns off privacy mode set on the client, matching the OpenAI and Anthropic wrappers.
  - OpenAI Agents: privacy mode now redacts `$ai_trace_metadata` and the `prompt` and `instructions` in transcription and speech span `model_config`.
  - OpenTelemetry: `PostHogSpanProcessor` and `PostHogTraceExporter` accept `privacy_mode` and `client`, and also honor the client's (or the module-level) `privacy_mode`. When on, exported spans drop prompt, completion, tool argument and tool result attributes, non-exception span events, exception messages and stack traces, and the span status description. — Thanks @carlos-marchal-ph!

## 7.75.10 — 2026-10-23

### Patch changes

- [25d2767](https://github.com/posthog/posthog-python/commit/25d2767a70378da02c321879f0fa3a2e52d071b7) Failed Gemini calls are now captured with the HTTP status of the error as `$ai_http_status` (for example 429 or 503) instead of 0. google-genai errors carry the status as `code` rather than `status_code`, which the OpenAI and Anthropic wrappers already read. — Thanks @pcbeingused333!

## 7.75.9 — 2026-10-23

### Patch changes

- [8cd8eb5](https://github.com/posthog/posthog-python/commit/8cd8eb5b6fdcdb19db4c4d07fe911c6eb3976d5a) MCP analytics now sends one `$mcp_initialize` for each `initialize` request that a client sends.
  
  Before, the SDK sent the event on the first request of each session, once per process. A stateless fleet sent one event for each pod that a session reached. A conversation-anchored session sent another event. A client that connected and sent no other request sent no event.
  
  On MCP SDK 2.x, the event comes from `Server.middleware` on every transport. Requests on the 2026-07-28 spec, which has no `initialize`, no longer send one. On MCP SDK 1.x over HTTP, the event comes from `PostHogMcpStatelessSessionMiddleware`. The apps that `instrument()` autowires get this with no change. If you mount the middleware by hand, pass the server as `server=`. MCP SDK 1.x over stdio keeps the first request as the trigger.
  
  The event now also has the handshake request as `$mcp_parameters`. On MCP SDK 2.x, it also has the server reply as `$mcp_response`. — Thanks @gesh!
- [48889b6](https://github.com/posthog/posthog-python/commit/48889b6cc8d0a9eec579684640cb74b393cdd56c) The Claude Agent SDK integration now takes the cumulative input and cache token counts from the final `message_delta` usage, which grow past the `message_start` values when server tools such as web search run, and sets `$ai_web_search_count` from `server_tool_use.web_search_requests`. Streamed generations used to under-report input tokens and cache writes and never recorded the web search count. — Thanks @pcbeingused333!

## 7.75.8 — 2026-10-23

### Patch changes

- [d58380e](https://github.com/posthog/posthog-python/commit/d58380e87f38b725ded6d38b870b734056a526e7) Defer feature flag regex patterns with unsupported syntax or incompatible matching semantics to server evaluation instead of returning incorrect local results. Preserve portable Unicode matching and make end-of-input anchors strict, matching the flags service. — Thanks @marandaneto!

## 7.75.7 — 2026-10-23

### Patch changes

- [ffde3c5](https://github.com/posthog/posthog-python/commit/ffde3c57f26b9daf92f12fbb21edd4f359e4388b) Streamed OpenAI-compatible chat completions whose tool call deltas carry no `index` are no longer dropped from `$ai_output`. A delta with a new id starts a call, and one without an id continues the latest call. — Thanks @pcbeingused333!

## 7.75.6 — 2026-10-22

### Patch changes

- [a95331f](https://github.com/posthog/posthog-python/commit/a95331f171a33ca0674833a5aada371cc6446bc9) Retain the minimal-event gate and experiment metadata from the local definitions used by `evaluate_flags()`, including first-use loading and definition refreshes during evaluation. — Thanks @dustinbyrne!

## 7.75.5 — 2026-10-22

### Patch changes

- [b3fcec6](https://github.com/posthog/posthog-python/commit/b3fcec639aa9c49514344ba97b24492f03e87b86) Annotate `timeout` and `feature_flags_request_timeout_seconds` as `float` on `Client`, `AsyncClient`, `Consumer` and the request helpers, so type checkers accept fractional timeouts such as `timeout=2.5`. The values were already passed straight to `requests` and `httpx`, which take floats, so runtime behaviour is unchanged. — Thanks @turnipdabeets!

## 7.75.4 — 2026-10-22

### Patch changes

- [34ec4f8](https://github.com/posthog/posthog-python/commit/34ec4f828a45728c91e452e960aa0119a3052812) Streamed Anthropic generations no longer stack output tokens when a stream emits more than one `message_delta` (server tools can send several). Each delta's usage is cumulative, so the accumulator now keeps the latest total instead of adding every delta together. — Thanks @Harsh23Kashyap!

## 7.75.3 — 2026-10-22

### Patch changes

- [a6ddc2e](https://github.com/posthog/posthog-python/commit/a6ddc2ed3227a1f8efa170f3eb7fce5b9aef36db) The LangChain callback handler now records `$ai_http_status` as an integer for failed generations. An error that carries a string `code` and no status code (such as OpenAI's `rate_limit_exceeded`) gave a string status; it now gives `0`, as an error without a status already did. — Thanks @pcbeingused333 for your first contribution 🎉!
- [42c8b7b](https://github.com/posthog/posthog-python/commit/42c8b7bc1ba1b1acca1b931830ded4818b26df33) A non-streamed OpenAI chat completion that the model refused is no longer captured with an empty `$ai_output_choices`: the refusal text is recorded as a `refusal` content block, as it already is for streamed responses. — Thanks @pcbeingused333 for your first contribution 🎉!
- [dc2a2b4](https://github.com/posthog/posthog-python/commit/dc2a2b4e33659e7909786fa48c625d37dc4da94d) Streamed OpenAI, Anthropic and Gemini generations that raise mid-stream are now captured with `$ai_is_error` and `$ai_error` (and the error's status code as `$ai_http_status`) instead of being recorded as a successful 200. The error is still re-raised to the caller, matching what non-streaming calls already did. — Thanks @pcbeingused333 for your first contribution 🎉!

## 7.75.2 — 2026-10-22

### Patch changes

- [4697e6f](https://github.com/posthog/posthog-python/commit/4697e6fcc837d1de3508a8b53273f609b6d63415) Capture Chat Completions responses that contain custom tool calls instead of raising `AttributeError` from the wrapped `create()` call. — Thanks @mosafariuk!

## 7.75.1 — 2026-10-22

### Patch changes

- [e9056e3](https://github.com/posthog/posthog-python/commit/e9056e3051911b72aa1c8f9d39eb08fa4b0b65c4) Fix local feature flag string and regex operators to match an explicit null property as "null", like the flags service. This can change flag values or selected variants for explicitly null person or group properties. Missing properties still allow remote evaluation fallback. — Thanks @marandaneto!

## 7.75.0 — 2026-10-21

### Minor changes

- [5f01fe9](https://github.com/posthog/posthog-python/commit/5f01fe93b893944f9b04c9e0f0536df46810143f) Add an optional OpenTelemetry span processor for PostHog request IDs and enrich active Django request spans after request context is available. — Thanks @pauldambra!

### Patch changes

- [5ddb446](https://github.com/posthog/posthog-python/commit/5ddb4464a634a1dddf9b585cb9cf804c671a2edf) Add available PostHog request IDs to active Flask OpenTelemetry request spans. — Thanks @pauldambra!
- [5ddb446](https://github.com/posthog/posthog-python/commit/5ddb4464a634a1dddf9b585cb9cf804c671a2edf) Add propagated task context to active Celery OpenTelemetry spans. — Thanks @pauldambra!
- [5ddb446](https://github.com/posthog/posthog-python/commit/5ddb4464a634a1dddf9b585cb9cf804c671a2edf) Add active PostHog request IDs to existing OpenTelemetry spans in ASGI middleware. — Thanks @pauldambra!

## 7.74.0 — 2026-10-21

### Minor changes

- [b8879a7](https://github.com/posthog/posthog-python/commit/b8879a7550e1bc2728bb5d23d8ddb215ba3602a7) Manage AI observability datasets and items through `OfflineEvaluations.datasets` and `AsyncOfflineEvaluations.datasets`, including history, tags, and archive/restore operations. Pin a dataset snapshot for lazy, consistent reads and use `EvaluationItem.from_dataset_item()` to preserve case provenance across offline experiments and scorers. Item creates with a caller-supplied `client_item_id` support safe retries; updates use explicit version checks. — Thanks @Radu-Raicea!

## 7.73.3 — 2026-10-21

### Patch changes

- [57d1607](https://github.com/posthog/posthog-python/commit/57d160712e8d01750031c953bea093065d217128) Streamed Anthropic generations now take the input and cache token counts from the final `message_delta` usage, which is cumulative. With server tools such as web search, those counts grow past the `message_start` values, so streamed calls under-reported input tokens and cache writes. — Thanks @pcbeingused333 for your first contribution 🎉!
- [f70b3cc](https://github.com/posthog/posthog-python/commit/f70b3cc3f0c5054f35ffc974b50005431aea511d) Keep the `openai.Stream` API on sync OpenAI chat completions and Responses streams, so `with`, `close()` and attributes such as `.response` work as they do without PostHog. — Thanks @mosafariuk for your first contribution 🎉!

## 7.73.2 — 2026-10-20

### Patch changes

- [63b5dcc](https://github.com/posthog/posthog-python/commit/63b5dcca4ebaf3d42fee4cf6c9639e516dc2df4a) Fix local feature flag `gt`, `gte`, `lt`, and `lte` comparisons to compare numeric strings numerically rather than lexicographically. This can change which users match flags targeting numeric-string properties. Only complete, unpadded decimal strings and finite numbers are accepted: invalid properties no longer compare lexicographically, and invalid filter values allow remote evaluation fallback. — Thanks @dustinbyrne!

## 7.73.1 — 2026-10-20

### Patch changes

- [20dabaa](https://github.com/posthog/posthog-python/commit/20dabaa258b810bae3696bcb67b9679c18ef8f25) Accept rediss:// URLs in flag_fallback_cache_url so the flag fallback cache can use Redis over TLS. — Thanks @auraseb for your first contribution 🎉!

## 7.73.0 — 2026-10-19

### Minor changes

- [b086f65](https://github.com/posthog/posthog-python/commit/b086f65437c4904310279646da76321a80294056) Support tags in synchronous and asynchronous AI observability scorer creation, metadata updates, responses, and list filters. Add `get_tags()` and `set_tags()` to offline experiment handles for reading, replacing, and clearing experiment tags independently of uploads and completion. — Thanks @Radu-Raicea!

## 7.72.0 — 2026-10-19

### Minor changes

- [facd617](https://github.com/posthog/posthog-python/commit/facd617491a74d8c3c751f0a628661b3817b250d) MCP analytics no longer sends standalone `$identify` events, so insights, funnels, or cohorts built on MCP `$identify` stop receiving new data. The `identify` callback still sets `distinct_id`, `$set` and `$groups` on every event. — Thanks @gesh!

## 7.71.0 — 2026-10-16

### Minor changes

- [780cba9](https://github.com/posthog/posthog-python/commit/780cba9aeea0d990a65fafe88860905bb4941d81) Align ASGI, Flask, and Django tracing-header capture with peer SDKs. Add capture_tracing_headers and POSTHOG_MW_CAPTURE_TRACING_HEADERS, enabled by default once an integration is installed. Keep the trust-named options as deprecated aliases, honor explicit opt-outs, and prefer the capture-named option when both are configured. Share header sanitization and request-context attribution across integrations; explicit capture identity and session properties retain precedence. — Thanks @dustinbyrne!

### Patch changes

- [d0b6f71](https://github.com/posthog/posthog-python/commit/d0b6f7127f6d60a17d1c67724ad5eb50d12a7dd6) Clarify when to flush reusable clients versus shut down disposable clients, including timeout and delivery limitations. — Thanks @marandaneto!

## 7.70.2 — 2026-10-15

### Patch changes

- [fec41f2](https://github.com/posthog/posthog-python/commit/fec41f24cb497d37a8cd0dd53490b74c98554dfa) Mark cancelled async LLM calls as errors while preserving cancellation. — Thanks @marandaneto!

## 7.70.1 — 2026-10-15

### Patch changes

- [10d094e](https://github.com/posthog/posthog-python/commit/10d094e384efce1422ae1853951b7d2eaa0885ef) `Prompts.get()` now makes one request when several threads ask for the same prompt at once, instead of one request per thread. The other threads wait for that result. With `capture_errors=True`, a shared failure is reported once instead of once per thread. — Thanks @jurajmajerik!

## 7.70.0 — 2026-10-14

### Minor changes

- [6916499](https://github.com/posthog/posthog-python/commit/69164994c920bbaf445c3a2c20b9f558f6a5a473) `PostHogSpanProcessor` now adds the active PostHog context to the AI spans it exports: the distinct ID from `identify_context`, the session ID from `set_context_session` (sent as `$session_id`), and context tags as properties. Spans started inside `posthog.new_context()` reach PostHog under the right person, so one process can trace many users. Tags set by the request middleware (for example `email`, `$ip`, `$user_agent` and `$current_url`) now appear on AI events too. Attributes already on a span are kept, and other processors on the provider never see the context. Apps already using PostHog contexts (for example the Django, Flask or ASGI request middleware) will see their AI events attributed to the context's person after upgrading. — Thanks @carlos-marchal-ph!

## 7.69.0 — 2026-10-13

### Minor changes

- [3cc2d64](https://github.com/posthog/posthog-python/commit/3cc2d6468d22306897db285bf5fa291a94287e71) `client.metrics` now attaches a trace exemplar to each series it flushes. A sample recorded inside a sampled span (a PostHog `start_span` span, or the current OpenTelemetry span) stamps its data point with that span's trace ID, span ID, and value, so metric charts can link to a representative trace. One exemplar per series per flush window; the last sample wins. — Thanks @DanielVisca!

## 7.68.0 — 2026-10-12

### Minor changes

- [2f0d67d](https://github.com/posthog/posthog-python/commit/2f0d67d55b074ce29b650931bb63ffe498da80a4) Align ASGI, Flask, and Django request integration configuration. ASGI and Flask now default to inheriting the effective client's exception-autocapture setting, with explicit capture overrides and context-only operation. Flask and Django require opt-in to accept PostHog tracing identity/session headers. Django adds property-named settings and extraction methods while preserving legacy aliases and its historical capture default; setting POSTHOG_MW_CAPTURE_EXCEPTIONS to None enables client inheritance. Document client routing, request-filter semantics, and event enrichment independently of error tracking. — Thanks @hpouillot!

## 7.67.1 — 2026-10-12

### Patch changes

- [a3bd254](https://github.com/posthog/posthog-python/commit/a3bd254bb924322bbd48a2ee2c778fe761a7ee73) Set `$mcp_interface` to `mcp` on events from MCP servers. — Thanks @gesh!

## 7.67.0 — 2026-10-09

### Minor changes

- [9baf8a5](https://github.com/posthog/posthog-python/commit/9baf8a5a84545568952490ff9397f599e0d6c9b4) Add a Django REST Framework error-only exception handler that captures handled 5xx API exceptions while preserving DRF responses, leaves expected 4xx errors excluded by default, and consistently inherits Django middleware, client, request-filter, and exception-autocapture configuration. — Thanks @hpouillot!

## 7.66.0 — 2026-10-08

### Minor changes

- [127009d](https://github.com/posthog/posthog-python/commit/127009dc394af6638a3ea8a88bdb0dcae46db0c3) Add `resolve_original_tool` for low-level MCP servers. Fresh server instances can now remove PostHog-owned arguments before strict tool validation.
  
  Raw low-level servers also remove PostHog-owned arguments after `tools/list`. A tool-owned `context` remains tool data. — Thanks @gesh!
- [1c6a47a](https://github.com/posthog/posthog-python/commit/1c6a47ae235c127329c38db02cb6837a7f1c6434) Add framework-independent ASGI middleware for automatic request context and unhandled exception capture, supporting FastAPI, Starlette, Litestar, WebSockets, sync or async filters, additional request properties, and opt-in PostHog tracing headers without requiring a framework dependency. — Thanks @hpouillot!
- [292855d](https://github.com/posthog/posthog-python/commit/292855d1f267ad50e9c3b8341c9fbc839b36cf5c) Add a Flask integration that creates isolated request contexts, attaches safe request metadata and tracing identity, and automatically captures unhandled application exceptions without changing Flask's error behavior. — Thanks @hpouillot!

## 7.65.0 — 2026-10-08

### Minor changes

- [6d6cc3d](https://github.com/posthog/posthog-python/commit/6d6cc3dac989569f3c571308e4db9b9f6ecf7b36) Standardize exception capture metadata, including severity, capture source, typed integration metadata, mechanism semantics, bounded exception-group traversal, and deterministic cause linkage. Application overrides of reserved exception properties remain supported during a deprecation period, emit a warning, and will be removed in the next major version. — Thanks @hpouillot!

## 7.64.1 — 2026-10-06

### Patch changes

- [e3cfe17](https://github.com/posthog/posthog-python/commit/e3cfe17e748deb9f2aa4e2ca6325f82ff10cc73f) Mask `Bearer` and `Basic` credentials in exception code variables, including values held apart from their header name, such as in header lists and ASGI scopes. Also mask signed URLs that carry a `sig` query parameter. — Thanks @ablaszkiewicz!

## 7.64.0 — 2026-10-06

### Minor changes

- [6d83875](https://github.com/posthog/posthog-python/commit/6d8387506ca7eaa0465aadcf67a53b9f605eeca3) Add typed synchronous and asynchronous offline evaluation clients with reusable items, acknowledged bulk uploads, resumable identities, and explicit experiment completion. Manage scorers and immutable versions through the SDK, including boolean, numeric, and categorical polarity configuration. — Thanks @Radu-Raicea!

## 7.63.0 — 2026-10-05

### Minor changes

- [8ef0573](https://github.com/posthog/posthog-python/commit/8ef05738cedffb28dc3ce8886179a0ba9a267f5d) Record safe tool input field names on MCP tool-call events. Add server-owned input alias maps for automatic instrumentation and a public helper for custom dispatchers. The SDK records field names and alias use without reading argument values or changing tool calls. — Thanks @gesh!

## 7.62.1 — 2026-10-02

### Patch changes

- [053e734](https://github.com/posthog/posthog-python/commit/053e734d3028f969c9c7814051d8b3ecdc0549ff) Keep streamed Anthropic tool call arguments when the response also contains server tool blocks, such as web search. — Thanks @breken-ai!
- [c2470c0](https://github.com/posthog/posthog-python/commit/c2470c0c6ef3fcf10729e7422c2971af3d6f5ac7) Capture token usage and output for OpenAI Responses streams that end incomplete, such as when `max_output_tokens` is reached. — Thanks @breken-ai!

## 7.62.0 — 2026-10-01

### Minor changes

- [3eb3861](https://github.com/posthog/posthog-python/commit/3eb3861176d1c0e521ad42cd6fd1ac12f9164650) Add conversation and session correlation to custom `PostHogMCP` dispatchers, matching `@posthog/mcp`. `prepare_tool_list()` adds an optional `conversation_id` field to each compatible tool input schema and a compatible `_mcp_instructions` output field. `prepare_tool_call()` accepts a carried `session_id`. The new `prepare_tool_result()` delivers a minted handle without changing the original result. Tool and report capture methods accept `conversation_id`. Existing dispatchers must call `prepare_tool_result()` to deliver new handles. Set `PostHogMCP(enable_conversation_id=False)` to keep the previous behavior. — Thanks @gesh!

## 7.61.1 — 2026-09-30

### Patch changes

- [bcf9d34](https://github.com/posthog/posthog-python/commit/bcf9d3426d1c2a6dc1966338e0d5409906387875) `$mcp_tools_list` events no longer copy the tool descriptors into `$mcp_response`, which keeps only the response envelope such as `nextCursor`. The tool names stay in `$mcp_listed_tool_names`. — Thanks @lucasheriques!

## 7.61.0 — 2026-09-30

### Minor changes

- [299906b](https://github.com/posthog/posthog-python/commit/299906b8cb25e0e3063458ff42e93c116f300d5e) Add optional MCP server build metadata. Set `server_build` to record an immutable deployment identifier as `$mcp_server_build` on MCP events from automatic instrumentation, custom dispatchers, and custom events captured through `PostHogMCP`. — Thanks @gesh!

## 7.60.2 — 2026-09-29

### Patch changes

- [3f94e80](https://github.com/posthog/posthog-python/commit/3f94e809dcdb3543331130baa54e51306e2975e9) Code variable masking now searches strings of up to 2,048 characters for known credential formats, not only strings of up to 200 characters. A key inside a longer string, such as a SQL query that inlines an access key, is now redacted. Dict keys are now masked too. A key is replaced with a `$$_posthog_redacted_key_<n>_$$` placeholder when it matches a mask pattern but is not a plain field name, when it looks like a secret, when a non-string key holds a part that masking redacts or can't check, when its text can't be read, or when it is too long to scan. URL credentials are removed from string keys, and keys that end up with the same text keep separate entries. — Thanks @ablaszkiewicz!

## 7.60.1 — 2026-09-25

### Patch changes

- [b804ea1](https://github.com/posthog/posthog-python/commit/b804ea1ad23590f185abc9b555e6e196948a870e) Keep MCP conversation sessions consistent across user messages. — Thanks @gesh!

## 7.60.0 — 2026-09-23

### Minor changes

- [21dc4dc](https://github.com/posthog/posthog-python/commit/21dc4dcdbe0449ac55c07bd628b05836036731e7) Read a feature flag's evaluation runtime from the SDK: `get_feature_flag_evaluation_runtime(key)` returns the `FeatureFlagEvaluationRuntime` on a locally loaded flag definition, and `get_feature_flag_keys_by_evaluation_runtime(runtime)` lists the keys a given runtime can evaluate. The local-evaluation payload already carried the value, but only on the untyped `client.feature_flags` dicts, so a backend that serves flags to its own frontend had to call `/api/feature_flag/local_evaluation` itself to see it. — Thanks @posthog[bot]!

## 7.59.2 — 2026-09-23

### Patch changes

- [edd5997](https://github.com/posthog/posthog-python/commit/edd5997a71d3b61432d433711fe7b6c4bc1b27e8) Return None for malformed, empty, or whitespace-only serialized JSON feature flag payloads instead of returning the raw string or raising a JSONDecodeError. Legacy bulk getters (`get_all_flags_and_payloads`, `get_feature_flags_and_payloads`, and `get_feature_payloads`) validate payloads but preserve valid serialized JSON for compatibility with callers using `json.loads()`. Single-flag and `evaluate_flags()` snapshot payload getters continue returning decoded values, including JSON strings (such as `""`), false, and zero. Reject non-JSON constants such as NaN and Infinity and isolate decoder-limit failures so flag values and healthy sibling payloads remain available. — Thanks @marandaneto!

## 7.59.1 — 2026-09-23

### Patch changes

- [9c84daa](https://github.com/posthog/posthog-python/commit/9c84daafa5194fe3340b0169452e02adb8801da5) Honor `filters.holdout` during local feature flag evaluation. A user in an experiment holdout now receives the `holdout-<id>` variant instead of being bucketed into a regular variant, matching how the server evaluates the same flag. Holdout membership is resolved before release conditions, so a held-out user never reaches the flag's targeting. — Thanks @rubychilds for your first contribution 🎉!

## 7.59.0 — 2026-09-22

### Minor changes

- [e6e44b9](https://github.com/posthog/posthog-python/commit/e6e44b94fd7fec51c1cb56c470a0dea94e38544e) Read the release id from the `POSTHOG_RELEASE_ID` environment variable and send it as `$release_id` on every event. On `$exception` events, error tracking uses it to link the exception to its release by a direct id lookup. Create the release and get its id with `posthog-cli release resolve`. An explicit `$release_id` in the event properties or in `super_properties` wins over the environment variable. Minimal `$feature_flag_called` events keep their strict property allowlist and do not carry it. — Thanks @ablaszkiewicz!

### Patch changes

- [4399d08](https://github.com/posthog/posthog-python/commit/4399d08d4bbdf884ce28b559fd669aead2dbae36) Honor the definitions snapshot's `property_matching_version` during local feature flag evaluation, including person, group, cohort, and flag dependency conditions. Version 2 uses explicit boolean equality; missing/1 retains legacy truthiness. Preserve the selector through definition caches and invalidate evaluated results on version-only refreshes. Bind Client-managed Redis results to their definitions snapshot so invalidated entries cannot revive after a worker restart. Older entries without snapshot metadata become cache misses for these clients. — Thanks @marandaneto!

## 7.58.0 — 2026-09-18

### Minor changes

- [7abd976](https://github.com/posthog/posthog-python/commit/7abd976e27d2716903c0493987593a392c9d6135) Add distributed tracing (alpha): `start_span()` and `get_active_span()` record spans and export them to PostHog as OTLP, with no OpenTelemetry dependency, when the new `traces` client option is set. — Thanks @turnipdabeets!

## 7.57.0 — 2026-09-18

### Minor changes

- [f69e670](https://github.com/posthog/posthog-python/commit/f69e6709e38f4e4463fc30a523fe33c2d1837f6c) After a failed prompt refetch, the SDK now serves the stale cached prompt for a cooldown period (60 seconds by default) instead of retrying the network on every `prompts.get()` call. When the failure is a 429, the cooldown follows the `Retry-After` the server sends, capped at one hour. This keeps a rate-limited client from holding itself against the limit. Matches the behavior the JavaScript SDK already has. — Thanks @jurajmajerik!

## 7.56.0 — 2026-09-17

### Minor changes

- [8ee7ad1](https://github.com/posthog/posthog-python/commit/8ee7ad16b98427b6f3c3888668eba01f7525ba03) Enable MCP model capture and conversation correlation by default. Advertised tool schemas gain an `llm_model` argument (never enforced at dispatch) and eligible tool results gain a conversation handle; `MCPAnalyticsOptions(capture_model=False, enable_conversation_id=False)` restores the previous shape. Fresh low-level instances now read the self-reported model instead of staying silent.
  
  Standalone FastMCP on MCP SDK 1.x skips `llm_model` injection when application middleware can change tool listing or dispatch. Model metadata capture remains enabled; this prevents cold replicas from rejecting injected arguments and preserves replacement tools' own arguments. — Thanks @lucasheriques!

## 7.55.0 — 2026-09-17

### Minor changes

- [d0ecc9f](https://github.com/posthog/posthog-python/commit/d0ecc9f6edea206664af62d43c10ffb512d9fcd0) `prompts.get_all()` now works without a label. It fetches the latest version of every prompt in one request and warms the cache for plain `prompts.get(name)` calls. Previously the label was required, and passing `label=None` sent the literal string "None" as the label filter, returning an empty result. — Thanks @jurajmajerik!

## 7.54.2 — 2026-09-17

### Patch changes

- [79fcb12](https://github.com/posthog/posthog-python/commit/79fcb12a1a7a5e4d410672eb7428c2e91682101f) MCP virtual tools now use conversation IDs when `enable_conversation_id` is enabled. — Thanks @gesh!

## 7.54.1 — 2026-09-17

### Patch changes

- [ed02588](https://github.com/posthog/posthog-python/commit/ed02588998568ea317ff7ac60fe4dc15d7f1b74a) MCP analytics now adds its virtual tools (`get_more_tools`, `send_feedback`) to the first `tools/list` page only, rather than to every page and to the last page respectively.
  
  If one of your own tools already uses a virtual tool's name, PostHog warns and names the option that renames its own — `missing_capability_tool_name`, or `collect_feedback`'s `tool_name`. Warnings also reach the `posthog.mcp` logger, so you see them without setting the `logger` option. — Thanks @gesh!

## 7.54.0 — 2026-09-15

### Minor changes

- [f07d67c](https://github.com/posthog/posthog-python/commit/f07d67c1fb18066432864bc7bbe8f8869a7b114a) Add LangChain v1 agent middleware for AI observability. — Thanks @gouveags for your first contribution 🎉!

## 7.53.0 — 2026-09-11

### Minor changes

- [e9f6b67](https://github.com/posthog/posthog-python/commit/e9f6b67ff04d454123fd00c33fd3122cbcb4dace) The Gemini adapter now covers two surfaces of `genai.Client` it previously lacked. `Client.aio.models` reaches the tracked async models adapter, so `await client.aio.models.generate_content(...)` works without swapping the class out for `AsyncClient`, and `client.files` (plus `client.aio.files`, and `AsyncClient.files` for the async Files API) passes through to the provider, so multimodal flows that upload a file before referencing it in `contents` no longer fail. Every surface of one client shares a single provider client instead of opening its own. — Thanks @DanielTobi0!

## 7.52.1 — 2026-09-11

### Patch changes

- [9d965dd](https://github.com/posthog/posthog-python/commit/9d965ddf05de2127f0758542e2443afbadd240e2) Fix missing MCP analytics events with standalone FastMCP 4 while preserving tool arguments and compatibility with MCP SDK v1. — Thanks @lucasheriques!

## 7.52.0 — 2026-09-11

### Minor changes

- [c3d3c96](https://github.com/posthog/posthog-python/commit/c3d3c9616f1871ac5d09dd26859c090c91c0df01) Capture Gemini thought summaries as `thinking` content blocks. When a request enables `thinking_config.include_thoughts`, parts marked `thought=True` in responses, inputs, and streaming chunks are now formatted as `{"type": "thinking", "thinking": ...}` (matching the Anthropic thinking-block shape PostHog renders as reasoning) instead of plain text blocks. — Thanks @fivestarspicy!
- [8f5e8ef](https://github.com/posthog/posthog-python/commit/8f5e8eff190f0d95f728f3830a07b15d257a9c1b) Add an opt-in `collect_feedback` option to MCP analytics. It injects a `send_feedback` virtual tool and captures every call as a `$mcp_feedback` event, so agents can report a missing capability, a tool problem, or praise.
  The option supports a custom tool name and description, host-declared extra schema fields, and an `on_feedback` handler that routes reports to a real backend. `PostHogMCP` gains the same option plus `capture_feedback` for custom dispatchers. — Thanks @gesh!

## 7.51.2 — 2026-09-11

### Patch changes

- [56a4959](https://github.com/posthog/posthog-python/commit/56a495908772c9a68eac3c6f6f7b157513aa6d8f) `Prompts.get_all` now fails loudly in two cases it previously papered over: a server that ignores the label filter but happens to have some labels on latest versions no longer produces a silently incomplete result, and a malformed row in the list response now raises the invalid-response error instead of being skipped. A rejected batch also no longer leaves partially cached prompts. — Thanks @jurajmajerik!

## 7.51.1 — 2026-09-11

### Patch changes

- [1cc513f](https://github.com/posthog/posthog-python/commit/1cc513f7e45b9d0fe3d5a32e1c733210268ad33c) Follow async capture redirects without duplicating or incorrectly retaining a configured host path prefix. — Thanks @nickita-khylkouski!
- [dadd278](https://github.com/posthog/posthog-python/commit/dadd278b6dbf1dd5d4b4f023ffe62aab9bcf8c18) Clean up queue and flush waiters when the async capture consumer is cancelled. — Thanks @nickita-khylkouski!

## 7.51.0 — 2026-09-10

### Minor changes

- [97ea5fd](https://github.com/posthog/posthog-python/commit/97ea5fd0d22a0fd693c43f7da3db01a9a9aafdf4) Capture MCP resource discovery and reads from instrumented servers. URL credential redaction (userinfo, credential-named query and fragment parameters) now applies to every captured string, including existing `$mcp_tool_call` parameters, responses and error messages, so URLs in existing tool-call data will show `%5Bredacted%5D` values after upgrading. — Thanks @lucasheriques!

## 7.50.0 — 2026-09-10

### Minor changes

- [7db5105](https://github.com/posthog/posthog-python/commit/7db51053d3c4006cf21dd118d3947c6b9e77322c) `Prompts.get_all(label="production")` fetches every prompt that carries a label in one request and stores them in the prompt cache, so later `get(name, label=...)` calls are cache hits. Apps with many prompts no longer need one request per prompt per cache cycle. Against a PostHog server that does not support labels on the prompt list endpoint yet, the call fails with a clear error instead of caching wrong versions. — Thanks @jurajmajerik!

## 7.49.0 — 2026-09-10

### Minor changes

- [e85647b](https://github.com/posthog/posthog-python/commit/e85647b351192c93a58f7687b2f42e51d04e5f17) OpenAI and LangChain generations now also emit the served service tier as the explicit `$ai_service_tier` event property, next to the copy inside `$ai_model_parameters`. Cost processing prices tiered calls only from the explicit property, whose writers assert response-derived values. — Thanks @bernatixer!

## 7.48.0 — 2026-09-09

### Minor changes

- [b8f8253](https://github.com/posthog/posthog-python/commit/b8f8253a1111488a52bd9de402f22306cc02cfaf) Capture MCP model identifiers from client metadata or an SDK-owned self-report field.
  Model capture remains opt-in and preserves application-owned fields across repeated tool listings.
  
  MCP context and conversation-ID injection now preserve `additionalProperties: false` in tool schemas, including when model capture is disabled. Servers that validate these schemas now reject undeclared arguments that earlier SDK versions allowed. Declared analytics fields remain valid. — Thanks @lucasheriques!

## 7.47.3 — 2026-09-08

### Patch changes

- [09a8c4e](https://github.com/posthog/posthog-python/commit/09a8c4e1d94cd6bc48813815551aec17dddade0e) Only terminal Responses API statuses become `$ai_stop_reason`: a queued or in-progress background run no longer records a lifecycle state as its stop reason, and an incomplete run is named by what cut it short (`incomplete_details.reason`, e.g. `max_output_tokens`). Streaming runs that end incomplete or failed now carry a stop reason too, and the LangChain callback reads stop reasons from `response_metadata` as well, covering Responses API and Anthropic runs that previously recorded none. — Thanks @bernatixer!

## 7.47.2 — 2026-09-08

### Patch changes

- [80c541d](https://github.com/posthog/posthog-python/commit/80c541d17eff6f08a35c11e217aa6a9b625f18e7) Honor HTTP-date Retry-After headers in asynchronous requests while preserving the existing retry backoff and delay cap. — Thanks @Bortlesboat!

## 7.47.1 — 2026-09-07

### Patch changes

- [db8ecb8](https://github.com/posthog/posthog-python/commit/db8ecb8b8f790ea96bc8e08c209ad45641ec0365) Report the Python package version in MCP event metadata and request headers so SDK Health can assess the installed package. — Thanks @marandaneto!

## 7.47.0 — 2026-09-04

### Minor changes

- [d4a8f0a](https://github.com/posthog/posthog-python/commit/d4a8f0ad57ed4efc6c77fe6f4416c0d1dd006879) OpenAI generations now record the service tier the provider served (`service_tier` inside `$ai_model_parameters`), on non-streaming, streaming, and LangChain capture paths. LLM analytics uses it to price flex and priority calls at their real rates instead of standard; a requested tier can be refused, so the value always comes from the response. — Thanks @bernatixer!

## 7.46.0 — 2026-09-04

### Minor changes

- [4ab555d](https://github.com/posthog/posthog-python/commit/4ab555dfc2be55ada15e04d13275927053295d2f) Label MCP events and requests as `posthog-python-mcp`, and AI events as `posthog-ai` — Thanks @marandaneto!

## 7.45.4 — 2026-09-04

### Patch changes

- [86ad9e7](https://github.com/posthog/posthog-python/commit/86ad9e76c8f7168f5c05b1011828e536b2cdb621) Streaming generations interrupted before the provider reported any usage no longer send zero `$ai_cache_read_input_tokens`, `$ai_cache_creation_input_tokens`, or `$ai_reasoning_tokens`. A fabricated 0 reads as a report of nothing, so cost processing priced an unknown generation as a known $0.00 instead of leaving it unknown. Streams whose usage was reported keep the historical zero defaults. — Thanks @bernatixer!

## 7.45.3 — 2026-09-01

### Patch changes

- [caf9030](https://github.com/posthog/posthog-python/commit/caf9030b465d39ce94c1ecee59f8f08f838e9e1f) MCP tool failures now report the exception the tool actually raised on `$mcp_error_message` and `$mcp_error_type`, stepping past the SDK's dispatch `ToolError` wrapper. mcp 2.1 masks the original message out of that wrapper, which left the failures view with only `Error executing tool <name>`. The `$exception` sibling still carries the full chain. — Thanks @bernatixer!

## 7.45.2 — 2026-09-01

### Patch changes

- [9444ec5](https://github.com/posthog/posthog-python/commit/9444ec5618bb7414adf5787252ff36697b6d456b) Omit `$ai_input_tokens` and `$ai_output_tokens` when the provider never reported usage, instead of sending `0`, so an interrupted stream no longer looks like a free call. A zero reported by the provider is still sent, and zero keeps meaning a real report of nothing. Covers the OpenAI, Anthropic, Gemini, LangChain, OpenAI Agents and Claude Agent SDK integrations. — Thanks @bernatixer!

## 7.45.1 — 2026-08-31

### Patch changes

- [131cc1a](https://github.com/posthog/posthog-python/commit/131cc1a9b8f836f62495abaa394a1f302f8e5287) Match local feature flag string operators using the flags service's boolean coercion, JSON stringification, and casing rules. — Thanks @marandaneto!

## 7.45.0 — 2026-08-31

### Minor changes

- [f50f333](https://github.com/posthog/posthog-python/commit/f50f33396f42af49217f6604c90f85b1a1fe73dd) Add non-blocking feature flag evaluation and remote config APIs to AsyncPosthog — Thanks @marandaneto!
- [f50f333](https://github.com/posthog/posthog-python/commit/f50f33396f42af49217f6604c90f85b1a1fe73dd) Add an asyncio-native client for buffered and immediate event capture — Thanks @marandaneto!

## 7.44.2 — 2026-08-27

### Patch changes

- [fc7e043](https://github.com/posthog/posthog-python/commit/fc7e0432bbee915c834c2779310ab1232ffe6302) Honor `default_cache_ttl_seconds=0` in AI prompts so callers can disable default prompt caching. — Thanks @ckarnell for your first contribution 🎉!

## 7.44.1 — 2026-08-26

### Patch changes

- [0e70f0c](https://github.com/posthog/posthog-python/commit/0e70f0caf37f3aaa31ecbc7779843b98abfef2ba) Align local `is_set` and `is_not_set` evaluation with partial property context. — Thanks @marandaneto!

## 7.44.0 — 2026-08-25

### Minor changes

- [9a1d137](https://github.com/posthog/posthog-python/commit/9a1d1378388ac69eb439ac1381eeecc440beea1f) Add an opt-in `capture_trace_context` client option. When enabled, and a valid OpenTelemetry span is active at capture time, its trace and span IDs are attached to events captured with `capture()` and `capture_ai()` as `$trace_id` and `$span_id`, so they can be correlated with backend traces. Disabled by default, and explicit `$trace_id`/`$span_id` properties take precedence. — Thanks @DanielVisca!

## 7.43.1 — 2026-08-25

### Patch changes

- [8046114](https://github.com/posthog/posthog-python/commit/804611456f79d77ffcb5af1e9099a0a67056a373) Return an empty feature flag snapshot without evaluation when feature flag keys are explicitly empty. — Thanks @marandaneto!

## 7.43.0 — 2026-08-24

### Minor changes

- [35220f3](https://github.com/posthog/posthog-python/commit/35220f3b11c070d3b85fbbd9d73b7a2c2bec060c) Fall back to remote evaluation when a requested flag is missing from local definitions. This changes the previous behavior where the key was omitted without a request. — Thanks @marandaneto!

## 7.42.1 — 2026-08-23

### Patch changes

- [c55c9b2](https://github.com/posthog/posthog-python/commit/c55c9b22ffb6ae2db2c4a1e30813d2f89b50e297) MCP analytics now surfaces the previously-silent case where the stateless session mint middleware (`PostHogMcpStatelessSessionMiddleware`) never attached — the trap where an ASGI app is built or mounted before `instrument()` runs, so autowiring can't retrofit it and every session falls back to a fragmented per-process id. `instrument()` warns when `streamable_http_app()` was already called before it ran, and a one-time warning fires the first time a tool call arrives over streamable HTTP and the session still has to come from process memory. Both go to the `posthog.mcp` standard-library logger as well as the `MCPAnalyticsOptions(logger=...)` sink, so they are visible without opting in — silence them with `logging.getLogger("posthog.mcp").setLevel(logging.ERROR)`. Neither fires for stdio, a correctly-wired server, a conversation-anchored session, or the SSE transport (which the mint cannot fix). Documented in the new `posthog/mcp/README.md`. — Thanks @posthog[bot]!

## 7.42.0 — 2026-08-21

### Minor changes

- [f483bab](https://github.com/posthog/posthog-python/commit/f483bab632a7970660d59aef58afa5bbfb576072) feat(mcp): capture `$mcp_client_user_agent` and `$mcp_vendor_client` so MCP usage can be attributed to a product surface. `clientInfo.name` only says which client *library* is calling — Anthropic reports `claude-code` from the CLI, the Agent SDK, the VS Code extension and the desktop app alike — so `$mcp_client_name` collapses every surface into one bucket and the harness breakdown reads 100% "Other" for Python-backed servers. The distinguishing detail lives in the User-Agent parenthetical (`claude-code/2.1.0 (cli)` vs `(sdk-ts)`) and in vendor headers like `x-anthropic-client`. Both are captured raw and classified at query time, so labels can improve without an SDK release. HTTP transports only: stdio and in-memory servers carry no headers and their events are unchanged. Custom dispatchers pass their own via new `client_user_agent` / `vendor_client` arguments on every `PostHogMCP.capture_*` method. Parity with `@posthog/mcp`. — Thanks @gesh!

## 7.41.0 — 2026-08-21

### Minor changes

- [2863909](https://github.com/posthog/posthog-python/commit/28639097d8a11a32863b6d4bd32a153c8c4567ae) feat(mcp): emit `$mcp_error_message` and `$mcp_error_type` on failed MCP events. The reason a tool call failed previously lived only on the sibling `$exception` event, so PostHog's failures view — which reads the scalars off the primary event — showed empty error rows for every Python-backed MCP server, and switching off `enable_exception_autocapture` removed the reason entirely. Both values are read from the same `$exception_list` the sibling carries, so the two surfaces can never disagree, and the message inherits the existing 2048-character cap. `PostHogMCP.capture_tool_call()` and `capture_tools_list()` take a new optional `error_type` for custom dispatchers that want a coarse category (`"validation"`, `"timeout"`) instead of the thrown class name. Exception messages are also redacted before they leave — previously nothing sanitized the error payload, so the `$exception` sibling had been shipping them raw. Credential-looking words go through the SDK's own detector (entropy, known key formats, PEM markers), per word, so a message like `auth failed for sk-...` keeps its diagnostic text and loses only the key. Parity with `@posthog/mcp`, which sanitizes exception values the same way. — Thanks @gesh!

## 7.40.0 — 2026-08-21

### Minor changes

- [b0ab12c](https://github.com/posthog/posthog-python/commit/b0ab12c93fa72098d8e9989dfb30de58671b88ed) feat(mcp): support MCP Python SDK v2 and bring `posthog.mcp` to parity with the TypeScript SDK (`@posthog/mcp`). **Most of this reaches SDK 1.x servers too** — the parity work is not v2-only.
  
  **MCP SDK v2 / spec 2026-07-28.** `instrument()` now wraps `mcp.server.mcpserver.MCPServer` (the renamed FastMCP) and the v2 low-level `Server` (constructor-injected handlers, string-keyed registry, late `add_request_handler` registrations included), capturing tool calls, tools/list, errors, intent, client identity, and `$mcp_protocol_version` on both protocol eras — the legacy handshake and the stateless 2026-07-28 envelope, decided per request. Previously `instrument()` raised `ImportError` on `mcp>=2` and took the host application down with it; it now degrades to a logged no-op on any unsupported or unrecognized SDK.
  
  **Cross-SDK parity (SDK 1.x and 2.x alike).** Conversation-anchored sessions land as the cross-pod correlation the stateless era needs: with `enable_conversation_id`, `$session_id` derives deterministically from the agent-echoed `conversation_id` (new export `derive_session_id_from_conversation`, byte-compatible with `@posthog/mcp`). Only a handle the SDK could have minted (a uuidv7) anchors a session, so two callers inventing the same id can no longer be merged. The handle is delivered over both channels a tool result has — a `content` text block carrying it as plain JSON data on the minting response (an imperative server sentence inside a tool result is prompt-injection-shaped, and a client that strips it silently breaks the feature), and an `_mcp_instructions` key declared on the tool's output schema and mirrored into `structuredContent` on every response. That second channel is what makes the feature work at all for tools with structured output: clients that read `structuredContent` never render `content`, so the agent had no handle to echo (0% echo rate measured against Claude Code before the mirror). The prompt-back now rides errored results too, so a failure on a conversation's first call doesn't split the retry into a new session. The session is resolved only once the handle's fate is known, so the call that mints a handle joins the same session as the calls that echo it — while a handle that could not be delivered anchors nothing, rather than stranding events in a conversation nobody holds. Host callbacks (`identify`, `intent_fallback`, `event_properties`) receive the SDK's own per-request context as `extra["ctx"]` identically on both majors, with a new exported `get_request_headers(extra)` to read HTTP headers off it — the underlying shape differs per major, and a hand-rolled read that works on one silently returns nothing on the other, sending every event out anonymous.
  
  **Fixes affecting existing SDK 1.x users.** Analytics could break a tool call in three ways, each now fixed and regression-tested: the SDK's tool cache is rebuilt from an internal listing pass we skipped injecting on, so after any call to an unlisted tool name a strict schema rejected either the analytics parameters we advertise (`Input validation error`) or the conversation key we write (`Output validation error`); the conversation handle was written into the caller's result object in place, so a tool returning a shared or cached result served one conversation's handle to every later caller; and on jlowin's FastMCP the advertised schema marked `context` required while the adapter strips it before validation, failing every call under `strict_input_validation=True`. Two behavioural changes come with the parity work: an invented (non-uuidv7) `conversation_id` echo is replaced with a fresh handle rather than trusted, and minted prompt-backs are now appended to errored results. — Thanks @gesh!

## 7.39.2 — 2026-08-20

### Patch changes

- [1adf542](https://github.com/posthog/posthog-python/commit/1adf542b84000fd296c2da05fe43e548bd146d1b) Drop events when before_send callbacks raise exceptions — Thanks @marandaneto!

## 7.39.1 — 2026-08-14

### Patch changes

- [6fc55b6](https://github.com/posthog/posthog-python/commit/6fc55b6b75b208ef7910b2dcb8a62fcdeda61b46) Normalize SDK event timestamps to UTC, including datetime values and parseable ISO timestamp strings, and correct UTC serialization for exception frame timestamps — Thanks @marandaneto!

## 7.39.0 — 2026-08-13

### Minor changes

- [178ef43](https://github.com/posthog/posthog-python/commit/178ef43f8311aee8fd068e1f64d6d1cdd5832281) Public beta `capture_ai`: AI events on the dedicated AI endpoint with the event UUID returned; new `enable_full_ai_capture` flag (old private flags kept as deprecated aliases). — Thanks @carlos-marchal-ph!

## 7.38.6 — 2026-08-12

### Patch changes

- [9beed86](https://github.com/posthog/posthog-python/commit/9beed863426e50a4da1e95b4df645849b96960d5) fix: preserve event delivery when gevent monkey-patches `queue.Queue`, including in preloaded gunicorn workers — Thanks @marandaneto!

## 7.38.5 — 2026-08-12

### Patch changes

- [9c4fd84](https://github.com/posthog/posthog-python/commit/9c4fd8401d054137e646b93c91266e6bafa672f7) Fix async OpenAI streaming captures to include token usage and other generation properties emitted by synchronous streams. — Thanks @ckarnell for your first contribution 🎉!

## 7.38.4 — 2026-08-10

### Patch changes

- [f38790c](https://github.com/posthog/posthog-python/commit/f38790c867f7a504babaa22711d80f92cf9e212b) Fix local evaluation for negated, missing, and malformed cohort definitions — Thanks @marandaneto!

## 7.38.3 — 2026-08-07

### Patch changes

- [bd5cff4](https://github.com/posthog/posthog-python/commit/bd5cff4b557cfa9be092158c7c020744834ac3e3) fix: declare Gemini's cache accounting model on generations with cache reads, so ingestion prices cached tokens from `$ai_cache_reporting_exclusive` instead of inferring it from the token counts. — Thanks @fivestarspicy!

## 7.38.2 — 2026-08-07

### Patch changes

- [100f993](https://github.com/posthog/posthog-python/commit/100f993aba0ab740e55494d3683c3bede0510863) `group_identify()` now validates the group identity before enqueuing. Previously `group_identify("company", None)` (or an empty-string `group_type` / `group_key`) sent a `$groupidentify` event with a null/empty `$group_type` or `$group_key`, which cannot address a group profile and just adds an unusable event to the project. Missing values are now dropped with a warning instead, matching the sdk-specs `group-identify` contract. Valid values, including non-string group keys, are passed through unchanged. — Thanks @posthog[bot]!

## 7.38.1 — 2026-08-06

### Patch changes

- [55370ee](https://github.com/posthog/posthog-python/commit/55370ee0b0160513baf79b56d3475449d33f6c66) fix: prevent client lifecycle deadlocks when error callbacks, concurrent `join()`/`shutdown()` calls, or forked sync-mode clients interact with queue and worker teardown. — Thanks @marandaneto!

## 7.38.0 — 2026-08-05

### Minor changes

- [77821ce](https://github.com/posthog/posthog-python/commit/77821ce5c106f489bac5afedccebb40ecd033e0b) feat: `FeatureFlagEvaluations.is_enabled()` accepts a `default_value` returned when the flag has no value in the evaluation — the key was not part of the evaluated set, or the evaluation came back empty (failed `/flags` request, quota limit, no resolvable `distinct_id`). A flag that has a value still wins, so a disabled flag returns `False` even with `default_value=True`. The default is `False`, so existing calls behave exactly as before. — Thanks @posthog[bot]!

### Patch changes

- [7b6a8d8](https://github.com/posthog/posthog-python/commit/7b6a8d8e73db82b08c3e4e4a21ee99b488801037) `evaluate_flags()` now JSON-decodes payloads for locally-evaluated flags, the same way it already did for flags resolved remotely. Previously `get_flag_payload()` returned a parsed value (`{"copy": "new"}`) when the flag came back from `/flags` but the raw JSON string (`'{"copy": "new"}'`) when the poller evaluated it locally, so the payload's type depended on where the flag happened to resolve. The `$feature_flag_payload` property on `$feature_flag_called` events is decoded for locally-evaluated flags too. Payload strings that aren't valid JSON are still passed through unchanged. — Thanks @posthog[bot]!
- [92625cf](https://github.com/posthog/posthog-python/commit/92625cfb766e31f24e70ec93d4b63d922bb6ebf3) The `$feature_flag_called` dedupe tracker now evicts its oldest entry when it reaches capacity instead of clearing every entry. Previously, each time a client accumulated 50,000 distinct IDs the whole tracker was wiped, so the next flag read for every previously seen distinct ID re-emitted a `$feature_flag_called` event it had already deduped. — Thanks @posthog[bot]!

## 7.37.6 — 2026-08-05

### Patch changes

- [c5f4e8f](https://github.com/posthog/posthog-python/commit/c5f4e8f034a5648f663bffa6cbde2a5d0786309b) Normalize Gemini tool calls and tool responses in captured input so they render in traces and reach evaluations — Thanks @marco-g-pm!

## 7.37.5 — 2026-08-05

### Patch changes

- [ae26014](https://github.com/posthog/posthog-python/commit/ae260147a1300ad806152df9b48015d07f96d09f) fix: `flush()` no longer waits out `flush_interval` before delivering a partial batch. A consumer holding fewer than `flush_at` events now sends them as soon as `flush()` (or `shutdown()`) asks it to, instead of blocking the caller for the rest of the batching window — which previously made `flush()` deliver nothing at all when `flush_interval` was longer than the flush timeout. Timer-based batching without an explicit flush is unchanged. — Thanks @posthog[bot]!

## 7.37.4 — 2026-08-05

### Patch changes

- [6397d78](https://github.com/posthog/posthog-python/commit/6397d7805588bc17856f8612d6f2076deb93d64c) `alias()` now validates both identities before enqueuing. Previously `alias(None, "user-123")` (or an empty-string `previous_id`) sent a `$create_alias` event with a null/empty `distinct_id`, which cannot link anything and just adds an unusable event to the project. Missing identities are now dropped with a warning instead, matching the sdk-specs `alias` contract. The drop that already happened when no alias target could be resolved now logs a warning too, and a non-string `previous_id` such as `0` is stringified consistently in both `distinct_id` and `properties.distinct_id`. — Thanks @posthog[bot]!

## 7.37.3 — 2026-08-04

### Patch changes

- [5ed7d0d](https://github.com/posthog/posthog-python/commit/5ed7d0d12fb2b18eb341c407e109f51ff31b75e4) Prevent stale feature flag definition publication — Thanks @marandaneto!

## 7.37.2 — 2026-08-04

### Patch changes

- [b16ec74](https://github.com/posthog/posthog-python/commit/b16ec7450d9c5edcce576ab0c73ce318ac0afeec) Isolate MCP pending capture tasks by owner and loop — Thanks @marandaneto!

## 7.37.1 — 2026-08-04

### Patch changes

- [38a09b8](https://github.com/posthog/posthog-python/commit/38a09b8d39646ac03505b54ce7e4fe735901ac82) Preserve typed feature flag results in Redis fallback — Thanks @marandaneto!
- [25b9d28](https://github.com/posthog/posthog-python/commit/25b9d287b0226b4252a9846eaf4404156c6c268c) Preserve Anthropic messages.stream compatibility — Thanks @marandaneto!
- [f70602b](https://github.com/posthog/posthog-python/commit/f70602b9060451ac5ecd7389e0ea913d20c353c0) Honor false feature flag payload overrides — Thanks @marandaneto!
- [b094725](https://github.com/posthog/posthog-python/commit/b094725a5eaee9ae3681dccdd0e682f47fc853f6) Use device IDs during local feature flag evaluation — Thanks @marandaneto!

## 7.37.0 — 2026-08-03

### Minor changes

- [c5d01c9](https://github.com/posthog/posthog-python/commit/c5d01c9b0cdec50d2ffb6ee363db49e4831ede72) Support the `starts_with`, `not_starts_with`, `ends_with`, and `not_ends_with` property filter operators in feature flag local evaluation. Matching is case-insensitive and mirrors `icontains`, so flags using these operators no longer fall back to remote evaluation. — Thanks @haacked!

## 7.36.0 — 2026-08-03

### Minor changes

- [f805e5b](https://github.com/posthog/posthog-python/commit/f805e5b3d7046ee996017f7d913b54937ede49f2) `posthog.ai.openai.OpenAI` / `AsyncOpenAI` now accept a per-call `posthog_provider_override` argument. The wrapper is commonly pointed at OpenAI-compatible endpoints (DeepSeek, Groq, Mistral, Together, Fireworks, xAI, Perplexity, Ollama, Cerebras, and various gateways) via a custom `base_url`, but always reported `$ai_provider: "openai"`, which breaks PostHog's cost attribution for those calls. Passing `posthog_provider_override="deepseek"` (for example) sets `$ai_provider` on the emitted event without changing how the OpenAI-shaped response is parsed. Omitting it leaves `$ai_provider` as `"openai"`, exactly as before. Covers chat completions, the Responses API, `.parse()`, and embeddings, across sync, async, and streaming calls. — Thanks @marco-g-pm!

## 7.35.5 — 2026-08-03

### Patch changes

- [340eb2a](https://github.com/posthog/posthog-python/commit/340eb2adb49bd4449253db9e2161363cfe1bee72) Reset PostHog context after fork. Forked children no longer retain the parent process's active lexical context; they start without inherited context and can establish a new child-local context. — Thanks @marandaneto!
- [c95c9f9](https://github.com/posthog/posthog-python/commit/c95c9f91228c1bbd0bebbedb62e236c66d105d11) Make client shutdown an atomic terminal boundary — Thanks @marandaneto!
- [c2b0972](https://github.com/posthog/posthog-python/commit/c2b09723ecf824060a8e1a08ecdd0e3a227a3aee) Respect Celery task filters for exception capture — Thanks @marandaneto!

## 7.35.4 — 2026-07-31

### Patch changes

- [60a3e9c](https://github.com/posthog/posthog-python/commit/60a3e9ce987c1eeda64b9905e5bdf9124a670c8f) Reset the client registry lock after fork — Thanks @marandaneto!

## 7.35.3 — 2026-07-31

### Patch changes

- [0b353a7](https://github.com/posthog/posthog-python/commit/0b353a70c5cfedb04481354bc45445583f602157) Keep consumers alive after malformed before_send results — Thanks @marandaneto!
- [3658ed1](https://github.com/posthog/posthog-python/commit/3658ed1a679315ebebb4ce35319f981fb21909c1) Cap capture v0 Retry-After delays — Thanks @marandaneto!
- [1b30afa](https://github.com/posthog/posthog-python/commit/1b30afa1b400d137adb30628a015f18021571d7b) Reject negative capture retry counts — Thanks @marandaneto!

## 7.35.2 — 2026-07-31

### Patch changes

- [aa00432](https://github.com/posthog/posthog-python/commit/aa00432e97fb5e270ac0ae4917b763a095c1496c) Restore exception hooks safely — Thanks @marandaneto!

## 7.35.1 — 2026-07-31

### Patch changes

- [bfec2b1](https://github.com/posthog/posthog-python/commit/bfec2b16cd80ce0588d95beee1e24eb757defc35) Reset MCP background capture state after fork — Thanks @marandaneto!

## 7.35.0 — 2026-07-30

### Minor changes

- [4bf123e](https://github.com/posthog/posthog-python/commit/4bf123e08f838280f70d0c6fef9c76057a531b15) The OpenAI Agents SDK `group_id` now also maps to `$ai_session_id` on `$ai_trace` and span events, so grouped runs show up as sessions in PostHog AI observability. `$ai_group_id` is still emitted alongside it. — Thanks @marco-g-pm for your first contribution 🎉!

## 7.34.0 — 2026-07-30

### Minor changes

- [3c9aa59](https://github.com/posthog/posthog-python/commit/3c9aa59d1f2059e04bb802e93173cb7372dbbd0e) feat(ai): `Prompts.get(..., with_metadata=True)` results now include `config`, the JSON object of model parameters or agent configuration stored with the prompt version in PostHog prompt management (`None` when the version has none). Config is carried through the client-side cache and the stale-cache fallback. The hardcoded `fallback` string has no config, so use defensive access like `(result.config or {}).get("temperature", 0)`. — Thanks @jurajmajerik!

## 7.33.0 — 2026-07-29

### Minor changes

- [170f4e2](https://github.com/posthog/posthog-python/commit/170f4e276fbfc71468cbc2ffcea45eb63637ca8b) feat(mcp): emit `$mcp_protocol_version` on MCP analytics events — the MCP spec version, recovered from the session token across stateless pods (parity with the TypeScript SDK). `PostHogMCP` capture methods gain a `protocol_version` argument. — Thanks @gesh for your first contribution 🎉!

## 7.32.0 — 2026-07-28

### Minor changes

- [cdc0825](https://github.com/posthog/posthog-python/commit/cdc08251ccf36f7630a91494b16241d0b4803332) Preserve Anthropic cache-write TTL breakdowns across Python SDK AI integrations. — Thanks @gouveags!

## 7.31.1 — 2026-07-28

### Patch changes

- [13de879](https://github.com/posthog/posthog-python/commit/13de87992eb5c42b1b400e285e29f9e294349745) Fix module-level settings propagation to the default client — Thanks @marandaneto!

## 7.31.0 — 2026-07-27

### Minor changes

- [5535ecd](https://github.com/posthog/posthog-python/commit/5535ecd4fa9cb739347baae869490fc18b6505c4) fix(errors): emit `$exception_list` in canonical order — index `0` is the caught/outermost exception, causes follow in unwrap order, and the root cause is last (previously the list was reversed with the root cause first). This aligns posthog-python with the cross-SDK exception ordering spec. Frame order within each stacktrace is unchanged. — Thanks @cat-ph!

## 7.30.1 — 2026-07-27

### Patch changes

- [4c8a85a](https://github.com/posthog/posthog-python/commit/4c8a85a75e1f5473133dc93a99e0ec6dac80d3f6) AI capture now records multimodal and structured content (thinking blocks, tool calls, media, and Responses API output items) faithfully across all providers and streaming paths, and redacts base64 media structurally without leaking raw bytes or over-redacting legitimate values. — Thanks @carlos-marchal-ph!

## 7.30.0 — 2026-07-27

### Minor changes

- [37aafd3](https://github.com/posthog/posthog-python/commit/37aafd3154e94450ffb3afa589f3d96472d3b5bc) feat(mcp): stateless and multi-pod server support — carry `$session_id` and the client identity (harness) across pods via a self-encoded `Mcp-Session-Id` token minted at `initialize` and replayed on every request. Auto-wired on the `instrument()` FastMCP path (`stateless_http=True`); custom `PostHogMCP` dispatchers add `PostHogMcpStatelessSessionMiddleware` and read `get_mcp_session()`. — Thanks @gesh!

## 7.29.0 — 2026-07-23

### Minor changes

- [f9a163c](https://github.com/posthog/posthog-python/commit/f9a163c2c8793798eb696ffa38231e0c7a5a892d) Refactored capture internals to support multiple delivery lanes per client. Added an internal test lane for heavy AI events.
  
  Events captured after `shutdown()` are now dropped with a warning instead of being silently queued with no consumer to deliver them. — Thanks @carlos-marchal-ph!

## 7.28.0 — 2026-07-21

### Minor changes

- [2d7f8cc](https://github.com/posthog/posthog-python/commit/2d7f8cc1e2443794d4c375003fcd22136509b430) The `client.metrics` config can now be set through module-level settings: assign `posthog.metrics = {"service_name": ..., ...}` alongside `posthog.api_key` and the dict is applied when `setup()` builds the global client. Previously module-configured apps had no way to pass the metrics config, so every series recorded through the global client shipped `service.name='unknown_service'`. Late assignment (e.g. a Django `ready()` hook running after an early `setup()`) still applies on the next `setup()` call, as long as the metrics API hasn't been used yet. — Thanks @DanielVisca!

### Patch changes

- [6766309](https://github.com/posthog/posthog-python/commit/67663099b27da7d1ae800d4129da2908f034daa6) Harden the alpha `posthog.metrics` client based on review follow-ups.
  
  - Metric attributes are now deep-snapshotted at capture time, so mutating a nested list/dict value after `count()`/`gauge()`/`histogram()` can no longer rewrite an already-recorded series' attributes on the wire.
  - Failed metric flushes now retry with exponential backoff (first retry at the base interval, then doubling per consecutive failure, capped at 64x the flush interval — the shared JS logs ramp) instead of the fixed cadence, and the buffered window is dropped loudly after 8 consecutive failed flushes — previously documented as 3 but effectively 4.
  - Invalid `metrics` client config (non-dict config or `resource_attributes`, non-numeric `flush_interval`, non-integer `max_series_per_flush`, non-callable `before_send`) now degrades to defaults with a warning instead of raising from the first `client.metrics.count()` call, matching the client's no-throw contract. — Thanks @DanielVisca!

## 7.27.1 — 2026-07-21

### Patch changes

- [ca5e883](https://github.com/posthog/posthog-python/commit/ca5e883d61384c9087bb7b9331072e8c098ce6bb) Clarify the queue-full warning to say the event is being dropped, instead of only reporting that the queue is full. — Thanks @emmayusufu for your first contribution 🎉!

## 7.27.0 — 2026-07-18

### Minor changes

- [5ef2c23](https://github.com/posthog/posthog-python/commit/5ef2c239879424717b4da8237e918c4bc9f9fcc1) `$feature_flag_called` events are now minimized for non-experiment flags when the server enables it. When the `/flags` v2 response (`minimalFlagCalledEvents`) or the local-evaluation payload (`minimal_flag_called_events`) reports the gate as enabled and the evaluated flag has no linked experiment (`has_experiment` is `false`), the event's properties are reduced to a strict allowlist (`$feature_flag`, `$feature_flag_response`, `$feature_flag_has_experiment`, the `$feature_flag_*` debug scalars, `locally_evaluated`, `$groups`, `$process_person_profile`, `$session_id`, `$lib`, `$lib_version`, `$is_server`, `$geoip_disable`, `$os`, `$os_version`, `$os_distro`, `$python_runtime`, `$python_version`). Everything else — including super properties and custom event properties — is stripped from those events.
  
  If the server does not report the gate, if the flag's `has_experiment` signal is missing, or if the flag is linked to an experiment, the full property set is sent unchanged. There is no SDK-side configuration; the gate is controlled per-team by the server. For `evaluate_flags()` snapshots, the gate is pinned when the snapshot is created, so deferred flag accesses are shaped by the evaluation that produced them.
  
  Custom `flag_definition_cache` providers now receive an additional `minimal_flag_called_events` key in the definitions payload, so the gate survives external cache round-trips.
  
  When the server reports `has_experiment` for a flag, every `$feature_flag_called` event also carries a `$feature_flag_has_experiment` boolean property. — Thanks @haacked!

## 7.26.0 — 2026-07-17

### Minor changes

- [1653bcb](https://github.com/posthog/posthog-python/commit/1653bcb7e96eee616ce7f72ffb98a9609f06ca9c) Add a `label` option to `Prompts.get()` to fetch the prompt version a label (e.g. `production`) currently points to. Labeled fetches are cached separately, and `PromptResult` carries the resolved `label`. Requires a PostHog version with prompt labels; older servers ignore the parameter and return the latest version. — Thanks @jurajmajerik!

## 7.25.0 — 2026-07-16

### Minor changes

- [5ab6318](https://github.com/posthog/posthog-python/commit/5ab6318d0fe71cfead25a6baf4d6a74704379603) Add the active OpenTelemetry span's `$trace_id` and `$span_id` to events captured with `capture_exception`. — Thanks @hpouillot!

## 7.24.0 — 2026-07-15

### Minor changes

- [556c134](https://github.com/posthog/posthog-python/commit/556c134b9e6e017c7f4a5deeebc13a09b18f45d4) `$feature_flag_called` events now carry a `$feature_flag_has_experiment` boolean property when the server reports whether the flag is linked to an experiment. When the server does not report the signal (older deployments), the property is omitted. — Thanks @haacked!

## 7.23.0 — 2026-07-15

### Minor changes

- [5e42b1e](https://github.com/posthog/posthog-python/commit/5e42b1e2dc5d6a25e364417f6f6a9f13449991a6) Add the `posthog.metrics` API (`count`, `gauge`, `histogram`) — alpha.
  
  Backend services can now record metrics through the same statsd-style pre-aggregating client the browser SDK ships, with no OpenTelemetry setup:
  
  ```python
  client = Posthog("<ph_project_api_key>", metrics={"service_name": "billing-worker"})
  client.metrics.count("invoices.processed", 1, attributes={"plan": "pro"})
  client.metrics.gauge("queue.depth", 42)
  client.metrics.histogram("job.duration", 187, unit="ms")
  ```
  
  Samples aggregate in memory and flush as OTLP/JSON to `/i/v1/metrics` (one data point per series per window, delta temporality). Pending metrics are flushed on `shutdown()`; buffered windows are retried on transient failures and dropped loudly after 3 consecutive failed flushes. The `metrics` client option accepts `service_name`, `service_version`, `environment`, `resource_attributes`, `flush_interval` (seconds), `max_series_per_flush` (cardinality guardrail, default 1000), and a `before_send` hook. — Thanks @DanielVisca!

## 7.22.4 — 2026-07-14

### Patch changes

- [eb025c8](https://github.com/posthog/posthog-python/commit/eb025c81bed39d8aeff6698879a37ac4e895eb1b) Django middleware also sends the request user agent as `$raw_user_agent`, the standardized property PostHog's server-side classification (e.g. bot detection) reads — Thanks @lricoy!

## 7.22.3 — 2026-07-14

### Patch changes

- [ae3c4e5](https://github.com/posthog/posthog-python/commit/ae3c4e5d53741b2a895c1b3759d14f92f27259b7) Malformed flag-dependency conditions (missing key, null value, or wrong operator) now evaluate locally as no-match (false), matching the server, instead of falling back to the `/flags` endpoint on every evaluation. 7.22.1 made these conditions fall back to the server, which could massively increase billable `/flags` request volume for flag definitions containing legacy/malformed dependency conditions. — Thanks @patricio-posthog!

## 7.22.2 — 2026-07-13

### Patch changes

- [4d61b18](https://github.com/posthog/posthog-python/commit/4d61b18415b752eefb935d42121708578f9c2575) Capture pre-calculated total cost from OpenAI Agents Responses API usage. — Thanks @fuchengwarrenzhu for your first contribution 🎉!

## 7.22.1 — 2026-07-10

### Patch changes

- [650d107](https://github.com/posthog/posthog-python/commit/650d107665207e5239b8613e19bcba76695076ee) Fix local evaluation of flag dependencies with a `flag_evaluates_to: false` condition: such conditions never matched, forcing the dependent flag to `false` for every locally-evaluated user. — Thanks @matheus-vb!

## 7.22.0 — 2026-07-06

### Minor changes

- [d459b57](https://github.com/posthog/posthog-python/commit/d459b5710bcc1333ef49f89da681b9bf2aac9109) Add an opt-in `capture_mode` for the Capture V1 ingestion protocol (`POST /i/v1/analytics/events`). Set `capture_mode="v1"` on the client (or the `POSTHOG_CAPTURE_MODE=v1` environment variable) to use Bearer auth, per-event results, and partial retry. Defaults to `"v0"` (the legacy `/batch/` endpoint), so existing setups are unaffected.
  
  When using `capture_mode="v1"`, request bodies can be compressed via `capture_compression` (or `POSTHOG_CAPTURE_COMPRESSION`): `"gzip"`, `"deflate"`, `"zstd"` (requires the optional `posthog[zstd]` extra), or `"none"` (default). The legacy `gzip=True` flag is honored as a fallback.
  
  Per-event server verdicts are surfaced through the existing `on_error` handler: events the backend explicitly drops, or fails to accept after retries, raise a `CaptureV1Error` carrying the affected event UUIDs — so a rejection is never silently lost, even when the HTTP request itself succeeded. — Thanks @eli-r-ph for your first contribution 🎉!

## 7.21.3 — 2026-07-02

### Patch changes

- [30c184f](https://github.com/posthog/posthog-python/commit/30c184f4c8a9fe390f621d529fffe1ce533277e8) Stop duplicating distinct_id inside /flags person properties — Thanks @marandaneto!

## 7.21.2 — 2026-07-01

### Patch changes

- [c6350b6](https://github.com/posthog/posthog-python/commit/c6350b69c6eb5fd6489460586f052738cbc4a420) Testing release workflow. — Thanks @marandaneto!

## 7.21.1 — 2026-06-29

### Patch changes

- [cd86110](https://github.com/posthog/posthog-python/commit/cd86110e9e3c86f988a32277a0139a71e2512459) Fall back to uncompressed uploads when gzip compression fails — Thanks @marandaneto!

## 7.21.0 — 2026-06-26

### Minor changes

- [888a725](https://github.com/posthog/posthog-python/commit/888a7251f412328d59c9fc35c4c9b4b0c10fa55d) Add `posthog.mcp`, a Python SDK for PostHog MCP analytics (just `pip install posthog`; the MCP SDK is a peer dependency of `instrument()`, not bundled). `instrument(server, posthog_client)` wraps a `FastMCP` or low-level `mcp.server.Server` so every tool call, agent intent, tools/list, initialize, and failure is captured to PostHog as a `$mcp_*` event. Also adds `PostHogMCP`, a `Client` subclass for custom dispatchers (needs nothing beyond posthog), plus opt-in `context` intent capture, `identify`, `report_missing` (`get_more_tools`), and `conversation_id`. Beta. — Thanks @lucasheriques for your first contribution 🎉!

## 7.20.5 — 2026-06-24

### Patch changes

- [cdd878c](https://github.com/posthog/posthog-python/commit/cdd878c88d198efffd80ea853525589f2ec9ab30) Clear feature flag called cache on shutdown — Thanks @marandaneto!

## 7.20.4 — 2026-06-24

### Patch changes

- [89adb2f](https://github.com/posthog/posthog-python/commit/89adb2f997ba2968b25a49eb29abc6d6d3bb19f8) Fix internal imports for posthoganalytics mirror — Thanks @hpouillot!

## 7.20.3 — 2026-06-23

### Patch changes

- [42ff4ca](https://github.com/posthog/posthog-python/commit/42ff4ca6abdc11579806915d8a41ceba8d452969) Detect and redact high-entropy secrets (API keys, tokens, passwords) in exception code variables. Adds the `code_variables_detect_secrets` option (default `True`). — Thanks @ablaszkiewicz!

## 7.20.2 — 2026-06-22

### Patch changes

- [c359f93](https://github.com/posthog/posthog-python/commit/c359f939e4ca6bf7d591f62400adf3750983c3b6) Mask sensitive data held inside objects and in URL/DSN credentials when capturing exception code variables. Custom objects are now traversed so fields like `password` are redacted by attribute name instead of leaking via `repr()`, and credentials embedded in connection strings are scrubbed. Adds the `code_variables_mask_url_credentials` option (default `True`). — Thanks @ablaszkiewicz!
- [c359f93](https://github.com/posthog/posthog-python/commit/c359f939e4ca6bf7d591f62400adf3750983c3b6) Improve strict Pyright coverage for public PostHog APIs. — Thanks @ablaszkiewicz!

## 7.20.1 — 2026-06-22

### Patch changes

- [09c8fba](https://github.com/posthog/posthog-python/commit/09c8fba8096a1edf5dc125fe10fe3f447975fec9) Warn on duplicate async PostHog clients and document client lifecycle guidance — Thanks @marandaneto!

## 7.20.0 — 2026-06-22

### Minor changes

- [bc8e531](https://github.com/posthog/posthog-python/commit/bc8e5316e59006477ee4ac63407a9fc7aed2874a) Add a default timeout for flushing queued events. — Thanks @marandaneto!

## 7.19.2 — 2026-06-17

### Patch changes

- [98a305a](https://github.com/posthog/posthog-python/commit/98a305aec9601c84120b17c51ec467eab037aab3) Increase the default background flush interval to 5 seconds — Thanks @marandaneto!

## 7.19.1 — 2026-06-15

### Patch changes

- [8d416ae](https://github.com/posthog/posthog-python/commit/8d416aef20f12c0c8c405baf7c7d08f3352f3632) Add missing return type annotations to improve typing coverage without changing runtime behavior. — Thanks @miachillgood for your first contribution 🎉!

## 7.19.0 — 2026-06-15

### Minor changes

- [b9f3208](https://github.com/posthog/posthog-python/commit/b9f320808f44832fc3b4cdd6bcf0e0aad194b76d) Add opt-in client-side rate limiting for exception autocapture, using the same token bucket algorithm as the posthog-js and posthog-node SDKs: a bucket per exception type allows a burst of captures, then refills over time. Rate-limited exceptions are skipped before they reach the ingestion queue. Disabled by default; enable with the new `enable_exception_autocapture_rate_limiting` client option and tune via `exception_autocapture_bucket_size` (default 50), `exception_autocapture_refill_rate` (default 10), and `exception_autocapture_refill_interval_seconds` (default 10). — Thanks @hpouillot!

## 7.18.3 — 2026-06-12

### Patch changes

- [ee6a3c8](https://github.com/posthog/posthog-python/commit/ee6a3c8c030cfaacc065765d95991a448d59ad08) Warn when an AI wrapper's `base_url` points at the PostHog AI Gateway. The gateway emits its own `$ai_generation`, so each call would be captured (and billed) twice. The wrapper only warns and never drops the event. Detection covers the wrapper funnels (OpenAI, Anthropic, LangChain) and the OTel span path. — Thanks @richardsolomou!

## 7.18.2 — 2026-06-12

### Patch changes

- [fe76fc9](https://github.com/posthog/posthog-python/commit/fe76fc9a874a3f2f8538ee0d1c4f8a6c66f11c03) Improve mypy coverage for core SDK modules without changing runtime behavior. — Thanks @Kshitijmishradev for your first contribution 🎉!

## 7.18.1 — 2026-06-10

### Patch changes

- [00b2091](https://github.com/posthog/posthog-python/commit/00b2091ea661d3b4e87ccf11f4752f73a1e0d162) Add internal-only routing of `$ai_*` events to a dedicated capture endpoint in their own batch, gated behind the unstable `_dedicated_ai_endpoint` client option (off by default, not for general use). — Thanks @carlos-marchal-ph!

## 7.18.0 — 2026-06-05

### Minor changes

- [a2ce51e](https://github.com/posthog/posthog-python/commit/a2ce51e8a4aad82bb91f152ee8b4236ba5898472) feat(feature-flags): support the `early_exit` condition option in local evaluation. When a flag enables early exit, evaluation now stops and returns `False` as soon as a condition group's property filters match but the rollout percentage excludes the user, instead of falling through to later groups — matching the server-side evaluation behavior. — Thanks @gustavohstrassburger!

## 7.17.0 — 2026-06-03

### Minor changes

- [3aed638](https://github.com/posthog/posthog-python/commit/3aed638ce1a256545f86cf05aa6338a1f2b62a89) Add a configurable `$is_server` event property (default `true`) so PostHog can identify server-side events. Set `is_server=False` when using posthog-python as a client/CLI so the device OS is attributed normally. — Thanks @turnipdabeets for your first contribution 🎉!

## 7.16.4 — 2026-06-03

### Patch changes

- [44e6b14](https://github.com/posthog/posthog-python/commit/44e6b14affd235f523d5a719690cddcb98f0fdde) Fix async streaming responses from the AI wrappers (OpenAI, Anthropic, Gemini) so they support `async with` as well as `async for`. Previously, consuming a stream via `async with` (e.g. with pydantic-ai) raised `TypeError: 'async_generator' object does not support the asynchronous context manager protocol`. — Thanks @turnipdabeets for your first contribution 🎉!

## 7.16.3 — 2026-06-01

### Patch changes

- [643a810](https://github.com/posthog/posthog-python/commit/643a810851719cfdbbdee7d76d1fb87e6ade45aa) Return empty flag defaults from Client flag helpers when the flags API fails. — Thanks @marandaneto!

## 7.16.2 — 2026-05-28

### Patch changes

- [034dce2](https://github.com/posthog/posthog-python/commit/034dce2fcad5276bcaacd4cc7b635b91c6920353) Make module-level setup no-op when API key is blank — Thanks @marandaneto!

## 7.16.1 — 2026-05-27

### Patch changes

- [8f6d6c8](https://github.com/posthog/posthog-python/commit/8f6d6c8ba4be612ae39273c5bd47acfc31396145) Include group context in the `$feature_flag_called` dedupe key so group-scoped flags fire a separate event for each group a user is evaluated under, instead of being dedup-ed against the first group context the same `(distinct_id, flag, response)` was seen under. — Thanks @gustavohstrassburger!

## 7.16.0 — 2026-05-27

### Minor changes

- [a44e0be](https://github.com/posthog/posthog-python/commit/a44e0bebb0220ed41d4d16620b9864f6c0732055) Add async flag definition cache providers — Thanks @dustinbyrne!

## 7.15.4 — 2026-05-25

### Patch changes

- [0207088](https://github.com/posthog/posthog-python/commit/0207088decedb404abfe44ebc0c4b9f1723687c9) Track OpenAI chat completions parse calls — Thanks @marandaneto!

## 7.15.3 — 2026-05-21

### Patch changes

- [be9b78b](https://github.com/posthog/posthog-python/commit/be9b78be370fcaabeda568a50c0d72fba752dcbe) Reject semver values with leading zeros in local flag evaluation. Per semver 2.0.0 §2, numeric identifiers must not include leading zeros — values like `1.07.3` are not valid semver and should not match targeting conditions. Both override values and flag values are now validated; invalid inputs raise `InconclusiveMatchError` so the condition does not match. — Thanks @dmarticus!

## 7.15.2 — 2026-05-21

### Patch changes

- [1574b1b](https://github.com/posthog/posthog-python/commit/1574b1be68202b831b9de28fa86e5f67dcf7b728) Fix OpenAI usage parsing when token detail fields are null — Thanks @michael-ciridae!

## 7.15.1 — 2026-05-21

### Patch changes

- [a098aa7](https://github.com/posthog/posthog-python/commit/a098aa71860138ca94109f6c72fa732fafb302a1) Fix Gemini web search extraction when response candidates are null. — Thanks @marandaneto!

## 7.15.0 — 2026-05-19

### Minor changes

- [52cd20e](https://github.com/posthog/posthog-python/commit/52cd20e1237c6dd7be7364b744bd16565794c8ab) feat: add Celery integration and improve PostHog client fork safety — Thanks @parinporecha!

## 7.14.2 — 2026-05-13

### Patch changes

- [44c1261](https://github.com/posthog/posthog-python/commit/44c1261ce17f07ce4ce430d1b188501a5a1e2f45) Fix scoped context support for async functions — Thanks @marandaneto!

## 7.14.1 — 2026-05-11

### Patch changes

- [f6c8ede](https://github.com/posthog/posthog-python/commit/f6c8ede23505e3e97ba14aebb8efd4f237cb1dca) fix: type warning on new_context — Thanks @itsaphel for your first contribution 🎉!

## 7.14.0 — 2026-05-01

### Minor changes

- [69dc2a8](https://github.com/posthog/posthog-python/commit/69dc2a871a8f93fe6bcd14269f5b17c5b48fc897) Add `evaluate_flags()` and a new `flags` option on `capture()` so a single `/flags` call can power both flag branching and event enrichment per request:

  ```python
  flags = posthog.evaluate_flags(distinct_id, person_properties={"plan": "enterprise"})
  if flags.is_enabled("new-dashboard"):
      render_new_dashboard()
  posthog.capture("page_viewed", distinct_id=distinct_id, flags=flags)
  ```

  The returned `FeatureFlagEvaluations` snapshot exposes `is_enabled()`, `get_flag()`, `get_flag_payload()` for branching and `only_accessed()` / `only([keys])` filter helpers. Pass `flag_keys=[...]` to `evaluate_flags()` to scope the underlying `/flags` request itself.

  Deprecates `feature_enabled()`, `get_feature_flag()`, `get_feature_flag_payload()`, and `capture(send_feature_flags=...)`. They continue to work but now emit a `DeprecationWarning` pointing at `evaluate_flags()`. Removal is planned for the next major version. — Thanks @dmarticus!

## 7.13.2 — 2026-04-30

### Patch changes

- [f4af88a](https://github.com/posthog/posthog-python/commit/f4af88a3c3e5a095366af8789aa6c649eaeb4fd9) Prevent flush from hanging after dropping oversized queued events. — Thanks @marandaneto!
- [6b3d1c7](https://github.com/posthog/posthog-python/commit/6b3d1c75780d10eb8aec2efede9d0d1de0adc889) Sanitize PostHog tracing headers extracted by Django middleware. — Thanks @dustinbyrne!
- [dea848f](https://github.com/posthog/posthog-python/commit/dea848fd60a8857d8087c8b5058b0a8d7965981d) Remove python-dateutil as a runtime dependency — Thanks @marandaneto!
- [a1c6640](https://github.com/posthog/posthog-python/commit/a1c6640d42924a006a3495033b55e4be5ed5ede7) Improve local feature flag authentication error messages. — Thanks @marandaneto!
- [8bdd3fa](https://github.com/posthog/posthog-python/commit/8bdd3fa126b29a366efbcf66060cb54e09010c05) Treat clients with an empty project API key as disabled no-ops. — Thanks @marandaneto!

## 7.13.1 — 2026-04-24

### Patch changes

- [0d36184](https://github.com/posthog/posthog-python/commit/0d361845acc18f660b6ca1f7a3a0ae1168339d2e) Support mixed user+group targeting in local flag evaluation. — Thanks @patricio-posthog!

## 7.13.0 — 2026-04-21

### Minor changes

- [12c38e7](https://github.com/posthog/posthog-python/commit/12c38e7a788c29a244b715c4f9965b1ac0bb4b3f) Add `capture_errors` option to `Prompts` that reports prompt fetch failures to PostHog error tracking via `capture_exception()` when enabled. — Thanks @andrewm4894!

### Patch changes

- [1b098e7](https://github.com/posthog/posthog-python/commit/1b098e7dc1b25b41ee35a2eef7469e71fe42b1fc) Trim surrounding whitespace from API keys and host config before using them. — Thanks @marandaneto!

## 7.12.0 — 2026-04-16

### Minor changes

- [220d9e8](https://github.com/posthog/posthog-python/commit/220d9e88877dee7eabd34fed68c2a4a65e6526a7) `Prompts.get()` now accepts `with_metadata=True` and returns a `PromptResult` dataclass containing `source` (`api`, `cache`, `stale_cache`, or `code_fallback`), `name`, and `version` alongside the prompt text. The previous plain-string return is deprecated and will be removed in a future major version. — Thanks @marandaneto!

## 7.11.2 — 2026-04-15

### Patch changes

- [f5a95b4](https://github.com/posthog/posthog-python/commit/f5a95b454ae7fd8bf46381b1c624df827903260d) feat(flags): switch local evaluation polling from `/api/feature_flag/local_evaluation` to `/flags/definitions` — Thanks @patricio-posthog!

## 7.11.1 — 2026-04-14

### Patch changes

- [c3f097f](https://github.com/posthog/posthog-python/commit/c3f097f72f5ef6c1ecd25ade7d3ba08e57765eaf) feat: Add os_distro information to events — Thanks @parinporecha!

## 7.11.0 — 2026-04-10

### Minor changes

- [b921fe3](https://github.com/posthog/posthog-python/commit/b921fe33a9115fbf5f5171b80e1deabffd3e66ca) Add Gemini `embed_content` tracking support for both sync and async clients — Thanks @carlos-marchal-ph!
- [44b92a8](https://github.com/posthog/posthog-python/commit/44b92a844a2d8170e5b2247e509279f4654c4ef6) feat(ai): add $ai_stop_reason extraction for all providers — Thanks @carlos-marchal-ph!

### Patch changes

- [7c5cad8](https://github.com/posthog/posthog-python/commit/7c5cad8fcf818c9b8b4f074876718b937f2f8072) fix: graceful fallback in claude_agent_sdk query wrapper when PostHog is not configured — Thanks @andrewm4894!

## 7.10.3 — 2026-04-08

### Patch changes

- [e22e893](https://github.com/posthog/posthog-python/commit/e22e893b236bf6af1cb8f6c18712727d24fe5c7e) fix: pass the module-level `posthog.before_send` callback into the lazily initialized default client — Thanks @marandaneto!

## 7.10.2 — 2026-04-08

### Patch changes

- [bae355c](https://github.com/posthog/posthog-python/commit/bae355cd787f4c1a119fd2b396ba444b1a218b6a) feat(flags): make local evaluation endpoint configurable via `POSTHOG_LOCAL_EVALUATION_ENDPOINT` env var with fallback to default endpoint — Thanks @patricio-posthog for your first contribution 🎉!

## 7.10.1 — 2026-04-08

### Patch changes

- [a5052b0](https://github.com/posthog/posthog-python/commit/a5052b089b106af5a2fa5236fcf1f4f84943f899) fix: Django middleware accidentally passed capture_exceptions as positional arg, setting fresh=True and resetting context state — Thanks @marandaneto!

## 7.10.0 — 2026-04-07

### Minor changes

- [d234b53](https://github.com/posthog/posthog-python/commit/d234b53ff9578648d3bdb70d54cde98cdb7d9c87) feat(ai): add Claude Agent SDK integration for LLM analytics — Thanks @andrewm4894!

### Patch changes

- [754c45f](https://github.com/posthog/posthog-python/commit/754c45fa024be3fdb1f1d1f312a94070786652b7) fix: propagate missing params in module-level wrapper functions (`distinct_id` for `group_identify`, `flag_keys_to_evaluate` for `get_all_flags`/`get_all_flags_and_payloads`) — Thanks @dustinbyrne!

## 7.9.12 — 2026-03-12

### Patch changes

- [1729be4](https://github.com/posthog/posthog-python/commit/1729be4b5ea87ebd361cc95ce44733b0db596e63) chore(flags): expose flag_definition_cache_provider — Thanks @matheus-vb for your first contribution 🎉!

## 7.9.11 — 2026-03-11

### Patch changes

- [4547810](https://github.com/posthog/posthog-python/commit/4547810669d3c01fa1e1ab7595c00bfc1357ebe1) chore(ci): fix release attribution — Thanks @Piccirello!

## 7.9.10 — 2026-03-10

### Patch changes

- [b48a7ac](https://github.com/posthog/posthog-python/commit/b48a7ac16112a3ae338b95194404710ca57bd75b) chore(ci): attribute release tag to GitHub App — Thanks @Piccirello!

## 7.9.9 — 2026-03-10

### Patch changes

- [591d3e0](https://github.com/posthog/posthog-python/commit/591d3e0ffe88aa7d8913bec9709dc0647b3a09bb) chore(ci): use signed commits when publishing release — Thanks @Piccirello!

## 7.9.8 — 2026-03-09

### Patch changes

- [11466c6](https://github.com/posthog/posthog-python/commit/11466c625e74864dcb75c951b8efbf87f5ec4c8b) feat(llma): support fetching versioned prompts from the prompts sdk — Thanks @Radu-Raicea!
- [535e9c5](https://github.com/posthog/posthog-python/commit/535e9c530336930d27ec5dfd6072c55369d36a8e) chore(llma): clean up prompt SDK review follow-ups — Thanks @Radu-Raicea!

## 7.9.7 — 2026-03-05

### Patch changes

- [b206669](https://github.com/posthog/posthog-python/commit/b206669bf62c923346ad28881dc4694d933ca424) fix(llma): use distinct_id from outer context if not provided, fix $process_person_profile for context-based identity — Thanks @ethanporcaro for your first contribution 🎉!
- [a99c7d7](https://github.com/posthog/posthog-python/commit/a99c7d73b1e0ef1f35d856c82ace21237ee253a3) Add warning log for local flag evaluation cold start — Thanks @dmarticus!

## 7.9.6 — 2026-03-02

### Patch changes

- [8d83315](https://github.com/posthog/posthog-python/commit/8d83315b67c21eb9e7d6c17bae27ada98ca2643d) add PROPERTY_OPERATORS constant for match_property — Thanks @dmarticus!

## 7.9.5 — 2026-03-02

### Patch changes

- [830244b](https://github.com/posthog/posthog-python/commit/830244bd409b1992ae2e49610f8f87d2cdfc8096) add semver targeting support to local evaluation — Thanks @dmarticus!

## 7.9.4 — 2026-02-25

### Patch changes

- [a68a6a6](https://github.com/posthog/posthog-python/commit/a68a6a6d045072c88eeee7acac441536919b5954) feat(llma): add `$ai_tokens_source` property ("sdk" or "passthrough") to all `$ai_generation` events to detect when token values are externally overridden via `posthog_properties` — Thanks @carlos-marchal-ph!

## 7.9.3 — 2026-02-18

### Patch changes

- [9f9553a](https://github.com/posthog/posthog-python/commit/9f9553a420d22e5e6435b775993f61a059280c2a) Fix posthoganalytics release, previously broken — Thanks @rafaeelaudibert!

## 7.9.2 — 2026-02-18

### Patch changes

- [f1dc4d7](https://github.com/posthog/posthog-python/commit/f1dc4d73914712983a7f715ee4fe1b70e66e770a) Add sampo to the project — Thanks @rafaeelaudibert!

## 7.9.1 - 2026-02-17

fix(llma): make prompt fetches deterministic by requiring project_api_key and sending it as token query param

## 7.9.0 - 2026-02-17

feat: Support device_id as bucketing identifier for local evaluation

## 7.8.6 - 2026-02-09

fix: limit collections scanning in code variables

## 7.8.5 - 2026-02-09

fix: further optimize code variables pattern matching

## 7.8.4 - 2026-02-09

fix: do not pattern match long values in code variables

## 7.8.3 - 2026-02-06

fix: openAI input image sanitization

## 7.8.2 - 2026-02-04

fix(llma): fix prompts default url

## 7.8.1 - 2026-02-03

fix(llma): small fixes for prompt management

## 7.8.0 - 2026-01-28

feat(llma): add prompt management

Adds the Prompt Management feature. At the time of release, this feature is in a closed alpha.

## 7.7.0 - 2026-01-15

feat(ai): Add OpenAI Agents SDK integration

Automatic tracing for agent workflows, handoffs, tool calls, guardrails, and custom spans. Includes `$ai_total_tokens`, `$ai_error_type` categorization, and `$ai_framework` property.

## 7.6.0 - 2026-01-12

feat: add device_id to flags request payload

Add device_id parameter to all feature flag methods, allowing the server to track device identifiers for flag evaluation. The device_id can be passed explicitly or set via context using `set_context_device_id()`.

## 7.5.1 - 2026-01-07

fix: avoid return from finally block to fix Python 3.14 SyntaxWarning (#361) - thanks @jodal

## 7.5.0 - 2026-01-06

feat: Capture Langchain, OpenAI and Anthropic errors as exceptions (if exception autocapture is enabled)
feat: Add reference to exception in LLMA trace and span events

## 7.4.3 - 2026-01-02

Fixes cache creation cost for Langchain with Anthropic

## 7.4.2 - 2025-12-22

feat: add `in_app_modules` option to control code variables capturing

## 7.4.1 - 2025-12-19

fix: extract model from response for OpenAI stored prompts

When using OpenAI stored prompts, the model is defined in the OpenAI dashboard rather than passed in the API request. This fix adds a fallback to extract the model from the response object when not provided in kwargs, ensuring generations show up with the correct model and enabling cost calculations.

## 7.4.0 - 2025-12-16

feat: Add automatic retries for feature flag requests

Feature flag API requests now automatically retry on transient failures:

- Network errors (connection refused, DNS failures, timeouts)
- Server errors (500, 502, 503, 504)
- Up to 2 retries with exponential backoff (0.5s, 1s delays)

Rate limit (429) and quota (402) errors are not retried.

## 7.3.1 - 2025-12-06

fix: remove unused $exception_message and $exception_type

## 7.3.0 - 2025-12-05

feat: improve code variables capture masking

## 7.2.0 - 2025-12-01

feat: add $feature_flag_evaluated_at properties to $feature_flag_called events

## 7.1.0 - 2025-11-26

Add support for the async version of Gemini.

## 7.0.2 - 2025-11-18

Add support for Python 3.14.
Projects upgrading to Python 3.14 should ensure any Pydantic models passed into the SDK use Pydantic v2, as Pydantic v1 is not compatible with Python 3.14.

## 7.0.1 - 2025-11-15

Try to use repr() when formatting code variables

## 7.0.0 - 2025-11-11

NB Python 3.9 is no longer supported

- chore(llma): update LLM provider SDKs to latest major versions
  - openai: 1.102.0 → 2.7.1
  - anthropic: 0.64.0 → 0.72.0
  - google-genai: 1.32.0 → 1.49.0
  - langchain-core: 0.3.75 → 1.0.3
  - langchain-openai: 0.3.32 → 1.0.2
  - langchain-anthropic: 0.3.19 → 1.0.1
  - langchain-community: 0.3.29 → 0.4.1
  - langgraph: 0.6.6 → 1.0.2

## 6.9.3 - 2025-11-10

- feat(ph-ai): PostHog properties dict in GenerationMetadata

## 6.9.2 - 2025-11-10

- fix(llma): fix cache token double subtraction in Langchain for non-Anthropic providers causing negative costs

## 6.9.1 - 2025-11-07

- fix(error-tracking): pass code variables config from init to client

## 6.9.0 - 2025-11-06

- feat(error-tracking): add local variables capture

## 6.8.0 - 2025-11-03

- feat(llma): send web search calls to be used for LLM cost calculations

## 6.7.14 - 2025-11-03

- fix(django): Handle request.user access in async middleware context to prevent SynchronousOnlyOperation errors in Django 5+ (fixes #355)
- test(django): Add Django 5 integration test suite with real ASGI application testing async middleware behavior

## 6.7.13 - 2025-11-02

- fix(llma): cache cost calculation in the LangChain callback

## 6.7.12 - 2025-11-02

- fix(django): Restore process_exception method to capture view and downstream middleware exceptions (fixes #329)
- fix(ai/langchain): Add LangChain 1.0+ compatibility for CallbackHandler imports (fixes #362)

## 6.7.11 - 2025-10-28

- feat(ai): Add `$ai_framework` property for framework integrations (e.g. LangChain)

## 6.7.10 - 2025-10-24

- fix(django): Make middleware truly hybrid - compatible with both sync (WSGI) and async (ASGI) Django stacks without breaking sync-only deployments

## 6.7.9 - 2025-10-22

- fix(flags): multi-condition flags with static cohorts returning wrong variants

## 6.7.8 - 2025-10-16

- fix(llma): missing async for OpenAI's streaming implementation

## 6.7.7 - 2025-10-14

- fix: remove deprecated attribute $exception_personURL from exception events

## 6.7.6 - 2025-09-16

- fix: don't sort condition sets with variant overrides to the top
- fix: Prevent core Client methods from raising exceptions

## 6.7.5 - 2025-09-16

- feat: Django middleware now supports async request handling.

## 6.7.4 - 2025-09-05

- fix: Missing system prompts for some providers

## 6.7.3 - 2025-09-04

- fix: missing usage tokens in Gemini

## 6.7.2 - 2025-09-03

- fix: tool call results in streaming providers

## 6.7.1 - 2025-09-01

- fix: Add base64 inline image sanitization

## 6.7.0 - 2025-08-26

- feat: Add support for feature flag dependencies

## 6.6.1 - 2025-08-21

- fix: Prevent `NoneType` error when `group_properties` is `None`

## 6.6.0 - 2025-08-15

- feat: Add `flag_keys_to_evaluate` parameter to optimize feature flag evaluation performance by only evaluating specified flags
- feat: Add `flag_keys_filter` option to `send_feature_flags` for selective flag evaluation in capture events

## 6.5.0 - 2025-08-08

- feat: Add `$context_tags` to an event to know which properties were included as tags

## 6.4.1 - 2025-08-06

- fix: Always pass project API key in `remote_config` requests for deterministic project routing

## 6.4.0 - 2025-08-05

- feat: support Vertex AI for Gemini

## 6.3.4 - 2025-08-04

- fix: set `$ai_tools` for all providers and `$ai_output_choices` for all non-streaming provider flows properly

## 6.3.3 - 2025-08-01

- fix: `get_feature_flag_result` now correctly returns FeatureFlagResult when payload is empty string instead of None

## 6.3.2 - 2025-07-31

- fix: Anthropic's tool calls are now handled properly

## 6.3.0 - 2025-07-22

- feat: Enhanced `send_feature_flags` parameter to accept `SendFeatureFlagsOptions` object for declarative control over local/remote evaluation and custom properties

## 6.2.1 - 2025-07-21

- feat: make `posthog_client` an optional argument in PostHog AI providers wrappers (`posthog.ai.*`), intuitively using the default client as the default

## 6.1.1 - 2025-07-16

- fix: correctly capture exceptions processed by Django from views or middleware

## 6.1.0 - 2025-07-10

- feat: decouple feature flag local evaluation from personal API keys; support decrypting remote config payloads without relying on the feature flags poller

## 6.0.4 - 2025-07-09

- fix: add POSTHOG_MW_CLIENT setting to django middleware, to support custom clients for exception capture.

## 6.0.3 - 2025-07-07

- feat: add a feature flag evaluation cache (local storage or redis) to support returning flag evaluations when the service is down

## 6.0.2 - 2025-07-02

- fix: send_feature_flags changed to default to false in `Client::capture_exception`

## 6.0.1

- fix: response `$process_person_profile` property when passed to capture

## 6.0.0

This release contains a number of major breaking changes:

- feat: make distinct_id an optional parameter in posthog.capture and related functions
- feat: make capture and related functions return `Optional[str]`, which is the UUID of the sent event, if it was sent
- fix: remove `identify` (prefer `posthog.set()`), and `page` and `screen` (prefer `posthog.capture()`)
- fix: delete exception-capture specific integrations module. Prefer the general-purpose django middleware as a replacement for the django `Integration`.

To migrate to this version, you'll mostly just need to switch to using named keyword arguments, rather than positional ones. For example:

```python
# Old calling convention
posthog.capture("user123", "button_clicked", {"button_id": "123"})
# New calling convention
posthog.capture(distinct_id="user123", event="button_clicked", properties={"button_id": "123"})

# Better pattern
with posthog.new_context():
    posthog.identify_context("user123")

    # The event name is the first argument, and can be passed positionally, or as a keyword argument in a later position
    posthog.capture("button_pressed")
```

Generally, arguments are now appropriately typed, and docstrings have been updated. If something is unclear, please open an issue, or submit a PR!

## 5.4.0 - 2025-06-20

- feat: add support to session_id context on page method

## 5.3.0 - 2025-06-19

- fix: safely handle exception values

## 5.2.0 - 2025-06-19

- feat: construct artificial stack traces if no traceback is available on a captured exception

## 5.1.0 - 2025-06-18

- feat: session and distinct ID's can now be associated with contexts, and are used as such
- feat: django http request middleware

## 5.0.0 - 2025-06-16

- fix: removed deprecated sentry integration

## 4.10.0 - 2025-06-13

- fix: no longer fail in autocapture.

## 4.9.0 - 2025-06-13

- feat(ai): track reasoning and cache tokens in the LangChain callback

## 4.8.0 - 2025-06-10

- fix: export scoped, rather than tracked, decorator
- feat: allow use of contexts without error tracking

## 4.7.0 - 2025-06-10

- feat: add support for parse endpoint in responses API (no longer beta)

## 4.6.2 - 2025-06-09

- fix: replace `import posthog` with direct method imports

## 4.6.1 - 2025-06-09

- fix: replace `import posthog` in `posthoganalytics` package

## 4.6.0 - 2025-06-09

- feat: add additional user and request context to captured exceptions via the Django integration
- feat: Add `setup()` function to initialise default client

## 4.5.0 - 2025-06-09

- feat: add before_send callback (#249)

## 4.4.2- 2025-06-09

- empty point release to fix release automation

## 4.4.1 2025-06-09

- empty point release to fix release automation

## 4.4.0 - 2025-06-09

- Use the new `/flags` endpoint for all feature flag evaluations (don't fall back to `/decide` at all)

## 4.3.2 - 2025-06-06

1. Add context management:

- New context manager with `posthog.new_context()`
- Tag functions: `posthog.tag()`, `posthog.get_tags()`, `posthog.clear_tags()`
- Function decorator:
  - `@posthog.scoped` - Creates context and captures exceptions thrown within the function
- Automatic deduplication of exceptions to ensure each exception is only captured once

2. fix: feature flag request use geoip_disable (#235)
3. chore: pin actions versions (#210)
4. fix: opinionated setup and clean fn fix (#240)
5. fix: release action failed (#241)

## 4.2.0 - 2025-05-22

Add support for google gemini

## 4.1.0 - 2025-05-22

Moved ai openai package to a composition approach over inheritance.

## 4.0.1 – 2025-04-29

1. Remove deprecated `monotonic` library. Use Python's core `time.monotonic` function instead
2. Clarify Python 3.9+ is required

## 4.0.0 - 2025-04-24

1. Added new method `get_feature_flag_result` which returns a `FeatureFlagResult` object. This object breaks down the result of a feature flag into its enabled state, variant, and payload. The benefit of this method is it allows you to retrieve the result of a feature flag and its payload in a single API call. You can call `get_value` on the result to get the value of the feature flag, which is the same value returned by `get_feature_flag` (aka the string `variant` if the flag is a multivariate flag or the `boolean` value if the flag is a boolean flag).

Example:

```python
result = posthog.get_feature_flag_result("my-flag", "distinct_id")
print(result.enabled)     # True or False
print(result.variant)     # 'the-variant-value' or None
print(result.payload)     # {'foo': 'bar'}
print(result.get_value()) # 'the-variant-value' or True or False
print(result.reason)      # 'matched condition set 2' (Not available for local evaluation)
```

Breaking change:

1. `get_feature_flag_payload` now deserializes payloads from JSON strings to `Any`. Previously, it returned the payload as a JSON encoded string.

Before:

```python
payload = get_feature_flag_payload('key', 'distinct_id') # "{\"some\": \"payload\"}"
```

After:

```python
payload = get_feature_flag_payload('key', 'distinct_id') # {"some": "payload"}
```

## 3.25.0 – 2025-04-15

1. Roll out new `/flags` endpoint to 100% of `/decide` traffic, excluding the top 10 customers.

## 3.24.3 – 2025-04-15

1. Fix hash inclusion/exclusion for flag rollout

## 3.24.2 – 2025-04-15

1. Roll out new /flags endpoint to 10% of /decide traffic

## 3.24.1 – 2025-04-11

1. Add `log_captured_exceptions` option to proxy setup

## 3.24.0 – 2025-04-10

1. Add config option to `log_captured_exceptions`

## 3.23.0 – 2025-03-26

1. Expand automatic retries to include read errors (e.g. RemoteDisconnected)

## 3.22.0 – 2025-03-26

1. Add more information to `$feature_flag_called` events.
2. Support for the `/decide?v=4` endpoint which contains more information about feature flags.

## 3.21.0 – 2025-03-17

1. Support serializing dataclasses.

## 3.20.0 – 2025-03-13

1. Add support for OpenAI Responses API.

## 3.19.2 – 2025-03-11

1. Fix install requirements for analytics package

## 3.19.1 – 2025-03-11

1. Fix bug where None is sent as delta in azure

## 3.19.0 – 2025-03-04

1. Add support for tool calls in OpenAI and Anthropic.
2. Add support for cached tokens.

## 3.18.1 – 2025-03-03

1. Improve quota-limited feature flag logs

## 3.18.0 - 2025-02-28

1. Add support for Azure OpenAI.

## 3.17.0 - 2025-02-27

1. The LangChain handler now captures tools in `$ai_generation` events, in property `$ai_tools`. This allows for displaying tools provided to the LLM call in PostHog UI. Note that support for `$ai_tools` in OpenAI and Anthropic SDKs is coming soon.

## 3.16.0 - 2025-02-26

1. feat: add some platform info to events (#198)

## 3.15.1 - 2025-02-23

1. Fix async client support for OpenAI.

## 3.15.0 - 2025-02-19

1. Support quota-limited feature flags

## 3.14.2 - 2025-02-19

1. Evaluate feature flag payloads with case sensitivity correctly. Fixes <https://github.com/PostHog/posthog-python/issues/178>

## 3.14.1 - 2025-02-18

1. Add support for Bedrock Anthropic Usage

## 3.13.0 - 2025-02-12

1. Automatically retry connection errors

## 3.12.1 - 2025-02-11

1. Fix mypy support for 3.12.0
2. Deprecate `is_simple_flag`

## 3.12.0 - 2025-02-11

1. Add support for OpenAI beta parse API.
2. Deprecate `context` parameter

## 3.11.1 - 2025-02-06

1. Fix LangChain callback handler to capture parent run ID.

## 3.11.0 - 2025-01-28

1. Add the `$ai_span` event to the LangChain callback handler to capture the input and output of intermediary chains.

   > LLM observability naming change: event property `$ai_trace_name` is now `$ai_span_name`.

2. Fix serialiazation of Pydantic models in methods.

## 3.10.0 - 2025-01-24

1. Add `$ai_error` and `$ai_is_error` properties to LangChain callback handler, OpenAI, and Anthropic.

## 3.9.3 - 2025-01-23

1. Fix capturing of multiple traces in the LangChain callback handler.

## 3.9.2 - 2025-01-22

1. Fix importing of LangChain callback handler under certain circumstances.

## 3.9.0 - 2025-01-22

1. Add `$ai_trace` event emission to LangChain callback handler.

## 3.8.4 - 2025-01-17

1. Add Anthropic support for LLM Observability.
2. Update LLM Observability to use output_choices.

## 3.8.3 - 2025-01-14

1. Fix setuptools to include the `posthog.ai.openai` and `posthog.ai.langchain` packages for the `posthoganalytics` package.

## 3.8.2 - 2025-01-14

1. Fix setuptools to include the `posthog.ai.openai` and `posthog.ai.langchain` packages.

## 3.8.1 - 2025-01-14

1. Add LLM Observability with support for OpenAI and Langchain callbacks.

## 3.7.5 - 2025-01-03

1. Add `distinct_id` to group_identify

## 3.7.4 - 2024-11-25

1. Fix bug where this SDK incorrectly sent feature flag events with null values when calling `get_feature_flag_payload`.

## 3.7.3 - 2024-11-25

1. Use personless mode when sending an exception without a provided `distinct_id`.

## 3.7.2 - 2024-11-19

1. Add `type` property to exception stacks.

## 3.7.1 - 2024-10-24

1. Add `platform` property to each frame of exception stacks.

## 3.7.0 - 2024-10-03

1. Adds a new `super_properties` parameter on the client that are appended to every /capture call.

## 3.6.7 - 2024-09-24

1. Remove deprecated datetime.utcnow() in favour of datetime.now(tz=tzutc())

## 3.6.6 - 2024-09-16

1. Fix manual capture support for in app frames

## 3.6.5 - 2024-09-10

1. Fix django integration support for manual exception capture.

## 3.6.4 - 2024-09-05

1. Add manual exception capture.

## 3.6.3 - 2024-09-03

1. Make sure setup.py for posthoganalytics package also discovers the new exception integration package.

## 3.6.2 - 2024-09-03

1. Make sure setup.py discovers the new exception integration package.

## 3.6.1 - 2024-09-03

1. Adds django integration to exception autocapture in alpha state. This feature is not yet stable and may change in future versions.

## 3.6.0 - 2024-08-28

1. Adds exception autocapture in alpha state. This feature is not yet stable and may change in future versions.

## 3.5.2 - 2024-08-21

1. Guard for None values in local evaluation

## 3.5.1 - 2024-08-13

1. Remove "-api" suffix from ingestion hostnames

## 3.5.0 - 2024-02-29

1. - Adds a new `feature_flags_request_timeout_seconds` timeout parameter for feature flags which defaults to 3 seconds, updated from the default 10s for all other API calls.

## 3.4.2 - 2024-02-20

1. Add `historical_migration` option for bulk migration to PostHog Cloud.

## 3.4.1 - 2024-02-09

1. Use new hosts for event capture as well

## 3.4.0 - 2024-02-05

1. Point given hosts to new ingestion hosts

## 3.3.4 - 2024-01-30

1. Update type hints for module variables to work with newer versions of mypy

## 3.3.3 - 2024-01-26

1. Remove new relative date operators, combine into regular date operators

## 3.3.2 - 2024-01-19

1. Return success/failure with all capture calls from module functions

## 3.3.1 - 2024-01-10

1. Make sure we don't override any existing feature flag properties when adding locally evaluated feature flag properties.

## 3.3.0 - 2024-01-09

1. When local evaluation is enabled, we automatically add flag information to all events sent to PostHog, whenever possible. This makes it easier to use these events in experiments.

## 3.2.0 - 2024-01-09

1. Numeric property handling for feature flags now does the expected: When passed in a number, we do a numeric comparison. When passed in a string, we do a string comparison. Previously, we always did a string comparison.
2. Add support for relative date operators for local evaluation.

## 3.1.0 - 2023-12-04

1. Increase maximum event size and batch size

## 3.0.2 - 2023-08-17

1. Returns the current flag property with $feature_flag_called events, to make it easier to use in experiments

## 3.0.1 - 2023-04-21

1. Restore how feature flags work when the client library is disabled: All requests return `None` and no events are sent when the client is disabled.
2. Add a `feature_flag_definitions()` debug option, which returns currently loaded feature flag definitions. You can use this to more cleverly decide when to request local evaluation of feature flags.

## 3.0.0 - 2023-04-14

Breaking change:

All events by default now send the `$geoip_disable` property to disable geoip lookup in app. This is because usually we don't
want to update person properties to take the server's location.

The same now happens for feature flag requests, where we discard the IP address of the server for matching on geoip properties like city, country, continent.

To restore previous behaviour, you can set the default to False like so:

```python
posthog.disable_geoip = False

# // and if using client instantiation:
posthog = Posthog('api_key', disable_geoip=False)

```

## 2.5.0 - 2023-04-10

1. Add option for instantiating separate client object

## 2.4.2 - 2023-03-30

1. Update backoff dependency for posthoganalytics package to be the same as posthog package

## 2.4.1 - 2023-03-17

1. Removes accidental print call left in for decide response

## 2.4.0 - 2023-03-14

1. Support evaluating all cohorts in feature flags for local evaluation

## 2.3.1 - 2023-02-07

1. Log instead of raise error on posthog personal api key errors
2. Remove upper bound on backoff dependency

## 2.3.0 - 2023-01-31

1. Add support for returning payloads of matched feature flags

## 2.2.0 - 2022-11-14

Changes:

1. Add support for feature flag variant overrides with local evaluation

## 2.1.2 - 2022-09-15

Changes:

1. Fixes issues with date comparison.

## 2.1.1 - 2022-09-14

Changes:

1. Feature flags local evaluation now supports date property filters as well. Accepts both strings and datetime objects.

## 2.1.0 - 2022-08-11

Changes:

1. Feature flag defaults have been removed
2. Setup logging only when debug mode is enabled.

## 2.0.1 - 2022-08-04

- Make poll_interval configurable
- Add `send_feature_flag_events` parameter to feature flag calls, which determine whether the `$feature_flag_called` event should be sent or not.
- Add `only_evaluate_locally` parameter to feature flag calls, which determines whether the feature flag should only be evaluated locally or not.

## 2.0.0 - 2022-08-02

Breaking changes:

1. The minimum version requirement for PostHog servers is now 1.38. If you're using PostHog Cloud, you satisfy this requirement automatically.
2. Feature flag defaults apply only when there's an error fetching feature flag results. Earlier, if the default was set to `True`, even if a flag resolved to `False`, the default would override this.
   **Note: These are removed in 2.0.2**
3. Feature flag remote evaluation doesn't require a personal API key.

New Changes:

1. You can now evaluate feature flags locally (i.e. without sending a request to your PostHog servers) by setting a personal API key, and passing in groups and person properties to `is_feature_enabled` and `get_feature_flag` calls.
2. Introduces a `get_all_flags` method that returns all feature flags. This is useful for when you want to seed your frontend with some initial flags, given a user ID.

## 1.4.9 - 2022-06-13

- Support for sending feature flags with capture calls

## 1.4.8 - 2022-05-12

- Support multi variate feature flags

## 1.4.7 - 2022-04-25

- Allow feature flags usage without project_api_key

## 1.4.1 - 2021-05-28

- Fix packaging issues with Sentry integrations

## 1.4.0 - 2021-05-18

- Improve support for `project_api_key` (#32)
- Resolve polling issues with feature flags (#29)
- Add Sentry (and Sentry+Django) integrations (#13)
- Fix feature flag issue with no percentage rollout (#30)

## 1.3.1 - 2021-05-07

- Add `$set` and `$set_once` support (#23)
- Add distinct ID to `$create_alias` event (#27)
- Add `UUID` to `ID_TYPES` (#26)

## 1.2.1 - 2021-02-05

Initial release logged in CHANGELOG.md.
