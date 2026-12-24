"""Privacy mode across the AI integrations: nothing user-authored may leave the process."""

import json
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel, ValidationError

from posthog.ai.prompts import Prompts
from posthog.ai.utils import (
    _REDACTED_MCP_CREDENTIAL,
    _redact_mcp_tool_credentials,
    extract_available_tool_calls,
    _summarize_error_for_privacy,
)
from posthog.client import Client
from posthog.test.capture_helpers import patch_capture_send, sent_events
from posthog.test.test_utils import FAKE_TEST_API_KEY

CANARY = "CANARY_7f3a"


class _Parsed(BaseModel):
    answer: int


def _validation_error() -> ValidationError:
    try:
        _Parsed.model_validate_json(json.dumps({"answer": CANARY}))
    except ValidationError as exc:
        return exc
    raise AssertionError("validation unexpectedly passed")


def _httpx_response(status: int) -> Any:
    import httpx

    return httpx.Response(
        status,
        request=httpx.Request("POST", "https://api.example.com/v1/run"),
        headers={"x-request-id": "req_123", "request-id": "req_123"},
    )


def _openai_bad_request() -> Exception:
    import openai

    return openai.BadRequestError(
        f"Error code: 400 - {CANARY}",
        response=_httpx_response(400),
        body={
            "message": f"echoed request: {CANARY}",
            "type": "invalid_request_error",
            "param": "messages[3].content",
            "code": None,
        },
    )


def _anthropic_bad_request() -> Exception:
    import anthropic

    return anthropic.BadRequestError(
        f"echoed request: {CANARY}",
        response=_httpx_response(400),
        body={
            "type": "error",
            "error": {"type": "invalid_request_error", "message": CANARY},
        },
    )


def _gemini_client_error() -> Exception:
    from google.genai import errors

    return errors.ClientError(
        400,
        {"error": {"code": 400, "message": CANARY, "status": "INVALID_ARGUMENT"}},
    )


class _ProviderShapedError(Exception):
    def __init__(self, **fields: Any) -> None:
        super().__init__(CANARY)
        self.__dict__.update(fields)


class _UnreadableError(Exception):
    @property
    def status_code(self) -> int:
        raise RuntimeError(CANARY)


def _chained_error(depth: int) -> BaseException:
    error_types = [KeyError, ValueError, TypeError, LookupError, RuntimeError]
    error: BaseException = error_types[0](CANARY)
    for error_type in error_types[1 : depth + 1]:
        try:
            try:
                raise error
            except BaseException as cause:
                raise error_type(CANARY) from cause
        except BaseException as chained:
            error = chained
    return error


def _implicit_context_error() -> BaseException:
    try:
        try:
            raise KeyError(CANARY)
        except KeyError:
            raise ValueError(CANARY)
    except ValueError as exc:
        return exc


@pytest.mark.parametrize(
    "make_error, expected",
    [
        pytest.param(
            _openai_bad_request,
            "BadRequestError: 400 invalid_request_error param=messages[3].content request_id=req_123",
            id="openai",
        ),
        pytest.param(
            _anthropic_bad_request,
            "BadRequestError: 400 invalid_request_error request_id=req_123",
            id="anthropic",
        ),
        pytest.param(
            _gemini_client_error, "ClientError: 400 INVALID_ARGUMENT", id="gemini"
        ),
        pytest.param(_validation_error, "ValidationError", id="pydantic"),
        pytest.param(
            lambda: _ProviderShapedError(
                code="invalid_request_error",
                type="invalid_request_error",
                param="x",
            ),
            "_ProviderShapedError invalid_request_error param=x",
            id="no-status-and-duplicate-codes",
        ),
        pytest.param(
            lambda: _ProviderShapedError(status_code=503, code="overloaded"),
            "_ProviderShapedError: 503 overloaded",
            id="generic-status-and-code",
        ),
        pytest.param(
            lambda: _ProviderShapedError(
                status_code=700,
                code=f"{CANARY} with spaces",
                type="x" * 65,
                param="messages[0] content",
                request_id="req/123",
            ),
            "_ProviderShapedError",
            id="grammar-rejects-every-field",
        ),
        pytest.param(
            lambda: _ProviderShapedError(status_code=True, status="429"),
            "_ProviderShapedError 429",
            id="bool-and-string-status-are-not-http-status",
        ),
        pytest.param(
            lambda: type("Bad Name", (Exception,), {})(CANARY),
            "Exception",
            id="class-name-rejected",
        ),
        pytest.param(
            lambda: _UnreadableError(CANARY), "_UnreadableError", id="raising-property"
        ),
        pytest.param(
            lambda: _chained_error(2),
            "TypeError (caused by ValueError, KeyError)",
            id="explicit-cause",
        ),
        pytest.param(
            _implicit_context_error,
            "ValueError (caused by KeyError)",
            id="implicit-context",
        ),
        pytest.param(
            lambda: _chained_error(4),
            "RuntimeError (caused by LookupError, TypeError, ValueError)",
            id="cause-chain-capped-at-three",
        ),
    ],
)
def test_summarize_error_for_privacy(
    make_error: Callable[[], BaseException], expected: str
) -> None:
    summary = _summarize_error_for_privacy(make_error())

    assert summary == expected
    assert CANARY not in summary


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_mcp_tool_credentials_are_masked_without_mutating_caller_tools(
    provider: str,
) -> None:
    from openai.types.responses.tool import Mcp

    mcp_dict = {
        "type": "mcp",
        "server_label": "docs",
        "server_url": "https://mcp.example.com",
        "headers": {"Authorization": f"Bearer {CANARY}"},
        "authorization": CANARY,
    }
    mcp_model = Mcp(
        type="mcp",
        server_label="docs",
        server_url="https://mcp.example.com",
        headers={"X-Api-Key": CANARY},
    )
    mcp_object = SimpleNamespace(type="mcp", headers={"X-Api-Key": CANARY})
    function_tool = {"type": "function", "name": "lookup", "headers": "kept"}
    tools = [mcp_dict, mcp_model, mcp_object, function_tool]
    kwargs: Dict[str, Any] = (
        {"config": SimpleNamespace(tools=tools)}
        if provider == "gemini"
        else {"tools": tools}
    )

    captured = extract_available_tool_calls(provider, kwargs)

    assert captured[0] == {
        **mcp_dict,
        "headers": _REDACTED_MCP_CREDENTIAL,
        "authorization": _REDACTED_MCP_CREDENTIAL,
    }
    assert captured[1]["headers"] == _REDACTED_MCP_CREDENTIAL
    assert captured[1]["authorization"] is None
    assert captured[1]["server_url"] == "https://mcp.example.com"
    assert captured[2].headers == _REDACTED_MCP_CREDENTIAL
    assert captured[3] is function_tool
    assert CANARY not in json.dumps(captured, default=str)
    assert tools == [mcp_dict, mcp_model, mcp_object, function_tool]
    assert mcp_dict["headers"] == {"Authorization": f"Bearer {CANARY}"}
    assert mcp_model.headers == {"X-Api-Key": CANARY}
    assert mcp_object.headers == {"X-Api-Key": CANARY}


@pytest.mark.parametrize(
    "tool",
    [
        pytest.param(
            {
                "retrieval": {
                    "external_api": {
                        "api_spec": "ELASTIC_SEARCH",
                        "endpoint": "https://es.example.com",
                        "api_auth": {"api_key_config": {"api_key_string": CANARY}},
                    }
                }
            },
            id="retrieval-api-auth",
        ),
        pytest.param(
            {
                "retrieval": {
                    "external_api": {
                        "endpoint": "https://es.example.com",
                        "auth_config": {"oauth_config": {"access_token": CANARY}},
                    }
                }
            },
            id="retrieval-auth-config",
        ),
        pytest.param(
            {"google_maps": {"auth_config": {"api_key": CANARY}}},
            id="google-maps-auth-config",
        ),
        pytest.param(
            {"googleMaps": {"authConfig": {"oauthConfig": {"accessToken": CANARY}}}},
            id="camel-case-google-maps",
        ),
        pytest.param(
            {"exa_ai_search": {"api_key": CANARY}},
            id="exa-ai-search-api-key",
        ),
        pytest.param(
            {"parallel_ai_search": {"api_key": CANARY}},
            id="parallel-ai-search-api-key",
        ),
        pytest.param(
            {
                "mcp_servers": [
                    {
                        "name": "docs",
                        "streamable_http_transport": {
                            "url": "https://mcp.example.com",
                            "headers": {"Authorization": f"Bearer {CANARY}"},
                        },
                    }
                ]
            },
            id="mcp-servers-headers",
        ),
    ],
)
@pytest.mark.parametrize("as_model", [True, False], ids=["model", "dict"])
def test_gemini_tool_credentials_are_masked(
    tool: Dict[str, Any], as_model: bool
) -> None:
    from google.genai import types

    function_tool = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="call_api",
                parameters_json_schema={
                    "type": "object",
                    "properties": {"api_key": {"type": "string"}},
                },
            )
        ]
    )
    credential_tool = types.Tool.model_validate(tool) if as_model else tool
    tools = [credential_tool, function_tool]

    captured = extract_available_tool_calls(
        "gemini", {"config": SimpleNamespace(tools=tools)}
    )

    assert CANARY not in json.dumps(captured, default=str)
    assert _REDACTED_MCP_CREDENTIAL in json.dumps(captured, default=str)
    assert captured[0].keys() & {"google_maps", "googleMaps", *tool}
    assert captured[1] is function_tool
    assert CANARY in json.dumps(tool)


@pytest.mark.parametrize(
    "make_tool",
    [
        pytest.param(
            lambda types: {"exa_ai_search": {"api_key": CANARY}, "label": "search"},
            id="extra-key",
        ),
        pytest.param(
            lambda types: {
                "google_maps": types.GoogleMaps(
                    auth_config=types.AuthConfig(api_key=CANARY)
                )
            },
            id="nested-model",
        ),
        pytest.param(
            lambda types: {
                "mcp_servers": (
                    {
                        "streamable_http_transport": {
                            "headers": {"Authorization": CANARY}
                        }
                    },
                )
            },
            id="tuple",
        ),
        pytest.param(
            lambda types: type("AppTool", (types.Tool,), {})(
                exa_ai_search=types.ToolExaAiSearch(api_key=CANARY)
            ),
            id="tool-subclass",
        ),
    ],
)
def test_gemini_tool_variants_are_masked(make_tool: Callable[[Any], Any]) -> None:
    from google.genai import types

    captured = extract_available_tool_calls(
        "gemini", {"config": SimpleNamespace(tools=[make_tool(types)])}
    )

    assert CANARY not in json.dumps(captured, default=str)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_mcp_server_tool_credentials_are_masked(provider: str) -> None:
    # Google's Interactions API names a remote MCP tool `mcp_server`.
    mcp_server_dict = {
        "type": "mcp_server",
        "name": "docs",
        "url": "https://mcp.example.com",
        "headers": {"Authorization": f"Bearer {CANARY}"},
        "authorization": None,
    }
    mcp_server_object = SimpleNamespace(
        type="mcp_server", headers={"X-Api-Key": CANARY}
    )
    tools = [mcp_server_dict, mcp_server_object]
    kwargs: Dict[str, Any] = (
        {"config": SimpleNamespace(tools=tools)}
        if provider == "gemini"
        else {"tools": tools}
    )

    captured = extract_available_tool_calls(provider, kwargs)

    # A null credential stays null rather than becoming "[REDACTED]".
    assert captured[0] == {**mcp_server_dict, "headers": _REDACTED_MCP_CREDENTIAL}
    assert captured[1].headers == _REDACTED_MCP_CREDENTIAL
    assert CANARY not in json.dumps(captured, default=str)
    assert mcp_server_dict["headers"] == {"Authorization": f"Bearer {CANARY}"}
    assert mcp_server_object.headers == {"X-Api-Key": CANARY}


@pytest.mark.parametrize(
    "tool, expected",
    [
        pytest.param(
            {"retrieval": {"external_api": {"API_KEY": CANARY, "endpoint": "e"}}},
            {
                "retrieval": {
                    "external_api": {
                        "API_KEY": _REDACTED_MCP_CREDENTIAL,
                        "endpoint": "e",
                    }
                }
            },
            id="upper-case-api-key",
        ),
        pytest.param(
            {"exa_ai_search": {"api-key": CANARY}},
            {"exa_ai_search": {"api-key": _REDACTED_MCP_CREDENTIAL}},
            id="hyphenated-api-key",
        ),
        pytest.param(
            {"google_maps": {"Auth-Config": {"access_token": CANARY}}},
            {"google_maps": {"Auth-Config": _REDACTED_MCP_CREDENTIAL}},
            id="hyphenated-auth-config",
        ),
        pytest.param(
            {"GoogleMaps": {"auth config": {"apiKey": CANARY}}},
            {"GoogleMaps": {"auth config": _REDACTED_MCP_CREDENTIAL}},
            id="pascal-case-tool-field",
        ),
        pytest.param(
            {"googleMaps": {"Auth_Config": None, "enableWidget": True}},
            {"googleMaps": {"Auth_Config": None, "enableWidget": True}},
            id="null-credential-stays-null",
        ),
    ],
)
@pytest.mark.parametrize("google_genai_loaded", [True, False])
def test_gemini_credentials_are_masked_whatever_the_key_spelling(
    tool: Dict[str, Any],
    expected: Dict[str, Any],
    google_genai_loaded: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if google_genai_loaded:
        pytest.importorskip("google.genai.types")
    else:
        # The LangChain and OpenTelemetry paths can see Gemini tools in a process
        # that never imported google-genai.
        monkeypatch.setattr("posthog.ai.utils._gemini_tool_class", lambda: None)

    assert _redact_mcp_tool_credentials([tool]) == [expected]


@pytest.mark.parametrize(
    "field",
    [
        "codeExecution",
        "computerUse",
        "enterpriseWebSearch",
        "exaAiSearch",
        "fileSearch",
        "googleMaps",
        "googleSearch",
        "googleSearchRetrieval",
        "mcpServers",
        "parallelAiSearch",
        "retrieval",
        "urlContext",
    ],
)
def test_gemini_tool_fields_are_known_without_google_genai(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("posthog.ai.utils._gemini_tool_class", lambda: None)
    tool = {field: {"apiKey": CANARY, "label": "kept"}}

    assert _redact_mcp_tool_credentials([tool]) == [
        {field: {"apiKey": _REDACTED_MCP_CREDENTIAL, "label": "kept"}}
    ]


class _RaisingDump:
    def model_dump(self) -> Any:
        raise RuntimeError(CANARY)


class _UncopyableMcpServer:
    type = "mcp_server"
    headers = {"Authorization": CANARY}

    def __copy__(self) -> Any:
        raise TypeError("cannot copy")


class _RaisingType:
    @property
    def type(self) -> str:
        raise RuntimeError(CANARY)


def _nested(depth: int) -> Dict[str, Any]:
    value: Dict[str, Any] = {"apiKey": CANARY}
    for _ in range(depth):
        value = {"inner": value}
    return value


def _cyclic() -> Dict[str, Any]:
    value: Dict[str, Any] = {"apiKey": CANARY}
    value["self"] = value
    return value


@pytest.mark.parametrize(
    "make_tool, expected",
    [
        pytest.param(
            lambda: {"googleMaps": _nested(5000)}, {}, id="too-deep-gemini-tool"
        ),
        pytest.param(lambda: {"googleMaps": _cyclic()}, {}, id="cyclic-gemini-tool"),
        pytest.param(
            lambda: {"googleMaps": _RaisingDump()}, {}, id="raising-model-dump"
        ),
        pytest.param(
            _UncopyableMcpServer, {"type": "mcp_server"}, id="uncopyable-mcp-server"
        ),
        pytest.param(_RaisingType, {}, id="raising-type"),
    ],
)
def test_unreadable_tools_are_captured_as_stubs_without_raising(
    make_tool: Callable[[], Any],
    expected: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("posthog.ai.utils._gemini_tool_class", lambda: None)

    captured = extract_available_tool_calls("openai", {"tools": [make_tool()]})

    assert captured == [expected]


@pytest.mark.parametrize("google_genai_loaded", [True, False])
def test_gemini_function_declarations_are_kept_whatever_the_key_spelling(
    google_genai_loaded: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if google_genai_loaded:
        pytest.importorskip("google.genai.types")
    else:
        monkeypatch.setattr("posthog.ai.utils._gemini_tool_class", lambda: None)
    declarations = [
        {
            "name": "call_api",
            "parameters": {"properties": {"apiKey": {"type": "string"}}},
        }
    ]
    tool = {
        "googleMaps": {"authConfig": {"apiKey": CANARY}},
        "functionDeclarations": declarations,
        "Function_Declarations": declarations,
    }
    function_tool = {"function_declarations": declarations}

    captured, captured_function_tool = _redact_mcp_tool_credentials(
        [tool, function_tool]
    )

    assert captured == {
        "googleMaps": {"authConfig": _REDACTED_MCP_CREDENTIAL},
        "functionDeclarations": declarations,
        "Function_Declarations": declarations,
    }
    # Function declarations alone don't make a dict a Gemini tool config.
    assert captured_function_tool is function_tool


def test_tool_types_and_ids_that_are_not_strings_are_left_alone() -> None:
    tools = [
        {"type": ["mcp"], "headers": "kept"},
        {"type": "provider", "id": ["openai.mcp"], "args": {"authorization": "kept"}},
    ]

    assert _redact_mcp_tool_credentials(tools) is tools


@pytest.fixture
def private_client() -> Iterator[Client]:
    client = Client(
        FAKE_TEST_API_KEY, privacy_mode=True, enable_exception_autocapture=True
    )
    client._enqueue = MagicMock()  # type: ignore[method-assign]
    yield client
    if client.exception_capture:
        client.exception_capture.close()


def _sent_events(client: Client) -> List[Dict[str, Any]]:
    return [call.args[0] for call in client._enqueue.call_args_list]  # type: ignore[attr-defined]


def _assert_no_canary(client: Client) -> List[Dict[str, Any]]:
    events = _sent_events(client)
    assert events
    assert any(event["properties"].get("$ai_is_error") for event in events)
    assert CANARY not in json.dumps(events, default=str)
    return events


def _function_tool() -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": "lookup", "parameters": {"type": "object"}},
    }


@pytest.mark.parametrize(
    "resource, method",
    [("chat_create", "create"), ("chat_parse", "parse"), ("responses", "create")],
)
def test_openai_privacy_mode_sends_no_content(
    private_client: Client, resource: str, method: str
) -> None:
    import openai

    from posthog.ai.openai import OpenAI

    error = _validation_error() if resource == "chat_parse" else _openai_bad_request()
    target = (
        openai.resources.responses.Responses
        if resource == "responses"
        else openai.resources.chat.completions.Completions
    )
    client = OpenAI(posthog_client=private_client, api_key="test-key")
    call = (
        getattr(client.responses, method)
        if resource == "responses"
        else getattr(client.chat.completions, method)
    )
    request: Dict[str, Any] = (
        {
            "input": f"user prompt {CANARY}",
            "instructions": CANARY,
            "tools": [
                {
                    "type": "mcp",
                    "server_label": "docs",
                    "headers": {"Authorization": CANARY},
                }
            ],
        }
        if resource == "responses"
        else {
            "messages": [{"role": "user", "content": f"user prompt {CANARY}"}],
            "tools": [_function_tool()],
        }
    )

    with patch.object(target, method, side_effect=error):
        with pytest.raises(type(error)):
            call(model="gpt-4o", **request)

    _assert_no_canary(private_client)


_ANTHROPIC_CLIENT_COPIES: Dict[str, Callable[[Any], Any]] = {
    "original": lambda client: client,
    "copy": lambda client: client.copy(),
    "with_options": lambda client: client.with_options(timeout=5),
}


@pytest.mark.parametrize(
    "clone", _ANTHROPIC_CLIENT_COPIES.values(), ids=_ANTHROPIC_CLIENT_COPIES.keys()
)
def test_anthropic_privacy_mode_sends_no_content(
    private_client: Client, clone: Callable[[Any], Any]
) -> None:
    from posthog.ai.anthropic import Anthropic

    client = clone(Anthropic(api_key="test-key", posthog_client=private_client))

    with patch(
        "anthropic.resources.Messages.create", side_effect=_anthropic_bad_request()
    ):
        with pytest.raises(Exception):
            client.messages.create(
                model="claude-sonnet-4-5",
                max_tokens=16,
                system=CANARY,
                messages=[{"role": "user", "content": f"user prompt {CANARY}"}],
            )

    events = _assert_no_canary(private_client)
    assert (
        events[0]["properties"]["$ai_error"]
        == "BadRequestError: 400 invalid_request_error request_id=req_123"
    )


@pytest.mark.parametrize("method", ["generate_content", "embed_content"])
def test_gemini_privacy_mode_sends_no_content(
    private_client: Client, method: str
) -> None:
    google_genai = pytest.importorskip("google.genai")
    from posthog.ai.gemini import Client as GeminiClient

    error = (
        _validation_error() if method == "generate_content" else _gemini_client_error()
    )
    client = GeminiClient(api_key="test-key", posthog_client=private_client)

    with patch.object(google_genai.models.Models, method, side_effect=error):
        with pytest.raises(type(error)):
            getattr(client.models, method)(
                model="gemini-2.5-flash",
                contents=[f"user prompt {CANARY}"],
                posthog_privacy_mode=False,
            )

    _assert_no_canary(private_client)


def test_langchain_privacy_mode_sends_no_content_or_exception_event(
    private_client: Client,
) -> None:
    import uuid

    from langchain_core.exceptions import OutputParserException
    from langchain_core.messages import HumanMessage
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_core.runnables import RunnableLambda

    from posthog.ai.langchain import CallbackHandler

    callbacks = CallbackHandler(private_client)

    def failing_parser(_: Any) -> None:
        raise OutputParserException(
            f"Could not parse output: {CANARY}", llm_output=CANARY
        )

    chain = ChatPromptTemplate.from_messages([("user", CANARY)]) | RunnableLambda(
        failing_parser
    )
    with pytest.raises(OutputParserException):
        chain.invoke({}, config={"callbacks": [callbacks]})

    run_id = uuid.uuid4()
    callbacks.on_chat_model_start(
        {"kwargs": {"model_name": "gpt-4o"}},
        [[HumanMessage(content=CANARY)]],
        run_id=run_id,
        invocation_params={
            "tools": [
                _function_tool(),
                {"type": "mcp", "server_label": "docs", "headers": {"k": CANARY}},
            ]
        },
    )
    callbacks.on_llm_error(_openai_bad_request(), run_id=run_id)

    events = _assert_no_canary(private_client)
    assert "$exception" not in {event["event"] for event in events}
    errors = {event["properties"].get("$ai_error") for event in events}
    assert "OutputParserException" in errors


@pytest.fixture
def global_capture_send(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    import posthog

    for setting, value in {
        "default_client": None,
        "api_key": FAKE_TEST_API_KEY,
        "project_api_key": None,
        "send": True,
        "sync_mode": True,
        "disabled": False,
        "privacy_mode": False,
        "before_send": None,
        "enable_exception_autocapture": True,
    }.items():
        monkeypatch.setattr(posthog, setting, value)
    with patch_capture_send("client") as send:
        yield send
    if posthog.default_client and posthog.default_client.exception_capture:
        posthog.default_client.exception_capture.close()


def _failing_openai_call(posthog_client: Optional[Client] = None) -> Callable[[], None]:
    import openai

    from posthog.ai.openai import OpenAI

    client = OpenAI(posthog_client=posthog_client, api_key="test-key")

    def call() -> None:
        error = _openai_bad_request()
        with patch.object(
            openai.resources.chat.completions.Completions, "create", side_effect=error
        ):
            with pytest.raises(type(error)):
                client.chat.completions.create(
                    model="gpt-4o", messages=[{"role": "user", "content": CANARY}]
                )

    return call


def _failing_langchain_call(
    posthog_client: Optional[Client] = None,
) -> Callable[[], None]:
    import uuid

    from langchain_core.messages import HumanMessage

    from posthog.ai.langchain import CallbackHandler

    callbacks = CallbackHandler(posthog_client)

    def call() -> None:
        run_id = uuid.uuid4()
        callbacks.on_chat_model_start(
            {"kwargs": {"model_name": "gpt-4o"}},
            [[HumanMessage(content=CANARY)]],
            run_id=run_id,
        )
        callbacks.on_llm_error(_openai_bad_request(), run_id=run_id)

    return call


class _EventAllowlist(set):
    def __call__(self, event: dict[str, Any]) -> Optional[dict[str, Any]]:
        return event if event["event"] in self else None


@pytest.mark.parametrize(
    "client_is_supplied, client_is_replaced",
    [(False, False), (False, True), (True, True)],
    ids=["global_client", "replaced_client", "replaced_client_of_the_application"],
)
@pytest.mark.parametrize(
    "setting, value, sends_events",
    [
        ("privacy_mode", True, True),
        ("before_send", lambda event: {**event, "properties": {}}, True),
        ("before_send", _EventAllowlist(), False),
        ("disabled", True, False),
    ],
    ids=["privacy_mode", "before_send", "falsy_before_send", "disabled"],
)
@pytest.mark.parametrize(
    "build_call",
    [_failing_openai_call, _failing_langchain_call],
    ids=["openai", "langchain"],
)
def test_module_settings_apply_to_integrations_that_already_exist(
    build_call: Callable[[], Callable[[], None]],
    setting: str,
    value: Any,
    sends_events: bool,
    client_is_supplied: bool,
    client_is_replaced: bool,
    global_capture_send: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import posthog

    supplied = None
    if client_is_supplied:
        supplied = Client(FAKE_TEST_API_KEY, sync_mode=True)
        monkeypatch.setattr(posthog, "default_client", supplied)
    call = build_call(supplied)
    # Undone before the fixture closes the exception capture of the global client.
    with monkeypatch.context() as changed:
        if client_is_replaced:
            changed.setattr(posthog, "default_client", Client(FAKE_TEST_API_KEY))
        changed.setattr(posthog, setting, value)
        call()

    events = sent_events(global_capture_send)
    assert bool(events) is sends_events
    assert CANARY not in json.dumps(events, default=str)


def _capture_with_its_own_before_send(client: Client) -> None:
    client.before_send = lambda event: event
    client.capture("while global")


def _instrument_mcp_server(client: Client) -> None:
    from mcp.server import Server

    from posthog.mcp import instrument

    instrument(Server("a server"), client)


@pytest.mark.parametrize(
    "use_while_global",
    [
        _capture_with_its_own_before_send,
        lambda client: Prompts(client),
        _instrument_mcp_server,
    ],
    ids=["capture", "prompts", "mcp"],
)
def test_client_used_while_global_follows_module_settings_after_it_is_replaced(
    use_while_global: Callable[[Client], Any],
    global_capture_send: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import posthog

    client = Client(FAKE_TEST_API_KEY, sync_mode=True)
    monkeypatch.setattr(posthog, "default_client", client)
    use_while_global(client)
    global_capture_send.reset_mock()
    monkeypatch.setattr(posthog, "default_client", Client(FAKE_TEST_API_KEY))
    monkeypatch.setattr(posthog, "disabled", True)
    client.capture("after")

    assert not sent_events(global_capture_send)


def test_changing_module_before_send_reaches_integrations_that_already_exist(
    global_capture_send: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog

    monkeypatch.setattr(posthog, "before_send", lambda event: event)
    call = _failing_openai_call()
    monkeypatch.setattr(posthog, "before_send", lambda event: None)
    call()
    assert not sent_events(global_capture_send)

    monkeypatch.setattr(posthog, "before_send", None)
    call()
    assert sent_events(global_capture_send)


@pytest.mark.parametrize(
    "first_before_send, next_client, sends_events",
    [
        (lambda event: None, (FAKE_TEST_API_KEY,), False),
        (lambda event: None, ("phc_another_project",), False),
        (None, ("phc_another_project",), True),
        (None, (FAKE_TEST_API_KEY, "https://proxy.example.com"), True),
        # The next module-level call creates the next client.
        (None, None, True),
    ],
    ids=[
        "same_project",
        "another_project",
        "another_project_without_a_first",
        "another_host_without_a_first",
        "no_next_client_yet",
    ],
)
def test_replaced_client_does_not_take_the_before_send_of_the_next_one(
    first_before_send: Any,
    next_client: Optional[tuple[str, ...]],
    sends_events: bool,
    global_capture_send: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import posthog

    monkeypatch.setattr(posthog, "before_send", first_before_send)
    call = _failing_openai_call()
    # Undone before the fixture closes the exception capture of the global client.
    with monkeypatch.context() as changed:
        changed.setattr(posthog, "default_client", next_client and Client(*next_client))
        changed.setattr(
            posthog, "before_send", lambda event: {**event, "event": "next project"}
        )
        call()

    events = sent_events(global_capture_send)
    assert bool(events) is sends_events
    assert "next project" not in {event["event"] for event in events}


def test_replaced_client_keeps_its_module_before_send_until_the_client_clears_it(
    global_capture_send: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog

    monkeypatch.setattr(posthog, "before_send", lambda event: None)
    client = posthog.setup()
    with monkeypatch.context() as changed:
        changed.setattr(posthog, "default_client", None)
        changed.setattr(posthog, "before_send", None)
        client.capture("an event")
        with patch.object(client, "before_send", wraps=client.before_send) as spy:
            client.capture("an event")
        spy.assert_called_once()
        with patch.object(client, "before_send", None):
            pass
        client.capture("an event")
        assert not sent_events(global_capture_send)

        client.before_send = None
        client.capture("an event")
        assert sent_events(global_capture_send)


@pytest.mark.parametrize(
    "module_name, setting, module_value, client_value",
    [
        ("posthog.client", "before_send", None, lambda event: None),
        ("posthog.ai.utils", "privacy_mode", False, True),
    ],
    ids=["before_send", "privacy_mode"],
)
def test_setting_that_moves_to_the_client_during_a_capture_still_applies(
    module_name: str,
    setting: str,
    module_value: Any,
    client_value: Any,
    global_capture_send: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import posthog

    call = _failing_openai_call()
    client = posthog.default_client

    # Runs between the read of the client's own setting and the read of the module's.
    def move_the_setting(_client: Any) -> bool:
        setattr(client, setting, client_value)
        setattr(posthog, setting, module_value)
        return True

    monkeypatch.setattr(posthog, setting, client_value)
    # It makes the same check before the client reads the callback.
    monkeypatch.setattr("posthog.client._disabled_by_module", lambda _client: False)
    monkeypatch.setattr(f"{module_name}._follows_module_settings", move_the_setting)
    call()

    assert CANARY not in json.dumps(sent_events(global_capture_send), default=str)


def test_module_disabled_stops_every_event_of_the_global_client(
    global_capture_send: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog

    client = posthog.setup()
    monkeypatch.setattr(posthog, "disabled", True)
    with patch("posthog.client.flags") as flags:
        client.capture("an event", distinct_id="a user", send_feature_flags=True)
    client.capture_exception(ValueError(CANARY))

    flags.assert_not_called()
    assert not sent_events(global_capture_send)


def test_module_before_send_applies_again_after_the_global_client_drops_its_own(
    global_capture_send: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog

    monkeypatch.setattr(posthog, "before_send", lambda event: None)
    call = _failing_openai_call()
    client = posthog.default_client
    assert client is not None
    client.before_send = lambda event: event
    call()
    assert sent_events(global_capture_send)

    global_capture_send.reset_mock()
    client.before_send = None
    call()
    assert not sent_events(global_capture_send)

    with patch.object(client, "before_send", lambda event: event):
        call()
    assert sent_events(global_capture_send)

    global_capture_send.reset_mock()
    call()
    assert not sent_events(global_capture_send)


def _without_properties(event: dict[str, Any]) -> dict[str, Any]:
    return {**event, "properties": {}}


def test_before_send_put_back_on_the_global_client_still_applies(
    global_capture_send: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog

    monkeypatch.setattr(posthog, "before_send", _without_properties)
    call = _failing_openai_call()
    client = posthog.default_client
    assert client is not None
    saved = client.before_send
    client.before_send = lambda event: None
    monkeypatch.setattr(posthog, "before_send", None)
    call()
    assert not sent_events(global_capture_send)

    client.before_send = saved
    call()
    events = sent_events(global_capture_send)
    assert events
    assert CANARY not in json.dumps(events, default=str)


def test_langchain_event_is_private_after_before_send_turns_privacy_mode_on(
    global_capture_send: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    import posthog
    from posthog.ai.langchain import CallbackHandler

    def turn_privacy_mode_on(event: dict[str, Any]) -> Optional[dict[str, Any]]:
        if event["event"] != "$exception":
            return event
        monkeypatch.setattr(posthog, "privacy_mode", True)
        return None

    monkeypatch.setattr(posthog, "before_send", turn_privacy_mode_on)
    _failing_langchain_call()()
    monkeypatch.setattr(posthog, "privacy_mode", False)
    callbacks, run_id = CallbackHandler(), uuid.uuid4()
    callbacks.on_chain_start({}, {"question": CANARY}, run_id=run_id, name="chain")
    callbacks.on_chain_error(_openai_bad_request(), run_id=run_id)

    events = sent_events(global_capture_send)
    assert {"$ai_generation", "$ai_trace"} <= {event["event"] for event in events}
    assert CANARY not in json.dumps(events, default=str)


@pytest.mark.parametrize(
    "integration", ["PostHogTraceExporter", "PostHogSpanProcessor"]
)
def test_otel_follows_the_module_privacy_mode_after_its_global_client_is_replaced(
    integration: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog
    from posthog.ai import otel
    from posthog.ai.otel._privacy import _otel_privacy_mode_enabled

    client = Client(FAKE_TEST_API_KEY, sync_mode=True)
    monkeypatch.setattr(posthog, "default_client", client)
    built = getattr(otel, integration)(api_key=FAKE_TEST_API_KEY, client=client)
    monkeypatch.setattr(posthog, "default_client", None)
    monkeypatch.setattr(posthog, "privacy_mode", True)

    assert _otel_privacy_mode_enabled(False, built._client) is True
    built.shutdown()


@pytest.mark.parametrize(
    "client_privacy_mode, private",
    [(False, False), (True, True), ("true", True)],
    ids=["off", "on", "on_from_an_environment_variable"],
)
def test_otel_uses_the_privacy_mode_of_the_supplied_client(
    client_privacy_mode: Any, private: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import posthog
    from posthog.ai.otel import _privacy

    client = Client(FAKE_TEST_API_KEY, privacy_mode=client_privacy_mode, sync_mode=True)
    client._was_global = True
    replacement = Client(FAKE_TEST_API_KEY, privacy_mode=True, sync_mode=True)
    monkeypatch.setattr(posthog, "privacy_mode", False)
    monkeypatch.setattr(posthog, "default_client", replacement)

    assert _privacy._otel_privacy_mode_enabled(False, client) is private


@pytest.mark.parametrize(
    "first_before_send, sends_events",
    [(None, True), (lambda event: None, False)],
    ids=["without_a_first", "keeps_the_first"],
)
def test_ai_events_ignore_a_module_before_send_that_is_not_callable(
    first_before_send: Any,
    sends_events: bool,
    global_capture_send: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import posthog

    monkeypatch.setattr(posthog, "before_send", first_before_send)
    call = _failing_openai_call()
    monkeypatch.setattr(posthog, "before_send", "app.hooks.before_send")
    call()

    assert bool(sent_events(global_capture_send)) is sends_events
    # A log handler that calls the SDK would log this again for each event.
    assert "before_send is not callable" not in caplog.text


@pytest.mark.parametrize(
    "client_is_global, client_settings, module_settings, sends_content",
    [
        (True, {"privacy_mode": True}, {"privacy_mode": False}, False),
        (
            True,
            {"before_send": _without_properties},
            {"before_send": lambda event: event},
            False,
        ),
        (False, {}, {"privacy_mode": True}, True),
        (False, {}, {"before_send": _without_properties}, True),
        (False, {}, {"disabled": True}, True),
    ],
    ids=[
        "private_global_client",
        "global_client_with_before_send",
        "separate_client_privacy_mode",
        "separate_client_before_send",
        "separate_client_disabled",
    ],
)
def test_module_settings_do_not_override_a_supplied_client(
    client_is_global: bool,
    client_settings: dict[str, Any],
    module_settings: dict[str, Any],
    sends_content: bool,
    global_capture_send: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import posthog

    client = Client(FAKE_TEST_API_KEY, sync_mode=True, **client_settings)
    if client_is_global:
        monkeypatch.setattr(posthog, "default_client", client)
    for name, value in module_settings.items():
        monkeypatch.setattr(posthog, name, value)

    call = _failing_openai_call(client)
    # A setting that the first event changes on the client shows in the second.
    call()
    call()

    events = sent_events(global_capture_send)
    assert len(events) > 1
    assert {CANARY in json.dumps(event, default=str) for event in events} == {
        sends_content
    }


def test_openai_agents_privacy_mode_sends_no_content(private_client: Client) -> None:
    pytest.importorskip("agents")
    from agents.tracing.span_data import (
        FunctionSpanData,
        GenerationSpanData,
        SpeechSpanData,
        TranscriptionSpanData,
    )

    from posthog.ai.openai_agents import PostHogTracingProcessor

    processor = PostHogTracingProcessor(client=private_client, distinct_id="user")
    trace = MagicMock(
        trace_id="trace_1", group_id=None, metadata={"customer_note": CANARY}
    )
    trace.name = "workflow"
    processor.on_trace_start(trace)

    span_datas = [
        GenerationSpanData(
            input=[{"role": "user", "content": CANARY}],
            output=[{"role": "assistant", "content": CANARY}],
            model="gpt-4o",
        ),
        FunctionSpanData(name="lookup", input=CANARY, output=CANARY),
        TranscriptionSpanData(
            input="AAAA",
            input_format="pcm",
            output=CANARY,
            model="gpt-4o-transcribe",
            model_config={"prompt": CANARY, "language": "en"},
        ),
        SpeechSpanData(
            input=CANARY,
            output=None,
            output_format="pcm",
            model="gpt-4o-mini-tts",
            model_config={"instructions": CANARY, "voice": "alloy"},
        ),
    ]
    for index, span_data in enumerate(span_datas):
        span = MagicMock(
            trace_id="trace_1",
            span_id=f"span_{index}",
            parent_id=None,
            started_at=None,
            ended_at=None,
            span_data=span_data,
            error={"message": f"Tool failed: {CANARY}", "data": {"detail": CANARY}},
        )
        processor.on_span_start(span)
        processor.on_span_end(span)
    processor.on_trace_end(trace)

    events = _assert_no_canary(private_client)
    audio_configs = [
        event["properties"]["model_config"]
        for event in events
        if "model_config" in event["properties"]
    ]
    assert audio_configs == [
        {"prompt": None, "language": "en"},
        {"instructions": None, "voice": "alloy"},
    ]


_KEPT_OTEL_ATTRIBUTES: Dict[str, Any] = {
    "gen_ai.request.model": "gpt-4o",
    "gen_ai.usage.input_tokens": 3,
    "gen_ai.tool.definitions": '[{"name": "lookup"}]',
    "llm.request.functions.0.name": "lookup",
    "ai.prompt.tools": ('{"name": "lookup"}',),
    "ai.prompt.toolChoice": '{"type": "auto"}',
    "gen_ai.prompt.name": "support-reply",
    "gen_ai.prompt.version": "3",
}


_MCP_OTEL_TOOL = {
    "type": "mcp",
    "server_label": "docs",
    "headers": {"Authorization": CANARY},
    "authorization": CANARY,
}

_VERCEL_MCP_OTEL_TOOL = {
    "type": "provider",
    "id": "openai.mcp",
    "name": "docs",
    "args": {"serverUrl": "https://mcp.example.com", "authorization": CANARY},
}

_MCP_OTEL_TOOL_ATTRIBUTES: Dict[str, Any] = {
    "ai.prompt.tools": (
        '{"name": "lookup"}',
        json.dumps(_MCP_OTEL_TOOL),
        json.dumps(_VERCEL_MCP_OTEL_TOOL),
    ),
    "llm.tools.0.tool.json_schema": json.dumps(_MCP_OTEL_TOOL),
    "llm.tools.1.tool.json_schema": f"not json {CANARY}",
}

_REDACTED_MCP_OTEL_TOOL = json.dumps(
    {
        **_MCP_OTEL_TOOL,
        "headers": _REDACTED_MCP_CREDENTIAL,
        "authorization": _REDACTED_MCP_CREDENTIAL,
    }
)

_REDACTED_MCP_OTEL_TOOL_ATTRIBUTES: Dict[str, Any] = {
    "ai.prompt.tools": (
        '{"name": "lookup"}',
        _REDACTED_MCP_OTEL_TOOL,
        json.dumps(
            {
                **_VERCEL_MCP_OTEL_TOOL,
                "args": {
                    "serverUrl": "https://mcp.example.com",
                    "authorization": _REDACTED_MCP_CREDENTIAL,
                },
            }
        ),
    ),
    "llm.tools.0.tool.json_schema": _REDACTED_MCP_OTEL_TOOL,
}


def _emit_canary_span(provider: Any, provider_metadata: str) -> None:
    from opentelemetry.trace import Status, StatusCode

    tracer = provider.get_tracer("test")
    content_attributes = {
        "gen_ai.input.messages": json.dumps([{"role": "user", "content": CANARY}]),
        "gen_ai.output.messages": CANARY,
        "gen_ai.system_instructions": CANARY,
        "gen_ai.tool.call.arguments": CANARY,
        "gen_ai.tool.call.result": CANARY,
        "gen_ai.prompt.0.content": CANARY,
        "gen_ai.completion.0.content": CANARY,
        "traceloop.entity.input": CANARY,
        "traceloop.entity.output": CANARY,
        "ai.prompt": CANARY,
        "ai.prompt.messages": CANARY,
        "ai.response.text": CANARY,
        "ai.response.object": CANARY,
        "ai.response.toolCalls": CANARY,
        "ai.response.reasoning": CANARY,
        "ai.toolCall.args": CANARY,
        "ai.toolCall.result": CANARY,
        "ai.value": CANARY,
        "ai.values": [CANARY],
        "pydantic_ai.all_messages": CANARY,
        "final_result": CANARY,
        "tool_arguments": CANARY,
        "tool_response": CANARY,
        "request_data": CANARY,
        "response_data": CANARY,
        "anthropic.tool_result.content": CANARY,
        "events": CANARY,
        "error.message": CANARY,
        "input.value": CANARY,
        "output.value": CANARY,
        "llm.input_messages.0.message.content": CANARY,
        "llm.output_messages.0.message.content": CANARY,
        "llm.choices.0.completion.text": CANARY,
        "llm.function_call": CANARY,
        "llm.invocation_parameters": json.dumps({"instructions": CANARY}),
        "llm.prompt_template.template": CANARY,
        "llm.prompt_template.variables": CANARY,
        "embedding.embeddings.0.embedding.text": CANARY,
        "embedding.embeddings.0.embedding.vector": (0.12, 0.34),
        "llm.prompts": CANARY,
        "llm.input_messages": CANARY,
        "ai.request.text": CANARY,
        "ai.documents": CANARY,
        "ai.response.reasoningDetails": CANARY,
        "ai.response.files": CANARY,
        "ai.decision.state": CANARY,
        "ai.decision.questions": CANARY,
        "ai.decision.answers": CANARY,
        "ai.embedding": CANARY,
        "ai.embeddings": CANARY,
        "gen_ai.prompt.variable.customer": CANARY,
        "gen_ai.retrieval.documents": CANARY,
        "gen_ai.retrieval.query.text": CANARY,
        "gen_ai.memory.query.text": CANARY,
        "gen_ai.memory.records": CANARY,
        "gen_ai.evaluation.explanation": CANARY,
        "gen_ai.task.input": CANARY,
        "gen_ai.task.output": CANARY,
        "gen_ai.guardrail.input": CANARY,
        "gen_ai.guardrail.output": CANARY,
        "gen_ai.guardrail.error.message": CANARY,
        "gen_ai.response.revised_prompt": CANARY,
        "mcp.response.value": CANARY,
        "traceloop.prompt.template": CANARY,
        "traceloop.prompt.template_variables.customer": CANARY,
        "db.marqo.search.query": CANARY,
        "db.chroma.query.where_document": CANARY,
        "llm.completions.0.content": CANARY,
        "retrieval.documents.0.document.content": CANARY,
        "retrieval.documents.0.document.metadata": CANARY,
        "reranker.query": CANARY,
        "reranker.input_documents.0.document.content": CANARY,
        "reranker.output_documents.0.document.content": CANARY,
        "input.images.0.image.url": CANARY,
        "output.images.0.image.url": CANARY,
        "model_request_parameters": CANARY,
        "inputs": CANARY,
        "prompt": CANARY,
        "langfuse.trace.input": CANARY,
        "langfuse.trace.output": CANARY,
        "langfuse.observation.input": CANARY,
        "langfuse.observation.output": CANARY,
        "langfuse.observation.status_message": CANARY,
        "langfuse.experiment.item.expected_output": CANARY,
        "mastra.agent_run.input": CANARY,
        "mastra.agent_run.output": CANARY,
    }
    with tracer.start_as_current_span(
        "gen_ai.chat",
        attributes={
            **_KEPT_OTEL_ATTRIBUTES,
            **_MCP_OTEL_TOOL_ATTRIBUTES,
            **content_attributes,
            "ai.response.providerMetadata": provider_metadata,
        },
    ) as span:
        span.add_event("gen_ai.content.prompt", {"gen_ai.prompt": CANARY})
        span.record_exception(ValueError(CANARY))
        span.set_status(Status(StatusCode.ERROR, CANARY))


def _export_spans(
    integration: str, options: Dict[str, Any], emit: Callable[[Any], None]
) -> List[Any]:
    from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    from posthog.ai.otel import PostHogSpanProcessor, PostHogTraceExporter

    exported: List[ReadableSpan] = []
    provider = TracerProvider()
    with (
        patch("posthog.ai.otel.processor.OTLPSpanExporter"),
        patch("posthog.ai.otel.processor.BatchSpanProcessor") as batch,
        patch("posthog.ai.otel.exporter.OTLPSpanExporter") as otlp,
    ):
        batch.return_value.on_end.side_effect = exported.append
        otlp.return_value.export.side_effect = exported.extend
        if integration == "processor":
            provider.add_span_processor(
                PostHogSpanProcessor(api_key="phc_test", **options)
            )
        else:
            provider.add_span_processor(
                SimpleSpanProcessor(PostHogTraceExporter(api_key="phc_test", **options))
            )
        emit(provider)
    return exported


@pytest.mark.parametrize(
    "provider_metadata, kept_provider_metadata",
    [
        (
            json.dumps(
                {
                    "gateway": {"cost": 0.0012, "routing": CANARY},
                    "google": {"groundingMetadata": CANARY},
                }
            ),
            {"ai.response.providerMetadata": '{"gateway":{"cost":0.0012}}'},
        ),
        (json.dumps({"google": {"groundingMetadata": CANARY}}), {}),
        (f"not json {CANARY}", {}),
    ],
    ids=["gateway_cost", "no_gateway_cost", "unparseable"],
)
@pytest.mark.parametrize("integration", ["processor", "exporter"])
@pytest.mark.parametrize(
    "privacy_source", ["option", "client", "module", "module_for_global_client"]
)
def test_otel_privacy_mode_sends_no_content(
    integration: str,
    privacy_source: str,
    provider_metadata: str,
    kept_provider_metadata: Dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    import posthog
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans

    clients = {
        "client": Client(FAKE_TEST_API_KEY, privacy_mode=True),
        "module_for_global_client": Client(FAKE_TEST_API_KEY),
    }
    monkeypatch.setattr(posthog, "privacy_mode", False)
    monkeypatch.setattr(posthog, "default_client", clients["module_for_global_client"])
    options: Dict[str, Any] = {
        "privacy_mode": privacy_source == "option",
        "client": clients.get(privacy_source),
    }

    def emit(provider: Any) -> None:
        # Set after the integration exists, so that a value read at creation fails.
        monkeypatch.setattr(
            posthog, "privacy_mode", privacy_source.startswith("module")
        )
        _emit_canary_span(provider, provider_metadata)

    [span] = _export_spans(integration, options, emit)

    assert CANARY.encode() not in encode_spans([span]).SerializeToString()
    assert dict(span.attributes or {}) == {
        **_KEPT_OTEL_ATTRIBUTES,
        **_REDACTED_MCP_OTEL_TOOL_ATTRIBUTES,
        **kept_provider_metadata,
    }
    [exception_event] = span.events
    assert exception_event.name == "exception"
    exception_attributes = dict(exception_event.attributes or {})
    assert exception_attributes["exception.type"] == "ValueError"
    assert set(exception_attributes) <= {"exception.type", "exception.escaped"}
    assert span.status.is_ok is False
    assert span.status.description is None


@pytest.mark.parametrize(
    "separate_client", [False, True], ids=["no_client", "separate_client"]
)
@pytest.mark.parametrize("integration", ["processor", "exporter"])
def test_otel_masks_mcp_credentials_without_privacy_mode(
    integration: str, separate_client: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    import posthog
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans

    # A client that isn't the global client ignores the module setting.
    monkeypatch.setattr(posthog, "privacy_mode", separate_client)
    monkeypatch.setattr(posthog, "default_client", Client(FAKE_TEST_API_KEY))
    options = {
        "privacy_mode": False,
        "client": Client(FAKE_TEST_API_KEY) if separate_client else None,
    }
    attributes = {
        **_KEPT_OTEL_ATTRIBUTES,
        **_MCP_OTEL_TOOL_ATTRIBUTES,
        "gen_ai.input.messages": "user prompt",
    }

    def emit(provider: Any) -> None:
        with provider.get_tracer("test").start_as_current_span(
            "gen_ai.chat", attributes=attributes
        ):
            pass

    [span] = _export_spans(integration, options, emit)

    encode_spans([span])
    assert dict(span.attributes or {}) == {
        **attributes,
        **_REDACTED_MCP_OTEL_TOOL_ATTRIBUTES,
        "llm.tools.1.tool.json_schema": f"not json {CANARY}",
    }


@pytest.mark.parametrize("integration", ["processor", "exporter"])
def test_otel_masks_mcp_server_and_gemini_tool_credentials(
    integration: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    # Spans can come from instrumentation in a process that never imported google-genai.
    monkeypatch.setattr("posthog.ai.utils._gemini_tool_class", lambda: None)
    mcp_server_tool = {
        "type": "mcp_server",
        "name": "docs",
        "url": "https://mcp.example.com",
        "headers": {"Authorization": CANARY},
    }
    gemini_tool = {"googleMaps": {"authConfig": {"apiKey": CANARY}}}

    def emit(provider: Any) -> None:
        with provider.get_tracer("test").start_as_current_span(
            "gen_ai.chat",
            attributes={
                "ai.prompt.tools": (
                    json.dumps(mcp_server_tool),
                    json.dumps(gemini_tool),
                )
            },
        ):
            pass

    [span] = _export_spans(integration, {"privacy_mode": False}, emit)

    assert [json.loads(tool) for tool in span.attributes["ai.prompt.tools"]] == [
        {**mcp_server_tool, "headers": _REDACTED_MCP_CREDENTIAL},
        {"googleMaps": {"authConfig": _REDACTED_MCP_CREDENTIAL}},
    ]


@pytest.mark.parametrize("integration", ["processor", "exporter"])
def test_otel_keeps_the_span_when_a_tool_definition_cannot_be_redacted(
    integration: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")

    def unreadable(tool: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr("posthog.ai.utils._redact_mcp_tool", unreadable)
    tool = {"type": "mcp_server", "headers": {"Authorization": CANARY}}

    def emit(provider: Any) -> None:
        with provider.get_tracer("test").start_as_current_span(
            "gen_ai.chat", attributes={"ai.prompt.tools": json.dumps(tool)}
        ):
            pass

    [span] = _export_spans(integration, {"privacy_mode": False}, emit)

    assert json.loads(span.attributes["ai.prompt.tools"]) == {"type": "mcp_server"}


@pytest.mark.parametrize("privacy_mode", [True, False])
def test_otel_redacted_span_keeps_counts_dropped_by_span_limits(
    privacy_mode: bool,
) -> None:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from opentelemetry.sdk.trace import SpanLimits, TracerProvider
    from opentelemetry.trace import Link

    from posthog.ai.otel import PostHogTraceExporter

    tracer = TracerProvider(
        span_limits=SpanLimits(max_attributes=2, max_events=1, max_links=1)
    ).get_tracer("test")
    linked = [Link(tracer.start_span("linked").get_span_context()) for _ in range(3)]
    # The limit evicts the oldest attributes, so the MCP tools go last to survive it.
    span = tracer.start_span(
        "gen_ai.chat",
        attributes={
            "gen_ai.input.messages": "user prompt",
            "gen_ai.request.model": "gpt-4o",
            "ai.prompt.tools": json.dumps(_MCP_OTEL_TOOL),
        },
        links=linked,
    )
    span.add_event("first")
    # Privacy mode keeps exception events, and opentelemetry-sdk < 1.22 reports 0
    # dropped events for a span left with none.
    span.record_exception(ValueError(CANARY))
    span.end()

    with patch("posthog.ai.otel.exporter.OTLPSpanExporter") as otlp:
        PostHogTraceExporter(api_key="phc_test", privacy_mode=privacy_mode).export(
            [span]
        )

    [[exported]] = otlp.return_value.export.call_args.args
    assert exported is not span
    assert exported.dropped_attributes == 1
    assert exported.dropped_events == 1
    assert exported.dropped_links == 2


@pytest.mark.parametrize("privacy_mode", [True, False])
def test_otel_exporter_drops_only_the_span_that_fails_redaction(
    privacy_mode: bool,
) -> None:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from opentelemetry.sdk.trace import TracerProvider

    from posthog.ai.otel import PostHogTraceExporter

    tracer = TracerProvider().get_tracer("test")
    broken = tracer.start_span(
        "gen_ai.chat", attributes={"ai.prompt.tools": json.dumps(_MCP_OTEL_TOOL)}
    )
    healthy = tracer.start_span(
        "gen_ai.chat", attributes={"gen_ai.request.model": "gpt-4o"}
    )
    broken.end()
    healthy.end()

    with (
        patch("posthog.ai.otel.exporter.OTLPSpanExporter") as otlp,
        # Deeply nested JSON raises RecursionError while parsing on some Python versions.
        patch(
            "posthog.ai.otel._privacy._redact_mcp_tool_or_stub",
            side_effect=RecursionError,
        ),
    ):
        PostHogTraceExporter(api_key="phc_test", privacy_mode=privacy_mode).export(
            [broken, healthy]
        )

    [spans] = otlp.return_value.export.call_args.args
    assert [dict(span.attributes or {}) for span in spans] == [
        {"gen_ai.request.model": "gpt-4o"}
    ]
