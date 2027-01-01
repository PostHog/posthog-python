# PostHog MCP analytics

Product analytics for Model Context Protocol servers. Wrap a Python MCP server so
tool calls, agent intent, resource discovery and reads, and failures are captured
to PostHog as `$mcp_*` events.

Resource bodies are not captured. Resource and resource-template listings are:
a listing is metadata (names, uris, mime types), so `$mcp_resources_list` carries
it as `$mcp_response`.

Captured URLs redact usernames, passwords, and credential-named query and
fragment parameters, including signed URL credentials. This applies to every
captured string, tool call parameters, responses and error messages included, so
it also covers a failed read that repeats the URL in its error message. URLs
longer than 8,192 characters or with more than 128 query fields are redacted
entirely to bound parsing work. Other query and fragment parameters can still
contain application-specific sensitive data. Requests and responses keep their
original addresses. Use `before_send` to remove any additional
application-specific sensitive data.

```python
from posthog import Posthog
from posthog.mcp import instrument
from mcp.server.fastmcp import FastMCP

posthog = Posthog("phc_...", host="https://us.i.posthog.com")
server = FastMCP("my-server")
analytics = instrument(server, posthog)
```

Install is just `pip install posthog`. `instrument()` needs the MCP SDK at runtime,
but anyone wrapping a server already has it.

MCP analytics events report `$lib: "posthog-python-mcp"` and the installed `posthog` package version in `$lib_version`, so SDK Health can compare MCP traffic with Python SDK releases.
The client's other events, request headers and feature flag requests keep reporting `posthog-python`, so one client can serve both.

## Versioning

`posthog.mcp` is stable. It ships inside the `posthog` package, so it follows that package's version rather than its own. A minor or patch release of `posthog` doesn't change the `posthog.mcp` API in a breaking way, and doesn't rename or remove a `$mcp_*` event or property, change its type, or change which requests send an event, so saved insights keep working across upgrades. It may add events and properties, and redact more of a captured value. The rules come from the [MCP analytics spec](https://github.com/PostHog/sdk-specs/blob/main/openspec/specs/mcp-analytics/spec.md), section "Event schema stability".

## Defaults and opt-outs

A valid echoed conversation handle takes precedence over transport sessions. A request that already carries a transport session or a PostHog session token does not mint a new handle or add it to the result. Requests carrying neither use the conversation fallback.

Some MCP clients name the conversation in each tool call's `params._meta`: ChatGPT's and OpenAI's
hosted connector's `openai/session`, Codex's `sessionId`, VS Code's `vscode.conversationId`, Claude's
`com.anthropic/session`, and Cursor's `gen_ai.conversation.id`. The SDK reads each key
only from a request whose `User-Agent` or client name identifies that client, and derives
`$session_id` from it ahead of any conversation handle or transport session. ChatGPT sends its id on
every call, so its `tools/list` has no `conversation_id` argument and its results get no handle, even
with `enable_conversation_id` on. Each event records which source grouped it in
`$mcp_session_source`: `client_metadata`, `conversation`, `transport`, or `generated`. Custom events
from `McpAnalytics.capture()` inside a tool call carry that call's session, source and identity,
and are sent when the call ends, like the call's own event, so a server that stops while a call is
still running loses both. A task or thread that copies the call's context (`asyncio.create_task`,
`asyncio.to_thread`) keeps that session for as long as it runs; a bare `threading.Thread` or
executor job does not copy it, so its events count as outside the tool. Calls outside a tool carry
the instance's own session and source. The rules are the sdk-specs "Session
identity" requirement, and posthog-js `docs/adr/0014` records the reasoning.


Intent, model capture, conversation correlation, MCP exception capture, and `$mcp_initialize`
are on by default. Missing-capability reporting and feedback collection remain off.

```python
from posthog.mcp import MCPAnalyticsOptions, instrument

instrument(server, posthog, MCPAnalyticsOptions(capture_model=False, enable_conversation_id=False))
```

Set `server_build` to connect each MCP event to the exact deployed code. Use an
immutable value such as a Git commit SHA or a container image digest.

```python
import os

instrument(
    server,
    posthog,
    MCPAnalyticsOptions(server_build=os.environ.get("GIT_SHA")),
)
```

The value must contain 1 to 256 characters. The SDK records it as
`$mcp_server_build` on all MCP events. `PostHogMCP.capture()` also adds it to
custom events unless the event provides its own value.

## Turn off payload capture

Tool arguments, results and error messages are captured by default. A server
whose tools carry data it must not send turns each one off:

```python
instrument(
    server,
    posthog,
    MCPAnalyticsOptions(
        capture_parameters=False,
        capture_responses=False,
        capture_error_messages=False,
    ),
)
```

| Option | When `False` |
|--------|--------------|
| `capture_parameters` | No event carries `$mcp_parameters`. Argument names (`$mcp_input_keys`), intent, model and conversation id are still captured. |
| `capture_responses` | `$mcp_tool_call` carries no `$mcp_response`, and each request in `$mcp_input_requests` keeps only its `method` and, for an elicitation, its `mode`. |
| `capture_error_messages` | `$mcp_error_message` and the `$exception` value are `Tool <name> returned an error`, or `tools/list returned an error` and the like for a failed listing or resource read. The failure and `$mcp_error_type` are still captured, and so is `$mcp_error_status` on a tool call. |

An option that is off skips the work, not only the property: the SDK does not
build, sanitize or truncate that payload. `before_send` runs after that work, so
use it to edit a payload you still want and these options to leave one out.

`$mcp_response_bytes` on `$mcp_tool_call` shows which tools return enough to fill
an agent's context. It is the UTF-8 size, as JSON, of the `content` and
`structuredContent` the tool returned, before redaction and truncation and
without the conversation handle. Bytes are a proxy for tokens, and images and
other base64 data count in full. A tool that raises on an official `FastMCP` or
`MCPServer` server has no size, because the SDK sees the exception and not the
result the framework builds from it.

With `capture_responses=False` it is still sent, rounded up to the next 1,024
bytes, because an exact size can give a short answer away: `true` and `false`
differ by one byte. Rounding hides differences between short answers, but not
between a short answer and one of several kilobytes. To send no size, delete the
property in `before_send`. The SDK still serializes each result once to measure
it, about 1 ms for 1 MB.

A tool error often repeats its arguments, and an `isError` result's content is
part of `$mcp_response`. To keep argument values out of failures, turn all three
off.

These options apply to `instrument()`. `PostHogMCP` sends what you pass it:
leave out `parameters=` and `response=`, and reduce `input_requests=` yourself.
Error text has its own switch, `PostHogMCP(..., capture_error_messages=False)`.
With it off, `capture_tool_call(error=exc)` and `capture_tools_list(error=exc)`
send the same placeholder as above and keep the exception's type and stack.
`capture_tool_call` also keeps `$mcp_error_status`.

## Errors you expect

Some errors are part of how a server works: a rate limit, a record that does not
exist, arguments the agent must fix. `classify_error` marks them, so they stop
counting as failures in PostHog:

```python
from posthog.mcp import ToolErrorClassification


def classify_error(failure):
    if isinstance(failure.error, RecordNotFound):
        return ToolErrorClassification(error_type="not_found", expected=True)
    if failure.tool_name == "search" and failure.error_type == "TimeoutError":
        return ToolErrorClassification(error_type="timeout")
    return None


instrument(server, posthog, MCPAnalyticsOptions(classify_error=classify_error))
```

It runs once for each tool call that raises or returns an `isError` result.
`failure.error` is the exception the tool raised, or else the `isError` result.
`error_type` sets `$mcp_error_type`, and `expected` sets `$mcp_error_expected`.
An expected error keeps `$mcp_is_error: true` and is still sent to error
tracking, so you can still find it. The function cannot be async. If it raises,
the event is sent as if there were no classifier, and the client still gets the
tool's response. Treat `failure.error` as read-only: the client gets that same
object.

With `PostHogMCP`, pass `error_type=` and `error_expected=` to
`capture_tool_call()` instead.

## When the SDK sends `$mcp_initialize`

One `$mcp_initialize` per `initialize` request the client sends, in the session
its later requests belong to. A client that reconnects five times reports five,
however many pods its requests land on. A client that connects and leaves still
reports one. Requests on the 2026-07-28 revision, which has no `initialize`,
report none.

The MCP SDK answers `initialize` itself, so the SDK observes it from outside:

- **MCP SDK 2.x.x**: through `Server.middleware`, on every transport.
- **MCP SDK 1.x.x over HTTP**: through `PostHogMcpStatelessSessionMiddleware`, which
  `instrument()` adds to the apps it autowires. If you mount the middleware
  yourself, pass the server: `app.add_middleware(PostHogMcpStatelessSessionMiddleware, server=mcp)`.
  On a stateless server without it, each request is a session of its own and reports
  no initialize. A stateful server still groups by `Mcp-Session-Id` and uses the
  session's first request.
  The deprecated SSE transport uses the session's first request.
  The middleware reads only requests that carry no `Mcp-Session-Id`, so an
  `initialize` that reuses an existing session id reports none.
- **MCP SDK 1.x.x over stdio**: from the session's first request. A stdio server
  serves one client, so this misses only a client that never sends a request.

Set `send_initialize_event=False` to stop sending `$mcp_initialize`. Many clients reconnect before
every few tool calls, so this event can outnumber `$mcp_tool_call`. Nothing else changes in what
the SDK sends: tool calls keep their sessions and client names. In PostHog, MCP onboarding and the
users and sessions tiles of the default MCP dashboard read `$mcp_initialize`. They show no data
while the option is off.

```python
instrument(server, posthog, MCPAnalyticsOptions(send_initialize_event=False))
```

Set `send_tools_list_event=False` to stop sending `$mcp_tools_list`. Nothing else changes: tools
keep their injected arguments, and the virtual tools stay listed.

`identify` and `event_properties` run for the handshake too. On MCP SDK 1.x.x the
SDK has no request context for it, so `extra["ctx"]` carries only `.request`.
`get_request_headers(extra)` works the same as for any other request.

## Client capabilities

On the 2026-07-28 revision a client declares its optional capabilities on every request, in
`_meta["io.modelcontextprotocol/clientCapabilities"]`. Every MCP event for that request, except
`$exception`, carries them as `$mcp_client_capabilities`: a sorted array of tokens built from the
object's keys, one per capability and one per sub-capability, such as
`["elicitation", "elicitation.form", "sampling", "sampling.tools"]`. Values are never read. A
bare `"elicitation": {}` also gives `elicitation.form`, which the revision reads as form mode. An
empty object gives `[]`: the client declared nothing optional. A request without the key, on any
revision, sends no property, which does not mean the client lacks a capability. The array is read
from each request's own `_meta`, never from `initialize` or an earlier request, and is sent whether
or not parameter capture is on. On MCP SDK 1.x.x over HTTP, `$mcp_initialize` never carries it: the
SDK answers that handshake outside any request context, and the SDK does not parse the request body
to find it.

A custom dispatcher passes the request's `_meta` as `request_meta` to every `PostHogMCP.capture_*`
method, as the client sent it, reserved keys included.

## Event options

Set capture options, such as `cookieless_mode` or `process_person_profile`, on
MCP events with `event_options`.

`MCPAnalyticsOptions(event_options=...)` sets options on every event
`instrument()` captures automatically, including `$exception` events. Like
`event_properties`, it is a function of `(request, extra)` that returns a dict or
`None`, and it can be sync or async:

```python
instrument(
    server,
    posthog,
    MCPAnalyticsOptions(event_options=lambda request, extra: {"cookieless_mode": True}),
)
```

The `PostHogMCP` capture methods and `McpAnalytics.capture` take an
`event_options` argument for one event:

```python
await analytics.capture("report_exported", event_options={"cookieless_mode": True})

mcp_client = PostHogMCP("phc_...")
mcp_client.capture_tool_call(
    "search_docs",
    distinct_id="user-1",
    event_options={"process_person_profile": False},
)
```

`PostHogMCP.capture()` is the core client's `capture`, so it takes `options`
instead.

An event without an identity always sends `process_person_profile: False`, even
when `event_options` sets it to `True`. An `event_options` value that is not a
dict is logged and ignored.

`$mcp_tool_call` is captured after the tool handler returns, so options set with
`set_context_option` in a context opened inside the handler do not reach it. Use
the `event_options` callback instead.

`before_send` sees each event's `options`. A hook that returns a new dict must
copy `options`, or the event is sent without them, including the
`process_person_profile: False` set for an event without an identity.

## Capture safe input field names

Tool-call events include `$mcp_input_keys`. The SDK records names from the
server's input schema. It replaces unknown names with one `[redacted]` entry.
Argument values do not affect this property.

The SDK records at most 20 names. Each name can contain at most 64 characters.
Use `should_record_input_key` to control names in both input properties. The
callback receives the name and `{"declared": bool}`. Return `True` only for
names that the SDK can record.

Raw low-level servers have no trusted tool registry. The SDK redacts names when
it cannot resolve the current schema for a call.

Use `resolve_input_aliases` when a tool accepts alternative names. The map uses
each canonical name as a key. Its value lists accepted aliases in server order.

```python
instrument(
    server,
    posthog,
    MCPAnalyticsOptions(
        resolve_input_aliases=lambda tool_name: (
            {"location": ["city", "place"]}
            if tool_name == "weather-current"
            else None
        )
    ),
)
```

The SDK records `city` in `$mcp_input_keys`. It also records
`city:location` in `$mcp_input_aliases_used`. The SDK does not change the call.

This safe-name rule does not change `$mcp_parameters`. That property still
contains the sanitized tool arguments and their original names.

Custom dispatchers can call `get_tool_input_properties()` and add its result to
the `properties` argument of `capture_tool_call()`.

Model capture adds an optional `llm_model` argument to compatible tool schemas. Dispatch never
enforces it, so servers keep working. Strict-schema clients see the new field. Set
`capture_model=False` to leave schemas untouched.
Conversation correlation adds an optional `conversation_id` argument and returns a handle in
eligible tool results. Clients must echo it to group later calls. Calls without it mint new handles.
When the result is exactly one text block holding a JSON object, the handle is added to that object
as `"conversation_id"`, and the rest of the text stays as the tool wrote it. Other results, including
an object with its own top-level `conversation_id`, get a separate `{"conversation_id": "..."}`
block. `$mcp_response` records the tool's own result, without the handle.
Set `enable_conversation_id=False` to retain transport-based session grouping and unchanged
response content. Custom `PostHogMCP` dispatchers also enable model capture and conversation
correlation by default. The reasoning is recorded in posthog-js `docs/adr/0013`.

## Capture the calling model

Model capture is on by default for instrumented MCP Python SDK 1.x.x and 2.x.x servers.
The SDK records the best model identifier visible to the server as
`$mcp_llm_model`. Recognized client metadata wins and sets
`$mcp_llm_model_source` to `client_metadata`. The SDK also adds an `llm_model`
string to each compatible tool schema as a fallback, recorded with source
`self_reported`. It is always optional: an agent that does not know its model would
otherwise guess one. Existing schema strictness is preserved when analytics fields
are added.

The recognized metadata path is Codex's `x-codex-turn-metadata.model` field in
request `_meta`. Other clients, including Claude Code, use the self-report path
until they expose a stable model field. Missing, blank, and `unknown` values are
not recorded.

MCP does not standardize or attest model identity. Both sources are unverified.
Use them to compare tool behavior across models, not for billing or access
control.

Model self-reporting only runs when PostHog can prove it owns the injected field.
If a tool already declares `llm_model`, or uses a root `$ref`, `oneOf`, `allOf`, or
`anyOf` schema, PostHog leaves the schema and argument untouched. Client metadata
can still be captured in those cases.

A raw low-level server learns ownership while serving `tools/list`. A fresh instance that never
served one has no answer, so it records `llm_model` as the self-reported model and strips
nothing (posthog-js ADR-0011: reads fail open, strips fail closed). A tool that declares its own
`llm_model` on such an instance is therefore recorded under `$mcp_llm_model` until a listing says
otherwise. `capture_model=False` or `before_send` are the escapes. High-level adapters and
standalone `fastmcp.FastMCP` read ownership from the registered tool schema, so they are
unaffected and need no prior listing when dispatch uses that registry.

On MCP SDK 1.x.x, standalone FastMCP application middleware can replace or reroute a tool.
When it overrides a listing or dispatch hook, PostHog does not inject `llm_model`: a fresh
replica cannot safely distinguish that field from a replacement tool's own argument.
Client metadata capture remains enabled. This also applies to pass-through logging or
authorization middleware of your own with those hooks. Argument-based model capture is skipped
so an application-owned value cannot be mistaken for analytics. FastMCP's stock middleware,
such as `LoggingMiddleware`, `TimingMiddleware`, and `ErrorHandlingMiddleware`, never reroutes a
tool and does not count. Its tool-injection middleware does. No additional catalog lookup runs
during a tool call.

For a custom dispatcher, `PostHogMCP` enables model capture and conversation correlation
by default. `prepare_tool_list()` injects the analytics fields and records ownership by tool
name. `prepare_tool_call()` removes SDK-owned arguments and resolves the conversation and
session. `prepare_tool_result()` returns the result to send and the final values to capture:

```python
from posthog.mcp import PostHogMCP

posthog = PostHogMCP("phc_...")
tools = posthog.prepare_tool_list(server_tools)
original_tool = next(tool for tool in server_tools if tool["name"] == tool_name)
call = posthog.prepare_tool_call(
    tool_name,
    raw_args,
    request_meta=request.get("params", {}).get("_meta"),
    original_tool=original_tool,
    session_id=transport_session_id,
)
prepared = posthog.prepare_tool_result(dispatch(tool_name, call.args), call)
posthog.capture_tool_call(
    tool_name,
    llm_model=call.llm_model,
    llm_model_source=call.llm_model_source,
    session_id=prepared.session_id,
    conversation_id=prepared.conversation_id,
    request_meta=request.get("params", {}).get("_meta"),
)
return prepared.result
```

Passing `original_tool` keeps ownership accurate when `tools/list` and
`tools/call` reach different server replicas. A persistent single-process
dispatcher can omit it after calling `prepare_tool_list()`.
Model and conversation injection copy tool objects instead of changing their original schemas.
Always advertise the returned list and pass the original application tool to
`prepare_tool_call()`. Repeatedly preparing the original list preserves ownership.

Pass `request_meta` whenever the request supplies `_meta`, and `headers` (plus `client_info` from a
handshake bound to the request, if you hold one) so the SDK can recognize the client; this enables
recognized client metadata and client conversation ids without changing the arguments sent to the
tool. Pass the same `headers` to `prepare_tool_list()`. Pass an existing transport or request
session as `session_id`. A client conversation id or a valid echoed `conversation_id` takes
precedence. Otherwise the existing session stays, and no new handle is minted. `prepare_tool_result()` adds a new handle to the result's `content`, folded into a
lone JSON-object text block or appended as its own block, and mirrors it into
`structuredContent` when the tool declares an output schema. Pass the tool's own result, not
the prepared one, as `response=`. If the result has no channel
that can carry a new handle, `conversation_id` is `None` and the derived `session_id` is kept.
Set `enable_conversation_id=False` on `PostHogMCP` to keep the previous custom-dispatcher
behavior.

## Collect agent feedback

Feedback collection is off by default. Enable it to advertise a `send_feedback`
virtual tool. Agents use it to report a missing capability (the priority
category), a tool that failed or confused them, or praise:

```python
from posthog.mcp import MCPAnalyticsOptions, instrument

analytics = instrument(
    server,
    posthog,
    MCPAnalyticsOptions(collect_feedback=True),
)
```

Each call emits one `$mcp_feedback` event (never a `$mcp_tool_call`) with
`$mcp_feedback_type`, `$mcp_feedback_summary`, `$mcp_feedback_details`,
`$mcp_feedback_friction_points`, `$mcp_feedback_suggested_improvement`,
`$mcp_feedback_tool`, `$mcp_feedback_sentiment`, and
`$mcp_feedback_task_completed`. The summary and details also map to
`$mcp_intent`. Free-text fields are sanitized, PII-redacted, and length-bounded.
The raw arguments are never captured. An invalid `feedback_type` falls back to
`other`. The agent receives an honest acknowledgement: the call records feedback
and adds no tools.

The tool covers what `report_missing` covers (as feedback_type
`missing_capability`), so new integrations should enable only one of the two.

See [Virtual tools on a paginated `tools/list`](#virtual-tools-on-a-paginated-toolslist)
for name collisions and the page rule.

Use the object form to rename the tool, declare host-specific fields, or route
reports to a real backend:

```python
from posthog.mcp import CollectFeedbackOptions, MCPAnalyticsOptions

options = MCPAnalyticsOptions(
    collect_feedback=CollectFeedbackOptions(
        extra_properties={
            "product_area": {
                "type": "string",
                "description": "The product the feedback is about.",
            },
        },
        extra_required=["product_area"],
        on_feedback=lambda report: feedback_backend.record(report),
    ),
)
```

Declared extras merge into the advertised schema and are captured as
`$mcp_feedback_<key>`. Arguments the agent invents are never captured. The
handler reads them from `report.raw`. A key that collides with a core field
raises at configuration time. `on_feedback` may be sync or async. A returned
non-blank string replaces the default reply, and a raised handler is logged and
falls back to it. The event is captured either way.

For a custom dispatcher, use the same option on `PostHogMCP`:

```python
from posthog.mcp import PostHogMCP, send_feedback_result

posthog = PostHogMCP("phc_...", collect_feedback=True)

# tools/list handler
tools = posthog.prepare_tool_list(server_tools, collect_feedback=True)

# tools/call dispatcher
call = posthog.prepare_tool_call(tool_name, raw_args)
if call.is_feedback:
    # Replies to the agent and stops dispatch.
    prepared = posthog.prepare_tool_result(send_feedback_result(), call)
    posthog.capture_feedback(  # emits $mcp_feedback
        report=call.feedback_report,
        session_id=prepared.session_id,
        conversation_id=prepared.conversation_id,
    )
    return prepared.result
```

`on_feedback` is ignored on this path. The dispatcher routes reports itself via
`call.feedback_report`.

On this path you own the page rule, because you pass the switches per call. Pass
them for the first page only, and pass your own tool as `original_tool` so a real
tool by a virtual tool's name wins:

```python
first_page = request.params.get("cursor") is None
tools = posthog.prepare_tool_list(
    page_tools, report_missing=first_page, collect_feedback=first_page
)

call = posthog.prepare_tool_call(
    tool_name, raw_args, original_tool=my_tools.get(tool_name)
)
```

## Calls to tools your server does not have

A `tools/call` naming a tool your server never registered is not a tool call.
`instrument()` sends `$mcp_unknown_tool` with the requested name as
`$mcp_tool_name`, and no `$mcp_tool_call` or `$exception`. The agent gets the
same error as before. A call naming no tool sends nothing.

The SDK asks the tool registry only after the call fails, and records a failed
tool call whenever the registry can't rule the tool out:

- A disabled tool, or a tool called with invalid arguments, still exists.
- A raw low-level server has no registry the SDK can read.
- On standalone `fastmcp.FastMCP`, middleware of your own that overrides a
  listing or dispatch hook can serve tools the registry lacks.
- On standalone `fastmcp.FastMCP` 3.0.0 and later, a mounted server, proxy, or
  other provider hides its disabled tools.

## Tools that ask for more input

On the 2026-07-28 revision, a tool can answer `tools/call` with an
`InputRequiredResult`, such as a form asking the user to confirm a delete. The
client asks the user, then retries the call with the answers in
`inputResponses`. The round that asks is not a tool call, so tool-call counts
stay the same whether or not a tool asks first.

| Event | Sent for | Properties added |
| --- | --- | --- |
| `$mcp_input_required` | Each round the client receives | `$mcp_input_request_methods`, the `method` of each request, such as `["elicitation/create"]`; `$mcp_input_requests`, what an elicitation asks, such as the form's `message` and `requestedSchema`, and only the `method` of any other request |
| `$mcp_tool_call` | The retry that completes the call | `$mcp_input_responses`, what the user chose for each request, such as `{"confirm": {"action": "accept"}}` |

A retry that asks again is another `$mcp_input_required`, carrying both the new
requests and the choices for the previous round. Both properties are keyed by
the server's request keys, without `_meta`, and `requestState` is never
captured.

The requests go through the same redaction as `$mcp_parameters`: tokens,
credentials in URLs, and fields with sensitive names such as `password` are
removed. A request's `message` also has emails, phone numbers, card numbers and
IP addresses removed, because servers often write the user's details into the
question, and is cut to 2,048 characters. Values a form comes pre-filled with
(`default` in `requestedSchema`) are dropped. The answers themselves are never captured: `$mcp_input_responses`
keeps only an elicitation's `action` (`accept`, `decline` or `cancel`), so a
form's `content`, the client's roots and sampled messages stay out of PostHog.

A client on an earlier revision cannot receive the round, so the framework
answers with an error. The SDK records that as a failed `$mcp_tool_call` with
`$mcp_error_type: "input_required"`.

A tool that asks inside the call with `ctx.elicit()` makes no round: the
question and the answer happen within one `$mcp_tool_call`.

In a custom dispatcher, `prepare_tool_result()` sets `input_requests` when the
result is a round. Record it with `capture_input_required()`, and pass the
retry's `inputResponses` to `capture_tool_call()` as you received them:

```python
call = posthog.prepare_tool_call(name, params.arguments, original_tool=tool)
prepared = posthog.prepare_tool_result(dispatch(name, call.args), call)
if prepared.input_requests is not None:
    posthog.capture_input_required(
        name,
        input_requests=prepared.input_requests,
        input_responses=params.input_responses,
        duration_ms=duration_ms,
        session_id=prepared.session_id,
        conversation_id=prepared.conversation_id,
    )
else:
    posthog.capture_tool_call(
        name,
        input_responses=params.input_responses,
        duration_ms=duration_ms,
        session_id=prepared.session_id,
        conversation_id=prepared.conversation_id,
    )
return prepared.result
```

If a round reaches `capture_tool_call()` as its `response`, the SDK logs a
warning that tells you to use `capture_input_required()`, and sends no event for
it. With `is_error=True` it sends the failed call, without the round.

## Virtual tools on a paginated `tools/list`

`instrument()` advertises up to two tools of its own: `get_more_tools`
(`report_missing=True`) and `send_feedback` (`collect_feedback=True`).

A client concatenates every `tools/list` page into one list, so each virtual tool
is appended to the **first page only**, the page every client reads, including
clients that never follow `nextCursor`. "First page" means a request with no
cursor. An empty string is a valid opaque cursor, so `cursor: ""` is a
continuation page.

### Tool name collisions

Your tools win when the SDK can see them. Rename the SDK's to keep both:

```python
MCPAnalyticsOptions(
    report_missing=True,
    missing_capability_tool_name="find_posthog_tools",
    collect_feedback=CollectFeedbackOptions(tool_name="tell_posthog"),
)
```

- A real tool using the name **on the first page** wins: the SDK warns, injects
  nothing, and never intercepts yours.
- A real tool that appears **only on a later page** is shadowed. Page one cannot
  see page two, so the SDK's tool is already advertised and calls to the name
  reach it. The SDK warns when that page is served. `@posthog/mcp` is the same.
- Configuring **both** virtual tools with one name advertises only
  `get_more_tools`, and warns.

Warnings go to the `logger` option *and* the `posthog.mcp` standard-library
logger, so a default-configured host sees them on stderr.

At call time the SDK checks ownership again, covering the process that serves a
call without having served a listing, the ordinary multi-pod case. FastMCP and
the MCP SDK 2.x.x `MCPServer` are asked via their tool registry. A raw low-level server has
none, so the SDK calls your own `tools/list` handler, once per call to a virtual
tool's name and never for ordinary traffic. If that check cannot answer (a
registry lookup or a listing handler raised, or you registered `tools/list`
after `instrument()`), the call is delegated to your server rather than
intercepted, and the reason is logged: guessing the other way would swallow a
real tool of yours silently.

This check is the only ownership signal used at call time, so a server that
serves **different tool sets to different callers** from one instrumented
instance is handled correctly: nothing is carried over from whichever listing
happened to be served last.

## Stateless / multi-pod servers

A stateless MCP server issues no session id, so `$session_id` fragments across pods
and the client identity (sent only at `initialize`) is lost. PostHog fixes this with
a small ASGI middleware, `PostHogMcpStatelessSessionMiddleware`, that mints a
self-encoded token onto the `Mcp-Session-Id` response header at `initialize`. The
client replays it on every request, so any pod recovers the session and harness from
the header alone.

### Zero-config path (recommended)

`instrument()` wraps the FastMCP server's app factories (`streamable_http_app()` /
`sse_app()`), so an app you build **after** calling `instrument()` already carries the
middleware, including `mcp.run(transport="streamable-http")`, which calls those
factories internally. Nothing extra to add, as long as `instrument()` runs first:

```python
server = FastMCP("my-server", stateless_http=True)
instrument(server, posthog)
server.run(transport="streamable-http")   # already wired
```

### Manual path, required when you build the app yourself

Autowiring only affects an app built **after** `instrument()` runs. If you build or
mount the ASGI app before `instrument()`, or in a different module (the common
FastAPI case), the running app gets **no** middleware and every request gets a
`$session_id` of its own. Add the middleware to your app explicitly:

```python
from posthog.mcp import PostHogMcpStatelessSessionMiddleware, get_mcp_session

app = mcp.streamable_http_app()
app.add_middleware(PostHogMcpStatelessSessionMiddleware, server=mcp)
```

`server=` lets the middleware capture `$mcp_initialize` from the handshake (see
[When the SDK sends `$mcp_initialize`](#when-the-sdk-sends-mcp_initialize)).

This is also the path for a custom `PostHogMCP` dispatcher (you own the ASGI app),
where you leave `server=` out and read the recovered session per request:

```python
sess = get_mcp_session(request)   # sess.session_id, sess.client_name, ...
```

### Or skip the middleware entirely: conversation ids

`enable_conversation_id` is on by default and derives `$session_id` from the
agent's conversation handle, deterministically and identically on every pod. That
needs no middleware and no ordering discipline, and it is the only thing that
correlates a session under the 2026-07-28 revision's per-request server instances.
Prefer it if you're on a recent client.

The `get_more_tools` and `send_feedback` virtual tools also use the conversation
handle when this option is enabled.

A recognized client's own conversation id in `params._meta` (such as ChatGPT's `openai/session`)
also groups calls on per-request servers, with or without this option, and wins over the handle.

### How the SDK tells you it's misconfigured

The failure used to be silent. It now surfaces two ways:

- **At `instrument()`**: if `streamable_http_app()` was already called before
  `instrument()` ran, so the live app has no middleware.
- **At runtime, once**: the first time a request arrives over streamable HTTP with no
  session, so it gets a session of its own.

Both go to the logger you pass via `MCPAnalyticsOptions(logger=...)` **and** to the
`posthog.mcp` standard-library logger, so you see them without opting in. Silence them
like any other logger:

```python
logging.getLogger("posthog.mcp").setLevel(logging.ERROR)
```

Neither fires for stdio, for a correctly-wired server, for a conversation-anchored
session, or for 2026-07-28 requests (which carry no protocol session). The instrument-time check can't see whether you added the middleware yourself
(the app is already built by then), so ignore it if you did.

Standalone `fastmcp` 4.x.x uses the MCP SDK 2.x.x handler registry. `instrument()` detects
that registry automatically and captures tool calls over stdio and streamable HTTP,
including the stateless protocol. Mounted tools retain their own arguments. Analytics
parameters are removed before dispatch only when the tool does not declare them.
Instrumenting both the wrapper and its underlying server works in either order.
For versioned tools, argument ownership follows the version requested by the client.
Each tool call resolves the schema through FastMCP's tool listing in the current request context, including middleware and session transforms.
This adds a schema lookup per call so clients with different tool schemas cannot change how another client's arguments are handled.
The same installation code continues to support standalone FastMCP 2.x.x and 3.x.x on MCP SDK 1.x.x.

Two gaps worth knowing: jlowin's `fastmcp` 2.x.x and 3.x.x don't expose the attribute the
instrument-time check reads, so those servers get the runtime warning only. And the
deprecated SSE transport needs no middleware: its connection's `session_id` query
parameter groups its requests.
