"""Unit tests for the MCP analytics core pipeline (Milestone 1, no server)."""

import base64
from typing import Optional
import copy
import json
import random
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest
from freezegun import freeze_time

from posthog.mcp.constants import (
    POSTHOG_MCP_ANALYTICS_SOURCE,
    PostHogMCPAnalyticsEvent,
    PostHogMCPAnalyticsProperty,
)
import posthog.mcp._sanitization as sanitization
from posthog.mcp._event_types import MCPAnalyticsEventType
from posthog.mcp._exceptions import capture_exception
from posthog.mcp._ids import deterministic_prefixed_id, new_prefixed_id
from posthog.mcp._posthog_events import build_posthog_capture_events
from posthog.mcp._sanitization import (
    build_captured_mcp_parameters,
    redact_pii,
    sanitize_captured_value,
    sanitize_event,
)
from posthog.capture_event import _to_v1_event
from posthog.client import Client
from posthog.mcp._sink import McpCaptureOptions, McpEventSink, process_mcp_event
from posthog.test.capture_helpers import patch_capture_send, sent_events
from posthog.mcp._truncation import (
    MAX_EVENT_BYTES,
    _MAX_USER_INTENT_LENGTH,
    normalize,
    truncate_event,
    truncate_text,
)
from posthog.mcp import McpAnalytics, _NoopAnalytics
from posthog.mcp._instrumentation import (
    _maybe_emit_initialize,
    record_feedback,
    record_initialize,
    record_input_required,
    record_missing_capability,
    record_resource_request,
    record_tool_call,
    record_tools_list,
)
from posthog.mcp._internal import MCPAnalyticsData, set_server_tracking_data
from posthog.mcp.logger import set_logger
from posthog.mcp.session import ResolvedSession
from posthog.mcp.types import FeedbackReport, MCPAnalyticsOptions, UserIdentity
from posthog.test.mcp._helpers import (
    FakeClient,
    flush_background,
    guards_super_linear_work,
)

# --- ids ---------------------------------------------------------------------


def test_new_prefixed_id_shape():
    sid = new_prefixed_id("ses")
    assert sid.startswith("ses_")
    # uuid7 string form: 8-4-4-4-12
    uuid_part = sid[len("ses_") :]
    assert len(uuid_part.split("-")) == 5
    assert uuid_part[14] == "7"  # version nibble


def test_new_prefixed_id_unique_and_time_ordered():
    with freeze_time("2026-11-25 12:00:00") as clock:
        first = [new_prefixed_id("evt") for _ in range(25)]
        clock.tick(timedelta(milliseconds=1))
        second = [new_prefixed_id("evt") for _ in range(25)]
    assert len(set(first + second)) == 50  # unique
    # uuidv7 is time-ordered across milliseconds: every id minted later sorts after earlier ones
    assert max(first) < min(second)


def test_deterministic_prefixed_id_is_stable():
    a = deterministic_prefixed_id("ses", "mcp-session-123")
    b = deterministic_prefixed_id("ses", "mcp-session-123")
    c = deterministic_prefixed_id("ses", "other")
    assert a == b
    assert a != c
    assert a.startswith("ses_")
    assert len(a[len("ses_") :]) == 32  # two 16-char fnv1a halves


# --- sanitization ------------------------------------------------------------


def test_sanitize_redacts_posthog_token():
    out = sanitize_captured_value("my key is phx_abcdefghijklmnopqrstuvwxyz123 ok")
    assert "phx_" not in out
    assert "[redacted]" in out


def test_sanitize_redacts_sensitive_keys():
    out = sanitize_captured_value(
        {"authorization": "Bearer x", "api_key": "k", "safe": "keep"}
    )
    assert out["authorization"] == "[redacted]"
    assert out["api_key"] == "[redacted]"
    assert out["safe"] == "keep"


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param(
            '{"user":"ada","password":"hunter2"}',
            '{"user":"ada","password":"[redacted]"}',
            id="string",
        ),
        pytest.param(
            '{\n  "Password" : "hun\\"ter2",\n  "n": 1\n}',
            '{\n  "Password" : "[redacted]",\n  "n": 1\n}',
            id="escaped quote and spacing",
        ),
        pytest.param('{"api_key":12345}', '{"api_key":"[redacted]"}', id="number"),
        pytest.param(
            '{"access-token":true}', '{"access-token":"[redacted]"}', id="boolean"
        ),
        pytest.param(
            '{"refresh_token":"abcdefgh',
            '{"refresh_token":"[redacted]"',
            id="cut off at the end of the text",
        ),
        pytest.param(
            '{"private_key":"abc\\',
            '{"private_key":"[redacted]"',
            id="cut off after an escape",
        ),
        pytest.param(
            '{"Authorization":["Bearer x"]}',
            '{"Authorization":"[redacted]"}',
            id="array",
        ),
        pytest.param(
            '{"cookie": [\n  "a=1",\n  "b=2"\n]}',
            '{"cookie": "[redacted]"}',
            id="indented array",
        ),
        pytest.param(
            '{"set-cookie":["a=1","b=2',
            '{"set-cookie":"[redacted]"',
            id="array cut off",
        ),
        pytest.param(
            'retry failed: "token": "abc"',
            'retry failed: "token": "[redacted]"',
            id="inside prose",
        ),
        pytest.param(
            '"token": "abc\nnext "line"',
            '"token": "[redacted]"\nnext "line"',
            id="unclosed in prose stops at the line",
        ),
        pytest.param(
            '{"pass\\u0077ord":"hunter2"}',
            '{"pass\\u0077ord":"[redacted]"}',
            id="escaped key",
        ),
        pytest.param(
            '        credentials = {"password": "hunter2", "account": "reader"}',
            '        credentials = {"password": "[redacted]", "account": "reader"}',
            id="source line",
        ),
        pytest.param(
            '{"password_hint":"pet"}',
            '{"password_hint":"pet"}',
            id="key only contains a sensitive word",
        ),
        pytest.param('{"token":null}', '{"token":null}', id="null"),
        pytest.param(
            '{"secret":{"v":"x"}}',
            '{"secret":{"v":"x"}}',
            id="out of scope: nested object",
        ),
        pytest.param(
            '{"body":"{\\"password\\":\\"x\\"}"}',
            '{"body":"{\\"password\\":\\"x\\"}"}',
            id="out of scope: JSON inside a JSON string",
        ),
    ],
)
def test_sanitize_redacts_sensitive_json_members_inside_strings(value, expected):
    assert sanitize_captured_value(value) == expected


@guards_super_linear_work
@pytest.mark.parametrize(
    "value",
    [
        pytest.param('{"note":[' + "1" * 40 + "!", id="digits"),
        pytest.param('{"note":[' + "1 " * 40 + "!", id="spaced digits"),
        pytest.param('{"note":[' + "1," * 20_000 + "!", id="long array"),
        pytest.param('\\"' * 128_000, id="escaped quotes"),
        pytest.param(json.dumps('"' * 128_000), id="JSON-encoded quotes"),
    ],
)
def test_json_member_redaction_runs_in_linear_time_on_adversarial_text(value):
    assert sanitize_captured_value(value) == value


# The pattern posthog-go and posthog-rs match JSON members with (with every
# array item after the first needing its comma), run on Python's re. The SDK's
# scanner must find exactly its members, only without its quadratic retries. The
# one addition is the start of a bare value at the end of the text, which a scan
# cut off mid-array has to read as the array still running.
_JSON_STRING_ORACLE = r'"(?:[^"\\\n]|\\.)*(?:"|\\?(?m:$))'
_JSON_SCALAR_ORACLE = _JSON_STRING_ORACLE + r"|-?\d[\d.eE+-]*|true|false"
_JSON_ITEM_ORACLE = r"(?:" + _JSON_SCALAR_ORACLE + r"|null)\s*"
_JSON_MEMBER_ORACLE = re.compile(
    r'("((?:[^"\\\n]|\\.)*)"\s*:\s*)(?:'
    + _JSON_SCALAR_ORACLE
    + r"|\[\s*(?:"
    + _JSON_ITEM_ORACLE
    + r"(?:,\s*"
    + _JSON_ITEM_ORACLE
    + r")*(?:,\s*)?)?(?:\]|(?:t(?:ru?)?|f(?:a(?:ls?)?)?|n(?:ul?)?|-)?$))"
)


def test_json_member_scan_finds_what_the_reference_pattern_finds(monkeypatch):
    monkeypatch.setattr(sanitization, "_should_redact_key", lambda key: True)
    rng = random.Random(1223)
    alphabet = ['"', '"', "\\", ":", ",", "[", "]", " ", "\n", "1", "-", "e", "x"]
    words = [
        "true",
        "false",
        "null",
        "tru",
        "fa",
        "nul",
        '"k"',
        '"k": ',
        "[1, 2]",
        '\\"',
    ]
    texts = [
        "".join(rng.choice(alphabet + words) for _ in range(rng.randrange(16)))
        for _ in range(30_000)
    ]
    for text in texts:
        expected = _JSON_MEMBER_ORACLE.sub(
            lambda member: member.group(1) + '"[redacted]"', text
        )
        assert sanitization._redact_json_members(text) == expected, repr(text)


@pytest.mark.parametrize(
    "array",
    [
        pytest.param(["hunter2"] + [True] * 801, id="cut inside true"),
        pytest.param(["hunter2999"] + [-12] * 900, id="cut after a minus sign"),
        pytest.param(["hunter2"] + [None] * 801, id="cut inside null"),
    ],
)
def test_a_sensitive_array_stays_redacted_when_the_cuts_end_inside_a_literal(array):
    text = json.dumps({"token": array}, separators=(",", ":"))
    for cut in (2048, 3072):
        assert "hunter2" not in sanitization._redact_json_members(text[:cut])
    assert "hunter2" not in _captured_intent(text)


_PEM_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7M\n"
    "-----END RSA PRIVATE KEY-----"
)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_PEM_KEY, id="alone"),
        pytest.param(f"my key is {_PEM_KEY} thanks", id="in prose"),
        pytest.param(f"{_PEM_KEY[:-30]}", id="without its footer"),
    ],
)
def test_a_pem_private_key_is_redacted_in_free_text(text):
    captured = sanitize_captured_value(text)
    assert "MIIEowIBAAKCAQEA" not in captured
    assert "PRIVATE KEY" not in captured


def test_a_pem_private_key_longer_than_the_scan_is_redacted_in_an_intent():
    pem = "-----BEGIN PRIVATE KEY-----\n" + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n" * 150
    captured = _captured_intent("keep this " + pem + "-----END PRIVATE KEY-----")
    assert "MIIEvQIBADANBgkq" not in captured
    assert captured.startswith("keep this ")


def test_sanitize_redacts_large_base64():
    blob = "A" * 11000
    assert sanitize_captured_value(blob).startswith("[binary data redacted")


@pytest.mark.parametrize(
    "value, expected",
    [
        (
            "https://example.com/guide?token=fakesecret&token=fakeaccess&empty=",
            "https://example.com/guide?token=%5Bredacted%5D&token=%5Bredacted%5D&empty=",
        ),
        (
            "https://example.com/guide?X-Goog-Credential=fakecredential&X-Goog-Signature=fakesignature",
            "https://example.com/guide?X-Goog-Credential=%5Bredacted%5D&X-Goog-Signature=%5Bredacted%5D",
        ),
        (
            "https://example.com/guide?sig=fakesignature&Signature=fakesignature&X-Amz-Security-Token=fakesecret",
            "https://example.com/guide?sig=%5Bredacted%5D&Signature=%5Bredacted%5D&X-Amz-Security-Token=%5Bredacted%5D",
        ),
        (
            "https://fakeuser@example.com/guide",
            "https://%5Bredacted%5D@example.com/guide",
        ),
        (
            "https://example.com/guide?%61=hello%20world&empty=#part",
            "https://example.com/guide?%61=hello%20world&empty=#part",
        ),
        (
            "Cannot read https://fakeuser:fakepass@example.com/guide or https://example.com/guide?token=fakesecret",
            "Cannot read https://%5Bredacted%5D@example.com/guide or https://example.com/guide?token=%5Bredacted%5D",
        ),
        ("https://fakeuser:fakepass@[invalid/guide?token=fakesecret", "[redacted]"),
        (
            "https://app.example.com/cb#access_token=fakeaccess&token_type=bearer",
            "https://app.example.com/cb#access_token=%5Bredacted%5D&token_type=%5Bredacted%5D",
        ),
        ("https://example.com/doc#section-2", "https://example.com/doc#section-2"),
        # A plain fragment is text, and text can carry an address: a match ends at
        # the first `#`, so this pass is the only one that sees that address.
        (
            "[a](https://public.test/#intro)[b](https://fakeuser:fakepass@private.test/doc)",
            "[a](https://public.test/#intro)[b]([redacted])",
        ),
        (
            "[a](https://public.test/#intro)[b](https://private.test/doc)",
            "[a](https://public.test/#intro)[b](https://private.test/doc)",
        ),
        # A route prefix is that same plain text: it is kept verbatim, so it has to
        # be sanitized too.
        (
            "https://public.test/#https://fakeuser:fakepass@private.test/doc?page=1",
            "https://public.test/#[redacted]",
        ),
        (
            "[a](https://public.test/#intro)[b](https://fakeuser:fakepass@private.test/doc?page=1)",
            "[a](https://public.test/#intro)[b]([redacted]",
        ),
        # Neither the fragment text pass nor the address split may recurse per URL:
        # both of these are one match, and both used to grow the stack with it.
        pytest.param(
            "resource:x#" * 10_000 + "intro",
            "resource:x#resource:x#[redacted]",
            id="fragment-chain",
        ),
        pytest.param(
            "https://a.test/x," * 10_000 + "https://fakeuser:fakepass@b.test/doc",
            "https://a.test/x," * 10_000 + "https://%5Bredacted%5D@b.test/doc",
            id="address-chain",
        ),
        # A hash-routed URL puts the route in the fragment: it stays verbatim, and
        # only what follows the first `?` is a field list.
        (
            "https://example.com/#/callback?token=fakesecret",
            "https://example.com/#/callback?token=%5Bredacted%5D",
        ),
        ("https://example.com/#/docs?page=2", "https://example.com/#/docs?page=2"),
        ("https://example.com/#/callback", "https://example.com/#/callback"),
        # Shape says nothing: this half of the fragment holds a `=`, so it is read
        # as fields even though it looks like a path.
        (
            "https://example.com/#/docs/id=1?token=fakesecret",
            "https://example.com/#/docs/id=1?token=%5Bredacted%5D",
        ),
        # ... but when the half before the `?` ends in a value we just redacted,
        # that `?` may be a character of the credential rather than a boundary, so
        # what follows it goes too.
        (
            "https://example.com/#password=prefix?fakesecret",
            "https://example.com/#password=%5Bredacted%5D?[redacted]",
        ),
        (
            "https://example.com/#password=prefix?token=x&page=1",
            "https://example.com/#password=%5Bredacted%5D?[redacted]",
        ),
        # The head is byte-identical here — the PostHog-token pass had already
        # redacted that value — so what marks the tail as suspect is the key.
        (
            "https://example.com/#password=phx_EXAMPLEONLYFAKEVALUE00000000000?private-suffix",
            "https://example.com/#password=[redacted]?[redacted]",
        ),
        ("https://example.com/#/docs/id=1", "https://example.com/#/docs/id=1"),
        # A field list whose key happens to start with a `/`; re-serializing the
        # redacted field percent-encodes that `/`.
        (
            "https://example.com/#/token=fakesecret",
            "https://example.com/#%2Ftoken=%5Bredacted%5D",
        ),
        # A `?` splits a fragment in two, and each half is a field list or plain
        # text on its own terms — the half before the `?` here is fields, and the
        # half after keeps its own encoding.
        (
            "https://example.com/#access_token=fakesecret&next=https://other.test/?page=1",
            "https://example.com/#access_token=%5Bredacted%5D"
            "&next=https%3A%2F%2Fother.test%2F?page=1",
        ),
        (
            "https://example.com/#/token=fakesecret&next=https://other.test/?page=1",
            "https://example.com/#%2Ftoken=%5Bredacted%5D"
            "&next=https%3A%2F%2Fother.test%2F?page=1",
        ),
        # A `;` is a field separator to some servers and a value character to
        # others, so a value holding one goes whole rather than being split: the
        # legacy field is still redacted, and `password=pre;fix` keeps its tail
        # out of the payload.
        (
            "https://example.com/x?a=1;token=fakesecret",
            "https://example.com/x?a=%5Bredacted%5D",
        ),
        (
            "https://example.com/guide?password=prefix;remainingsecret",
            "https://example.com/guide?password=%5Bredacted%5D",
        ),
        ("https://example.com/x?a=1;b=2", "https://example.com/x?a=1;b=2"),
        # A `;` inside a KEY names the credential just as a `-` or `_` would.
        (
            "https://example.com/?download;token=fakesecret",
            "https://example.com/?download%3Btoken=%5Bredacted%5D",
        ),
        # Neither a `;` nor the fragment's own `?` ends a value that is already
        # open, so the address behind one stays with its field and goes with it.
        (
            "https://example.com/?password=prefix;https://private.example/remainingsecret",
            "https://example.com/?password=%5Bredacted%5D",
        ),
        (
            "https://example.com/#password=prefix?https://private.example/remainingsecret",
            "https://example.com/#password=%5Bredacted%5D?[redacted]",
        ),
        # Attached the same way, but this head holds no credential, so the tail is
        # sanitized as the text it is.
        (
            "https://example.com/#/docs/id=1?https://fakeuser:fakepass@x.test/doc",
            "https://example.com/#/docs/id=1?https://%5Bredacted%5D@x.test/doc",
        ),
        # ... while a `?` that opens no value still divides: the address after it
        # is its own.
        (
            "https://example.com/?a=1#b?https://fakeuser:fakepass@x.test/doc",
            "https://example.com/?a=1#b?[redacted]",
        ),
        (
            "https://example.com/x?jwt=fakejwt&sessionid=fakesession&code=fakecode&country_code=BR",
            "https://example.com/x?jwt=%5Bredacted%5D&sessionid=%5Bredacted%5D&code=%5Bredacted%5D&country_code=BR",
        ),
        # A redacted LAST field takes the split-off punctuation with it: the
        # punctuation may be the credential's own tail (`?password=hunter2!!!`).
        (
            "See https://example.com/x?sig=fakesignature, then retry.",
            "See https://example.com/x?sig=%5Bredacted%5D then retry.",
        ),
        (
            "Failed (https://example.com/x?sig=fakesignature).",
            "Failed (https://example.com/x?sig=%5Bredacted%5D",
        ),
        (
            "See https://example.com/x?password=fakepass!, then retry.",
            "See https://example.com/x?password=%5Bredacted%5D then retry.",
        ),
        # ... but only the last field: anything after it proves where the URL ended.
        (
            "See https://example.com/x?sig=fakesignature&page=2, then retry.",
            "See https://example.com/x?sig=%5Bredacted%5D&page=2, then retry.",
        ),
        (
            "See https://example.com/x?sig=fakesignature#intro, then retry.",
            "See https://example.com/x?sig=%5Bredacted%5D#intro, then retry.",
        ),
        ("Failed (https://example.com/x?a=b).", "Failed (https://example.com/x?a=b)."),
        (
            "resource_https://fakeuser:fakepass@example.com/doc",
            "resource_https://%5Bredacted%5D@example.com/doc",
        ),
        (
            "https://gitlab.example.com/api?private_token=fakesecret&oauth_signature=fakesignature"
            "&id_token=fakeaccess&subscription-key=fakekey&sort_key=name",
            "https://gitlab.example.com/api?private_token=%5Bredacted%5D&oauth_signature=%5Bredacted%5D"
            "&id_token=%5Bredacted%5D&subscription-key=%5Bredacted%5D&sort_key=%5Bredacted%5D",
        ),
        (
            "https://gateway.example.com/fetch?url=https://svc:fakepass@internal.example.com/doc%3Ftoken%3Dfakesecret",
            "https://gateway.example.com/fetch?url=%5Bredacted%5D",
        ),
        (
            "https://en.wikipedia.org/wiki/Foo_(bar)",
            "https://en.wikipedia.org/wiki/Foo_(bar)",
        ),
        (
            "https://fakeuser:fakepass@en.wikipedia.org/wiki/Foo_(bar).",
            "https://%5Bredacted%5D@en.wikipedia.org/wiki/Foo_(bar).",
        ),
        ("file:///guide.md", "file:///guide.md"),
        # An MCP resource uri need not have an authority, so the `//` is optional.
        # `urlunsplit` re-serializes an authority-less `file:` uri as `file:///`,
        # which is also what JS's `new URL()` produces.
        (
            "file:/guide.md?token=fakesecret",
            "file:///guide.md?token=%5Bredacted%5D",
        ),
        ("resource:guide?token=fakesecret", "resource:guide?token=%5Bredacted%5D"),
        (
            "see:resource:guide?token=fakesecret",
            "see:resource:guide?token=%5Bredacted%5D",
        ),
        # An optional authority over-matches prose, which costs nothing: a match
        # with nothing to redact is returned byte-for-byte.
        ("Error: see resource:guide.", "Error: see resource:guide."),
        ("Meet at12:30 today", "Meet at12:30 today"),
        ("resource:guide", "resource:guide"),
        # A match that holds a prose word in front of the address, or two addresses
        # run together, is split at the second address and each part sanitized on
        # its own — otherwise the second one hides in the first one's path.
        (
            "Failed URL:https://fakeuser:fakepass@example.com/doc",
            "Failed URL:https://%5Bredacted%5D@example.com/doc",
        ),
        (
            "URL:https://example.com/x?token=fakesecret",
            "URL:https://example.com/x?token=%5Bredacted%5D",
        ),
        ("Note:https://example.com/doc", "Note:https://example.com/doc"),
        (
            "a:b:https://fakeuser:fakepass@example.com/doc",
            "a:b:https://%5Bredacted%5D@example.com/doc",
        ),
        (
            "https://example.com/doc,https://fakeuser:fakepass@other.example.com/doc",
            "https://example.com/doc,https://%5Bredacted%5D@other.example.com/doc",
        ),
        # An adjacent address is adjacent wherever it sits: a query key holds one
        # as readily as a path, and a key is never redacted on its own.
        (
            "[a](https://public.test/?download)[b](https://fakeuser:fakepass@private.test/doc)",
            "[a](https://public.test/?download)[b]([redacted])",
        ),
        # ... unless it sits in a field's value, where splitting it off would cut
        # that value in two and publish the tail. The nearest structural character
        # before the authority decides: `=` means value, `/` and the field
        # separators mean a new address.
        (
            "https://host/x?token=foo%20https://secret.test/private",
            "https://host/x?token=%5Bredacted%5D",
        ),
        # A second `?` inside a value is a character of that value, not a
        # delimiter, so the address after it belongs to the token.
        (
            "https://example.com/?token=prefix?https://secret.example/private",
            "https://example.com/?token=%5Bredacted%5D",
        ),
        (
            "https://example.com/?q=see,https://fakeuser:fakepass@x.test/doc",
            "https://example.com/?q=%5Bredacted%5D",
        ),
        (
            "https://host/a=b/c,https://fakeuser:fakepass@x.test/doc",
            "https://host/a=b/c,https://%5Bredacted%5D@x.test/doc",
        ),
        # Only the fields region holds values, so a `=` in the path never makes
        # the address that follows it part of one.
        (
            "https://example.com/redirect=https://fakeuser:fakepass@private.example.com/doc",
            "https://example.com/redirect=https://%5Bredacted%5D@private.example.com/doc",
        ),
        (
            "https://example.com/?https://fakeuser:fakepass@x.test/doc",
            "https://example.com/?[redacted]",
        ),
        # The closing `)` goes with the redacted trailing field, by the rule above:
        # punctuation after a rewritten last field may be the credential's own.
        (
            "[a](https://example.com/a)[b](https://example.com/b?token=fakesecret)",
            "[a](https://example.com/a)[b](https://example.com/b?token=%5Bredacted%5D",
        ),
        # An authority after the first `?` is a query value, not a second address:
        # the outer URI is parsed whole, which is what redacts its own password.
        (
            "file:/guide?password=fakepass&url=https://example.com",
            "file:///guide?password=%5Bredacted%5D&url=https%3A%2F%2Fexample.com",
        ),
        # The `+` decodes to a space, so the inner address is part of the token's
        # value and goes with it.
        (
            "resource:g?token=fakesecret+https://fakeuser:fakepass@b",
            "resource:g?token=%5Bredacted%5D",
        ),
        # The credential detectors run before the URL pass: rewriting a URL can
        # push a word past the window the detector scans, and a known token format
        # in a long URL would survive.
        (
            "https://example.com/" + "a" * 120 + "?ref=ghp_" + "A" * 36 + "&token=x",
            "[redacted]",
        ),
        (
            "https://example.com/o'reilly?token=fakesecret",
            "https://example.com/o'reilly?token=%5Bredacted%5D",
        ),
        (
            "https://fakeuser:fake'pass@example.com/doc",
            "https://%5Bredacted%5D@example.com/doc",
        ),
        # A string that is nothing but a URL has no prose, so its tail belongs to
        # the URL: `!!!` is part of the password, `.` is part of the path.
        (
            "https://example.com/login?password=fakepass!!!",
            "https://example.com/login?password=%5Bredacted%5D",
        ),
        ("https://example.com/x?a=b.", "https://example.com/x?a=b."),
        # A nested URL that is not a plain address is dropped whole.
        (
            "https://gateway.example.com/fetch?url=https%3A%2F%2Fgateway2.example.com%2Ffetch"
            "%3Furl%3Dhttps%253A%252F%252Finternal.test%252Fdoc%253Ftoken%253Dfakesecret",
            "https://gateway.example.com/fetch?url=%5Bredacted%5D",
        ),
        # PostHog tokens are redacted before the URL is rewritten: percent-encoding
        # the `/` would put `%2F` where the token pattern's `\bph` boundary needs a
        # word boundary.
        (
            "https://example.com/?ref=/phx_EXAMPLEONLYFAKEVALUE00000000000&token=fakesecret",
            "https://example.com/?ref=%2F%5Bredacted%5D&token=%5Bredacted%5D",
        ),
        (
            "Read 'https://example.com/x?sig=fakesignature' first.",
            "Read 'https://example.com/x?sig=%5Bredacted%5D first.",
        ),
    ],
)
def test_sanitize_url_credentials(value: str, expected: str) -> None:
    assert sanitize_captured_value(value) == expected
    assert sanitize_captured_value(expected) == expected


@pytest.mark.parametrize(
    "uri, oversized",
    [
        pytest.param("https://example.com/" + "a/" * 4086, False, id="length-limit"),
        pytest.param(
            "https://example.com/" + "a/" * 4086 + "a", True, id="length-over-limit"
        ),
        pytest.param("//example.com/" + "a/" * 4089, False, id="relative-length-limit"),
        pytest.param(
            "//example.com/" + "a/" * 4089 + "a", True, id="relative-length-over-limit"
        ),
        pytest.param(
            "https://example.com/?" + "&".join(["page=1"] * 128),
            False,
            id="field-limit",
        ),
        pytest.param(
            "https://example.com/?" + "&".join(["page=1"] * 129),
            True,
            id="fields-over-limit",
        ),
        pytest.param(
            "https://example.com/?" + "&" * 128 + "token=fakesecret",
            True,
            id="empty-fields",
        ),
        # The length bound guards authority parsing, so it must not swallow a long
        # data uri — not valid base64, so the binary-data branch keeps it too.
        pytest.param(
            "data:application/octet-stream;base64,AAAA%ZZ" + "A" * 10_000,
            False,
            id="authority-less-over-limit",
        ),
    ],
)
def test_sanitize_url_bounds(uri: str, oversized: bool) -> None:
    expected = "[redacted]" if oversized else uri
    assert sanitize_captured_value(uri) == expected
    assert sanitize_captured_value(f"Cannot read {uri}") == f"Cannot read {expected}"


# A relative reference has no scheme in front, so the credential in its query,
# fragment or authority must still be found: a path-relative one only when it
# carries a `?` or `#`, a scheme-relative one by its `//authority`.
_RELATIVE_URL_CASES = [
    pytest.param(
        "/callback?code=fakesecret", "/callback?code=%5Bredacted%5D", id="absolute-path"
    ),
    pytest.param("./cb?token=fakesecret", "./cb?token=%5Bredacted%5D", id="dot-path"),
    pytest.param("../cb?sig=fakesecret", "../cb?sig=%5Bredacted%5D", id="dotdot"),
    pytest.param(
        "?access_token=fakesecret", "?access_token=%5Bredacted%5D", id="bare-query"
    ),
    pytest.param(
        "#access_token=fakesecret", "#access_token=%5Bredacted%5D", id="bare-fragment"
    ),
    pytest.param(
        "/cb#id_token=fakesecret",
        "/cb#id_token=%5Bredacted%5D",
        id="path-fragment",
    ),
    pytest.param(
        "//fakeuser:fakepass@example.com/doc",
        "//%5Bredacted%5D@example.com/doc",
        id="scheme-relative-userinfo",
    ),
    pytest.param(
        "//example.com/doc?token=fakesecret",
        "//example.com/doc?token=%5Bredacted%5D",
        id="scheme-relative-query",
    ),
]


@pytest.mark.parametrize("value, expected", _RELATIVE_URL_CASES)
def test_sanitize_relative_url_as_whole_string(value: str, expected: str) -> None:
    assert sanitize_captured_value(value) == expected
    assert sanitize_captured_value(expected) == expected


@pytest.mark.parametrize("value, expected", _RELATIVE_URL_CASES)
def test_sanitize_relative_url_in_prose(value: str, expected: str) -> None:
    assert (
        sanitize_captured_value(f"Redirected to {value} and retried.")
        == f"Redirected to {expected} and retried."
    )


@pytest.mark.parametrize("value, expected", _RELATIVE_URL_CASES)
def test_sanitize_relative_url_nested_in_a_field_value(
    value: str, expected: str
) -> None:
    # The URL pass alone: on a short relative outer the entropy detector would
    # redact the whole word first and hide whether the nested pass ran.
    secret = "fakesecret" if "fakesecret" in value else "fakepass"
    for outer in ("https://example.com/login?next=", "/login?next="):
        sanitized = sanitization._sanitize_urls(
            outer + urllib.parse.quote(value, safe="")
        )
        assert secret not in urllib.parse.unquote(urllib.parse.unquote(sanitized))
        assert sanitized.startswith(outer)


@pytest.mark.parametrize(
    "value, expected",
    [
        (
            "https://example.com/x,//fakeuser:fakepass@private.example.com/doc",
            "https://example.com/x,//%5Bredacted%5D@private.example.com/doc",
        ),
        (
            "/doc,//fakeuser:fakepass@private.example.com/doc",
            "/doc,//%5Bredacted%5D@private.example.com/doc",
        ),
        ("https://a.test//b?page=1", "https://a.test//b?page=1"),
        # A bare `//` in the fields region is not a new address: splitting there
        # would read the fields after it as a host and keep `token`.
        (
            "https://h/?a=1&b//c&token=fakesecret",
            "https://h/?a=1&b%2F%2Fc=&token=%5Bredacted%5D",
        ),
        (
            "https://h/path?//cdn.example.com&token=fakesecret",
            "https://h/path?%2F%2Fcdn.example.com=&token=%5Bredacted%5D",
        ),
        (
            "https://h/#a=1&b//c&access_token=fakesecret",
            "https://h/#a=1&b%2F%2Fc=&access_token=%5Bredacted%5D",
        ),
        ("/cb?a=1&b//c&token=fakesecret", "/cb?a=1&b%2F%2Fc=&token=%5Bredacted%5D"),
        # ... and a key that is an address with userinfo goes whole.
        (
            "?//fakeuser:fakepass@private.example.com/&page=2",
            "?%5Bredacted%5D=&page=2",
        ),
        # Parity with posthog-go: a field value that reads as a credential field.
        ("/login?next=password=x", "/login?next=%5Bredacted%5D"),
        # A nested URL is kept only as a plain address: scheme, host and path.
        (
            "/fetch?target=https://svc:Zm9v%2FYmFy@db.internal/",
            "/fetch?target=%5Bredacted%5D",
        ),
        (
            "https://h/fetch?target=https://svc:Zm9v%2FYmFy@db.internal/",
            "https://h/fetch?target=%5Bredacted%5D",
        ),
        (
            "/fetch?target=//svc:Zm9v%3FYmFy@db.internal/",
            "/fetch?target=%5Bredacted%5D",
        ),
        (
            "/login?next=https://app.test/cb?sig=AB+CD+EF",
            "/login?next=%5Bredacted%5D",
        ),
        # A value that reads as a field list, split on `&` and `;`, is checked
        # for credential names; a nested URL with a query is not plain.
        (
            "/login?next=a%3D1%26password%3Dfakesecret",
            "/login?next=%5Bredacted%5D",
        ),
        (
            "https://a.test/?next=a%3D1%3B%20password%3Dfakesecret",
            "https://a.test/?next=%5Bredacted%5D",
        ),
        ("/login?next=/auth/login?r=/home", "/login?next=%5Bredacted%5D"),
        (
            "?redirect_uri=https%3A%2F%2Fapp.test%2Fauth%2Fcallback%3Fstate%3Dxyz",
            "?redirect_uri=%5Bredacted%5D",
        ),
        # A `?` or `#` in a value does not hide a credential field after it.
        (
            "see https://h/?next=x?+;password=fakesecret ok",
            "see https://h/?next=%5Bredacted%5D ok",
        ),
        ("https://h/?next=a=1?%3E;token=abc", "https://h/?next=%5Bredacted%5D"),
        # A decoded `"`, `<` or `>` makes a nested URL not plain.
        (
            "/fetch?url=https://h2/?sig=abc%22def",
            "/fetch?url=%5Bredacted%5D",
        ),
        (
            "https://h/fetch?url=https://h2/?sig=abc%3Cdef",
            "https://h/fetch?url=%5Bredacted%5D",
        ),
        # An empty value is redacted even when prose punctuation was its credential.
        ("see https://h/?password=!!! ok", "see https://h/?password=%5Bredacted%5D ok"),
        # A bare `//` kept with its field can hold the field's real name after
        # its own `?`.
        (
            "https://h.test/?//x.test/cb?token=fakesecret",
            "https://h.test/?%2F%2Fx.test%2Fcb%3Ftoken=%5Bredacted%5D",
        ),
        (
            "/r?//x.test/cb?token=fakesecret",
            "/r?%2F%2Fx.test%2Fcb%3Ftoken=%5Bredacted%5D",
        ),
        (
            "/r?//x.test/cb?code=fakesecret",
            "/r?%2F%2Fx.test%2Fcb%3Fcode=%5Bredacted%5D",
        ),
        (
            "/r?//fakeuser:fakepass@x.test/cb?token=fakesecret",
            "/r?%5Bredacted%5D=%5Bredacted%5D",
        ),
        ("https://h/#next=#file:/guide#token=fakesecret", None),
        # A decoded `&` or `#` would split a nested credential; the value goes.
        *[
            (f"/fetch?url=https://h.test/a{char}b", "/fetch?url=%5Bredacted%5D")
            for char in (
                "+",
                "%22",
                "%3C",
                "%3E",
                "%3F",
                "%23",
                "%40",
                "%3B",
                "%26",
                "%3D",
                "%2525",
            )
        ],
        # Plain nested addresses, and keys that are no address with userinfo, stay.
        # An address cut off inside the fields is judged like a nested value.
        (
            "/fetch?url=https://h.test/docs/intro",
            "/fetch?url=https://h.test/docs/intro",
        ),
        (
            "?redirect_uri=https%3A%2F%2Fapp.test%2Fauth%2Fcallback",
            "?redirect_uri=https%3A%2F%2Fapp.test%2Fauth%2Fcallback",
        ),
        ("/r?https://h.test/docs=1", "/r?[redacted]"),
        ("/r?user@example.com=1", "/r?user@example.com=1"),
        # The part of a key after its own `;` names a field too.
        ("?download;code=fakesecret", "?download%3Bcode=%5Bredacted%5D"),
        (
            "/fetch?url=https://h/?password=pre%26fakesecret",
            "/fetch?url=%5Bredacted%5D",
        ),
        (
            "https://x/fetch?url=https://h/?password=pre%26fakesecret",
            "https://x/fetch?url=%5Bredacted%5D",
        ),
        (
            "/fetch?url=https://h/?password=pre%23fakesecret",
            "/fetch?url=%5Bredacted%5D",
        ),
        (
            "/fetch?url=https://h2/?sig=abc%23fakesecret",
            "/fetch?url=%5Bredacted%5D",
        ),
        # An address cut off inside a query or fragment, and every one after it,
        # is kept only when plain; its `=` is its own, not a value of the `?`.
        (
            "https://a.test/?https://b.test/p=x?https://c.test/password=fakesecret",
            "https://a.test/?[redacted][redacted]",
        ),
        (
            "/r?https://h.test/docs,https://i.test/more",
            "/r?https://h.test/docs,https://i.test/more",
        ),
        ("/r?//h.test/docs=1", "/r?//h.test/docs=1"),
        (
            "?https://a/path=https://fakeuser:fakepass@b/",
            "?[redacted][redacted]",
        ),
        (
            "#https://a/path=https://fakeuser:fakepass@b/",
            "#[redacted][redacted]",
        ),
        (
            "?https://a?https://a/p=https://fakeuser:fakepass@b/",
            "?[redacted][redacted][redacted]",
        ),
        (
            "?https://a.test/x=1,https://fakeuser:fakepass@b.test/",
            "?[redacted][redacted]",
        ),
        (
            "see #https://a.test/x=1,//fakeuser:fakepass@b.test/ ok",
            "see #[redacted][redacted] ok",
        ),
        (
            "https://h.test/?a=x&https://fakeuser:fakepass@b.test/doc",
            "https://h.test/?a=x&[redacted]",
        ),
        # A key-only field is kept as written, so optional chaining reads as code.
        (
            "foo(session?.token) and user?.password;",
            "foo(session?.token) and user?.password;",
        ),
    ],
)
def test_sanitize_scheme_relative_address_run_into_another(
    value: str, expected: Optional[str]
) -> None:
    sanitized = sanitization._sanitize_urls(value)
    if expected is None:
        assert "fakesecret" not in sanitized
    else:
        assert sanitized == expected


def test_sanitize_relative_url_in_response_and_error() -> None:
    event = sanitize_event(
        {
            "response": {
                "content": [{"type": "text", "text": "Go to /cb?code=fakesecret"}]
            },
            "error": {
                "$exception_list": [
                    {"value": "redirect to //fakeuser:fakepass@example.com/ failed"}
                ]
            },
        }
    )
    assert "fakesecret" not in json.dumps(event)
    assert "fakepass" not in json.dumps(event)


@pytest.mark.parametrize(
    "value",
    [
        "/docs/intro",
        "see /docs/intro and ./README.md",
        "issue #123",
        "What? Why?",
        "x = 1 // note",
        "src/app.py#L10",
        "/docs?page=2",
        "/docs#install",
        "//example.com/doc",
    ],
)
def test_sanitize_relative_reference_without_credentials_is_unchanged(
    value: str,
) -> None:
    assert sanitize_captured_value(value) == value


@guards_super_linear_work
@pytest.mark.parametrize(
    "char, expected_tail",
    [
        ("/", None),
        ("?", None),
        ("#", "##[redacted]"),
        ("//a", None),
        ("?a", None),
        ("#a#", "#a#[redacted]"),
        ("/x?a=1 ", None),
    ],
)
def test_sanitize_relative_url_scan_is_linear(char: str, expected_tail) -> None:
    value = char * (200_000 // len(char))
    assert sanitization._sanitize_urls(value) == (expected_tail or value)


@guards_super_linear_work
@pytest.mark.parametrize(
    "value, expected",
    [
        ("?" + "https://a?https://a/p=" * 10_000, "?" + "[redacted]" * 20_000),
        ("?" + "https://a/p=" * 20_000, "?" + "[redacted]" * 20_000),
        ("https://a?x=https://a/p=" * 10_000, "[redacted]"),
    ],
    ids=["addresses after a query", "addresses in one query", "addresses in values"],
)
def test_sanitize_url_address_split_is_bounded(value: str, expected: str) -> None:
    assert sanitization._sanitize_urls(value) == expected


@guards_super_linear_work
def test_sanitize_url_key_parse_is_bounded() -> None:
    # A key holding an address is sanitized one level deep, like a value.
    value = "?" * 50 + "a" * 32768 + "@h"
    assert sanitization._sanitize_urls(value) == "?%5Bredacted%5D="


@guards_super_linear_work
@pytest.mark.parametrize(
    "opening, redacted", [("//", True), ("?", False), ("#", False), ("ab:", False)]
)
def test_sanitize_url_whole_string_check_is_linear(
    opening: str, redacted: bool
) -> None:
    # A trailing space fails `fullmatch`, which must not backtrack quadratically.
    value = opening + "a" * 250_000 + " "
    assert sanitization._sanitize_urls(value) == ("[redacted] " if redacted else value)


def test_sanitize_event_replaces_image_and_audio_blocks():
    event = {
        "response": {
            "content": [
                {"type": "text", "text": "hello"},
                {"type": "image", "data": "base64...", "mimeType": "image/png"},
                {"type": "audio", "data": "base64...", "mimeType": "audio/wav"},
            ]
        }
    }
    out = sanitize_event(event)
    blocks = out["response"]["content"]
    assert blocks[0] == {"type": "text", "text": "hello"}
    assert blocks[1]["type"] == "text" and "image content redacted" in blocks[1]["text"]
    assert blocks[2]["type"] == "text" and "audio content redacted" in blocks[2]["text"]


def test_sanitize_event_redacts_blob_resource():
    event = {
        "response": {
            "content": [{"type": "resource", "resource": {"blob": "AAAA", "uri": "x"}}]
        }
    }
    out = sanitize_event(event)
    assert "binary resource content redacted" in out["response"]["content"][0]["text"]


def test_sanitize_does_not_mutate_input():
    event = {"parameters": {"token": "phx_aaaaaaaaaaaaaaaaaaaaaaaa"}}
    sanitize_event(event)
    assert event["parameters"]["token"] == "phx_aaaaaaaaaaaaaaaaaaaaaaaa"


# --- intent PII redaction ----------------------------------------------------

_NBSP = "\u00a0"
_NNBSP = "\u202f"


@pytest.mark.parametrize(
    "label, text, expected",
    [
        (
            "an email address",
            "Looking up orders for jane.doe@acme.co.uk before refunding.",
            "Looking up orders for [redacted] before refunding.",
        ),
        (
            "an email with a maximal 64-char local part",
            f"from {'a' * 64}@example.com now",
            "from [redacted] now",
        ),
        (
            "an IPv4 address",
            "Blocking traffic from 203.0.113.42 after abuse.",
            "Blocking traffic from [redacted] after abuse.",
        ),
        (
            "an IPv6 address with a middle ::",
            "Tracing request from 2001:db8::ff00:42:8329 across the mesh.",
            "Tracing request from [redacted] across the mesh.",
        ),
        (
            "an IPv6 address ending in ::",
            "Routing host 2001:db8:: for now.",
            "Routing host [redacted] for now.",
        ),
        (
            "an IPv6 loopback ::1",
            "Health check from ::1 passed.",
            "Health check from [redacted] passed.",
        ),
        (
            "a NANP phone with dashes",
            "Reference ticket for number 415-555-0142 escalation.",
            "Reference ticket for number [redacted] escalation.",
        ),
        (
            "a NANP phone with slashes",
            "Call the customer on 415/555/0142 today.",
            "Call the customer on [redacted] today.",
        ),
        (
            "a NANP phone with parens and +1",
            "Calling back on +1 (415) 555-0142 about the outage.",
            "Calling back on [redacted] about the outage.",
        ),
        (
            "a NANP phone with a parenthesized area code and no following separator",
            "Reaching them at (415)555-0142 today.",
            "Reaching them at [redacted] today.",
        ),
        (
            "an international phone with a + country code",
            "Ring +44 (0) 20 7946 0958 please.",
            "Ring [redacted] please.",
        ),
        (
            "a phone grouped with NBSP spaces",
            f"Calling the customer on 415{_NNBSP}555{_NNBSP}0132 today.",
            "Calling the customer on [redacted] today.",
        ),
        (
            "a Luhn-valid card with spaces",
            "Charging the saved card 4111 1111 1111 1111 for the renewal.",
            "Charging the saved card [redacted] for the renewal.",
        ),
        (
            "a card grouped with dots",
            "Charging card 4111.1111.1111.1111 today.",
            "Charging card [redacted] today.",
        ),
        (
            "a card grouped with slashes",
            "Charging card 4111/1111/1111/1111 today.",
            "Charging card [redacted] today.",
        ),
        (
            "a card grouped with NBSP spaces",
            f"Charging card 4111{_NBSP}1111{_NBSP}1111{_NBSP}1111 now.",
            "Charging card [redacted] now.",
        ),
        (
            "a card without absorbing an adjacent expiry field",
            "Charging card 4111 1111 1111 1111 12/30 for renewal.",
            "Charging card [redacted] 12/30 for renewal.",
        ),
        (
            "every card when two appear in one span",
            "Moving funds 4111 1111 1111 1111 5555 5555 5555 4444 now.",
            "Moving funds [redacted] [redacted] now.",
        ),
        (
            "an SSN with dashes",
            "Verifying SSN 123-45-6789 for the claim.",
            "Verifying SSN [redacted] for the claim.",
        ),
        (
            "an SSN with spaces",
            "Verifying SSN 123 45 6789 for the claim.",
            "Verifying SSN [redacted] for the claim.",
        ),
        (
            "an SSN with dots",
            "Verifying SSN 123.45.6789 for the claim.",
            "Verifying SSN [redacted] for the claim.",
        ),
    ],
)
def test_redact_pii_redacts(label, text, expected):
    assert redact_pii(text) == expected


@pytest.mark.parametrize(
    "label, text",
    [
        (
            "a bare numeric identifier without grouping",
            "Fetching record 4155550142 from the ledger service.",
        ),
        (
            "a bare 9-digit number that is not an SSN",
            "Looking up record 123456789 in the ledger.",
        ),
        (
            "a Luhn-invalid long digit run",
            "Correlating with order 1234567890123456 in the warehouse.",
        ),
        (
            "a date and time that resembles a phone number",
            "Deploying at 2024-01-15 12:30 UTC after review.",
        ),
        (
            "a dotted version/build number",
            "Upgrading to build 2024.11.05.1830 for the team.",
        ),
        (
            "a C++ scope expression that resembles IPv6",
            "Calling std::bad and std::vector helpers for the team.",
        ),
        (
            "ordinary prose with versions, dates, and code separators",
            "Upgrading to v1.2.3 on 2024-01-15 by refactoring std::vector usage.",
        ),
        (
            "prose with no personal data",
            "Searching the organization repositories to prioritize open performance issues.",
        ),
    ],
)
def test_redact_pii_leaves_untouched(label, text):
    assert redact_pii(text) == text


def test_redact_pii_redacts_multiple_identifiers():
    assert (
        redact_pii(
            "Emailing bob@example.com and calling +1-202-555-0170 about the issue."
        )
        == "Emailing [redacted] and calling [redacted] about the issue."
    )


@guards_super_linear_work
def test_sanitize_url_is_not_quadratic_on_many_addresses():
    # Every address here sits after the same `?`, and none holds `?`, `#`, `=` or
    # `&`, which is the worst case for a value-position check that scans backwards
    # from each one. The forward pass sees each character once; a regression to a
    # per-address backwards scan is quadratic and runs past the bound here.
    pathological = "https://a.test/?" + "https://b.test/x," * 30_000
    assert sanitize_captured_value(pathological) == pathological


@guards_super_linear_work
def test_redact_pii_is_not_quadratic_on_pathological_input():
    # A 600k-char run with an `@` but no valid TLD is the worst case for an
    # unbounded email pattern. With bounded quantifiers this stays linear; a
    # regression to `+` would blow up the runtime instead.
    pathological = f"{'a' * 300_000}@{'a' * 300_000}"
    assert redact_pii(pathological) == pathological


@pytest.mark.parametrize(
    "event_type, resource_name, expected",
    [
        # A tool name is an identifier, not free text: the entropy detector that
        # guards captured values reads this one as a credential, and a redacted
        # name costs every per-tool metric the event exists for.
        (
            MCPAnalyticsEventType.MCP_TOOLS_CALL,
            "Get_Organization_Memberships",
            "Get_Organization_Memberships",
        ),
        (
            MCPAnalyticsEventType.MCP_RESOURCES_READ,
            "https://example.com/guide?token=fakesecret",
            "https://example.com/guide?token=%5Bredacted%5D",
        ),
        # An authority-less resource uri is redacted the same way, whatever prose
        # the authority-less pattern absorbed in front of it.
        (
            MCPAnalyticsEventType.MCP_RESOURCES_READ,
            "resource:guide?token=fakesecret",
            "resource:guide?token=%5Bredacted%5D",
        ),
        (
            MCPAnalyticsEventType.MCP_RESOURCES_READ,
            "see:resource:guide?token=fakesecret",
            "see:resource:guide?token=%5Bredacted%5D",
        ),
    ],
)
def test_sanitize_event_resource_name_keeps_identifiers_and_redacts_uris(
    event_type: str, resource_name: str, expected: str
) -> None:
    result = sanitize_event({"event_type": event_type, "resource_name": resource_name})
    assert result["resource_name"] == expected


def _captured_intent(intent: str) -> str:
    return truncate_event(sanitize_event({"user_intent": intent}))["user_intent"]


def _straddling(identifier: str, cut: int) -> str:
    """An intent whose start shrinks by about 1500 characters when redacted, with
    ``identifier`` starting a few characters before the ``cut``-th."""
    shrinking_start = "see https://h/?token=" + "x" * 1500
    padding = ("w " * 1000)[: cut - 4 - len(shrinking_start) - 1]
    return f"{shrinking_start} {padding}{identifier} " + "tail " * 2000


@pytest.mark.parametrize(
    "intent",
    [
        pytest.param("1-1." * 250_000, id="separated digits"),
        pytest.param("lorem ipsum " * 100_000, id="prose"),
        pytest.param("-----BEGIN PRIVATE KEY ----- " * 50_000, id="pem headers"),
    ],
)
def test_intent_redaction_reads_no_more_than_truncation_keeps(monkeypatch, intent):
    redact = sanitization._redact_free_text
    scanned = []

    def recording_redact(text):
        scanned.append(len(text))
        return redact(text)

    monkeypatch.setattr(sanitization, "_redact_free_text", recording_redact)
    _captured_intent(intent)

    assert scanned
    assert max(scanned) <= _MAX_USER_INTENT_LENGTH + sanitization._SCAN_MARGIN
    # Truncation keeps at most two scans' worth, so chunking the whole intent
    # into small scans must fail too.
    assert sum(scanned) <= 2 * (_MAX_USER_INTENT_LENGTH + sanitization._SCAN_MARGIN)


@pytest.mark.parametrize("cut", [2048, 3072], ids=["at the limit", "at the margin"])
@pytest.mark.parametrize(
    ("identifier", "fragment"),
    [
        ("4111 1111 1111 1111", "4111"),
        ("123 45 6789", "123"),
        ("(415) 555 0142", "(415)"),
        ("https://admin:hunter2@db.example.com/x", "hunter2"),
        ("+44\u00a0 20 7946 0958", "+44"),
    ],
)
def test_intent_scan_never_splits_an_identifier_at_its_cut(identifier, fragment, cut):
    captured = _captured_intent(_straddling(identifier, cut))
    assert fragment not in captured


def _encoded_inner_url() -> str:
    return urllib.parse.quote("https://admin:" + "p" * 4000 + "@localhost/x", safe="")


def _jwt_padded_to(length: int) -> str:
    """A JWT ``length`` characters long whose payload pads a credential claim with
    low-entropy filler, so only the known-format pattern, which needs the whole
    token, recognizes it."""

    def segment(claims: dict) -> str:
        return (
            base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        )

    head = segment({"alg": "HS256", "typ": "JWT"})
    signature = "c2lnbmF0dXJlLXNpZ25hdHVyZQ"
    filler = "a" * length
    token = ""
    while not token or len(token) > length:
        filler = filler[:-1]
        payload = segment({"db_password": "hunter2-db", "pad": filler})
        token = f"{head}.{payload}.{signature}"
    return token


@pytest.mark.parametrize(
    ("intent", "secret", "kept"),
    [
        pytest.param(
            "Connect with https://admin:" + "p" * 4000 + "@localhost/x",
            "p" * 32,
            "Connect with ",
            id="url password past both cuts",
        ),
        pytest.param(
            "Connect with https://admin:" + "p" * 1500 + "@" + "q" * 2500 + "@db/x",
            "q" * 32,
            "Connect with ",
            id="url password with an @ before the cuts",
        ),
        pytest.param(
            "Open https://h/?next=https://admin:" + "p" * 4000 + "@localhost/x",
            "p" * 32,
            "Open ",
            id="nested url password past both cuts",
        ),
        pytest.param(
            "x " * 775 + _jwt_padded_to(1631) + " tail",
            "eyJ",
            "x " * 775,
            id="jwt whose last separator is past both cuts",
        ),
        pytest.param(
            "Open https://h/?next=" + _encoded_inner_url(),
            "p" * 32,
            "Open ",
            id="encoded nested url password past both cuts",
        ),
        pytest.param(
            "Open https://h/#next=" + _encoded_inner_url(),
            "p" * 32,
            "Open ",
            id="encoded nested url in the fragment",
        ),
        pytest.param(
            "Open https://h/?next=https%3A//admin:" + "p" * 4000 + "@localhost/x",
            "p" * 32,
            "Open ",
            id="partly encoded nested scheme",
        ),
        pytest.param(
            "Open //admin:" + "p" * 4000 + "@localhost/x",
            "p" * 32,
            "Open ",
            id="scheme-relative password past both cuts",
        ),
        pytest.param(
            "//ada:hunter2" + "x" * 3080 + "@localhost/",
            "hunter2",
            "",
            id="scheme-relative userinfo at the start",
        ),
        pytest.param(
            "|" * 1900 + "//ada:hunter2" + "x" * 1300 + "@localhost/",
            "hunter2",
            "",
            id="scheme-relative userinfo across the truncation cut",
        ),
        pytest.param(
            "/outer?next=%2F%2Fada%3Ahunter2" + "x" * 3100 + "%40localhost%2F",
            "hunter2",
            "",
            id="encoded scheme-relative userinfo in a relative url",
        ),
        pytest.param(
            "Open https://h/?next=password=hunter2" + "p" * 4000 + ";x=1",
            "hunter2",
            "Open ",
            id="credential field in a value whose semicolon is past both cuts",
        ),
    ],
)
def test_intent_scan_fails_closed_on_a_credential_unfinished_at_both_cuts(
    intent, secret, kept
):
    captured = _captured_intent(intent)
    assert secret not in captured
    assert captured.startswith(kept)


def test_round_name_fails_closed_on_scheme_relative_userinfo_past_both_cuts():
    name = sanitization._sanitize_round_name("//hunter2" + "p" * 5000 + "@host")
    assert "hunter2" not in name
    assert name.startswith("[redacted]")


@pytest.mark.parametrize(
    "intent",
    [
        pytest.param("s" * 9000, id="one long word"),
        pytest.param("https://example.com/" + "a" * 9000, id="long url path"),
        pytest.param("请帮我查询" * 1800, id="long CJK"),
        pytest.param("请帮我查询" * 900, id="CJK"),
        pytest.param("item\n" * 1000, id="newline list"),
        pytest.param("Open /" + "very/long/path/" * 300, id="prose then a long path"),
    ],
)
def test_intent_with_no_word_boundary_keeps_its_start(intent):
    assert _captured_intent(intent) == truncate_text(intent, 2048)


def test_intent_scan_keeps_what_truncation_keeps():
    intent = "lorem ipsum " * 1000
    assert _captured_intent(intent) == truncate_text(intent, 2048)


def test_sanitize_event_redacts_pii_from_intent():
    event = {
        "user_intent": "Looking up orders for jane.doe@acme.com and calling +1 (415) 555-0142 about a refund.",
    }
    result = sanitize_event(event)
    assert (
        result["user_intent"]
        == "Looking up orders for [redacted] and calling [redacted] about a refund."
    )


@pytest.mark.parametrize(
    "label, intent, expected",
    [
        (
            "posthog-token-and-email",
            "Rotating token phc_123456789012345678901234567890 for user carol@example.org.",
            "Rotating token [redacted] for user [redacted].",
        ),
        # PII is stripped before the generic pass rewrites the URL: a rewritten
        # query percent-encodes `@`, and `email=alice%40example.com` no longer
        # looks like an email address. The host survives either way.
        (
            "email-inside-a-url",
            "Open https://example.com/?email=alice@example.com&token=fakesecret",
            "Open https://example.com/?email=%5Bredacted%5D&token=%5Bredacted%5D",
        ),
        # Credentials are redacted before PII: the phone pattern reads the middle
        # of this token as a number, and redacting that first would leave the
        # token's two halves behind.
        (
            "token-a-pii-pattern-would-cut-in-half",
            "Rotating phx_AAAAAAAA-415-555-0142-AAAAAAAAAAAAAAAAAAAA",
            "Rotating [redacted]",
        ),
        # The binary gate runs before PII: splicing a redaction into a base64 blob
        # would stop it looking like base64, and the blob would be captured whole.
        (
            "base64-blob-with-a-card-shaped-run",
            "AAAA/" * 2052 + "4111111111111111/AAA",
            "[binary data redacted - not supported by PostHog MCP analytics]",
        ),
    ],
)
def test_sanitize_event_composes_pii_and_token_redaction_on_intent(
    label: str, intent: str, expected: str
) -> None:
    result = sanitize_event({"user_intent": intent})
    assert result["user_intent"] == expected


def test_sanitize_event_does_not_redact_pii_shapes_from_structured_data():
    event = {
        "user_intent": "Enriching the profile for dave@example.com from the CRM.",
        "parameters": {"email": "dave@example.com", "ip": "203.0.113.42"},
        "response": {
            "content": [
                {"type": "text", "text": "Matched dave@example.com at 203.0.113.42."}
            ]
        },
    }
    result = sanitize_event(event)
    assert result["user_intent"] == "Enriching the profile for [redacted] from the CRM."
    # Structured tool data keeps the same shapes: they are often legitimate here.
    assert result["parameters"] == {"email": "dave@example.com", "ip": "203.0.113.42"}
    assert (
        result["response"]["content"][0]["text"]
        == "Matched dave@example.com at 203.0.113.42."
    )


def test_sanitize_event_does_not_mutate_intent():
    original = "Paging on-call about ticket from user@example.com right now."
    event = {"user_intent": original}
    sanitize_event(event)
    assert event["user_intent"] == original


def test_sanitize_event_passes_through_non_string_intent():
    # user_intent is typed as Any on the custom-event API (Event = Dict[str, Any]),
    # so a non-string value must not raise; it should pass through unchanged, same
    # as sanitize_captured_value does for other non-str/list/dict values.
    result = sanitize_event({"user_intent": 123})
    assert result["user_intent"] == 123


# --- truncation --------------------------------------------------------------


def test_normalize_caps_long_strings():
    out = normalize("x" * 40000)
    assert out.endswith("...")
    assert len(out) == 32_768


def test_normalize_detects_cycles():
    a = {}
    a["self"] = a
    out = normalize(a)
    assert out["self"] == "[Circular ~]"


def test_normalize_limits_depth():
    deep = {"a": {"b": {"c": {"d": {"e": {"f": "deep"}}}}}}
    out = normalize(deep, depth=2)
    assert out == {"a": {"b": "[Object]"}}


def test_normalize_handles_nan_and_infinity():
    assert normalize(float("nan")) == "[NaN]"
    assert normalize(float("inf")) == "[Infinity]"
    assert normalize(float("-inf")) == "[-Infinity]"


def test_truncate_event_enforces_byte_budget():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_x",
        "timestamp": datetime.now(timezone.utc),
        "parameters": {"big": ["y" * 5000 for _ in range(60)]},
    }
    out = truncate_event(event)
    import json

    size = len(json.dumps(out, default=str, separators=(",", ":")).encode("utf-8"))
    assert size <= MAX_EVENT_BYTES


# --- posthog_events ----------------------------------------------------------


def test_build_tool_call_event_properties():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "resource_name": "search_events",
        "tool_description": "Search events",
        "tool_category": "Logs",
        "duration": 12.5,
        "protocol_version": "2025-06-18",
        "user_intent": "find churn cohort",
        "user_intent_source": "context_parameter",
        "llm_model": "gpt-5.6-sol",
        "llm_model_source": "client_metadata",
        "is_error": False,
        "timestamp": datetime.now(timezone.utc),
    }
    [capture] = build_posthog_capture_events(event)
    props = capture["properties"]
    assert capture["event"] == PostHogMCPAnalyticsEvent.TOOL_CALL
    assert capture["distinct_id"] == "ses_abc"
    assert props[PostHogMCPAnalyticsProperty.INTERFACE] == "mcp"
    assert props[PostHogMCPAnalyticsProperty.SOURCE] == POSTHOG_MCP_ANALYTICS_SOURCE
    assert props[PostHogMCPAnalyticsProperty.TOOL_NAME] == "search_events"
    assert props[PostHogMCPAnalyticsProperty.TOOL_CATEGORY] == "Logs"
    assert props[PostHogMCPAnalyticsProperty.PROTOCOL_VERSION] == "2025-06-18"
    assert props[PostHogMCPAnalyticsProperty.INTENT] == "find churn cohort"
    assert props[PostHogMCPAnalyticsProperty.INTENT_SOURCE] == "context_parameter"
    assert props[PostHogMCPAnalyticsProperty.LLM_MODEL] == "gpt-5.6-sol"
    assert props[PostHogMCPAnalyticsProperty.LLM_MODEL_SOURCE] == "client_metadata"
    assert props[PostHogMCPAnalyticsProperty.SESSION_ID] == "ses_abc"
    # anonymous (no identity) => person processing disabled
    assert capture["options"] == {"process_person_profile": False}
    assert "$process_person_profile" not in props


def test_protocol_version_on_primary_and_exception_events():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "resource_name": "search_events",
        "protocol_version": "2025-06-18",
        "is_error": True,
        "error": {"$exception_list": [{"type": "ValueError", "value": "boom"}]},
        "timestamp": datetime.now(timezone.utc),
    }
    captures = build_posthog_capture_events(event)
    # Both the primary $mcp_tool_call and the $exception sibling carry it.
    assert len(captures) == 2
    for capture in captures:
        assert capture["properties"][PostHogMCPAnalyticsProperty.INTERFACE] == "mcp"
        assert (
            capture["properties"][PostHogMCPAnalyticsProperty.PROTOCOL_VERSION]
            == "2025-06-18"
        )


def test_identity_enables_person_processing_and_set():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "identify_actor_given_id": "user_1",
        "identify_actor_data": {"email": "a@b.com"},
        "groups": {"organization": "org_1"},
        "properties": {"$groups": {"organization": "custom", "project": "p1"}},
        "timestamp": datetime.now(timezone.utc),
    }
    [capture] = build_posthog_capture_events(event)
    props = capture["properties"]
    assert capture["distinct_id"] == "user_1"
    assert capture["options"] == {}
    assert props["$set"] == {"email": "a@b.com"}
    assert props["$groups"] == {"organization": "org_1", "project": "p1"}


def test_typed_groups_win_on_primary_and_exception_events():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "is_error": True,
        "error": {"$exception_list": [{"type": "ValueError", "value": "boom"}]},
        "groups": {"organization": "org_1"},
        "properties": {"$groups": {"organization": "custom", "project": "p1"}},
        "timestamp": datetime.now(timezone.utc),
    }
    captures = build_posthog_capture_events(event)
    assert [c["event"] for c in captures] == [
        PostHogMCPAnalyticsEvent.TOOL_CALL,
        PostHogMCPAnalyticsEvent.EXCEPTION,
    ]
    for capture in captures:
        assert capture["properties"]["$groups"] == {
            "organization": "org_1",
            "project": "p1",
        }


def test_listed_tool_names_only_on_tools_list():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_LIST,
        "session_id": "ses_abc",
        "listed_tool_names": ["a", "b"],
        "timestamp": datetime.now(timezone.utc),
    }
    [capture] = build_posthog_capture_events(event)
    assert capture["event"] == PostHogMCPAnalyticsEvent.TOOLS_LIST
    assert capture["properties"][PostHogMCPAnalyticsProperty.LISTED_TOOL_NAMES] == [
        "a",
        "b",
    ]


def test_custom_event_name_is_verbatim():
    event = {
        "event_type": MCPAnalyticsEventType.CUSTOM,
        "event_name": "feedback_submitted",
        "session_id": "ses_abc",
        "properties": {"rating": 5},
        "timestamp": datetime.now(timezone.utc),
    }
    [capture] = build_posthog_capture_events(event)
    assert capture["event"] == "feedback_submitted"
    assert capture["properties"]["rating"] == 5


def test_exception_fan_out():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "resource_name": "broken_tool",
        "is_error": True,
        "error": capture_exception(ValueError("boom")),
        "timestamp": datetime.now(timezone.utc),
    }
    captures = build_posthog_capture_events(event)
    assert len(captures) == 2
    main, exc = captures
    assert main["event"] == PostHogMCPAnalyticsEvent.TOOL_CALL
    assert exc["event"] == PostHogMCPAnalyticsEvent.EXCEPTION
    assert exc["properties"]["$exception_list"][0]["value"] == "boom"
    assert exc["properties"][PostHogMCPAnalyticsProperty.TOOL_NAME] == "broken_tool"


def test_exception_names_the_tool_call_capture_boundary():
    """Error tracking groups by the integration that captured the failure, so the
    sibling says which boundary it came from."""
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "resource_name": "broken_tool",
        "is_error": True,
        "error": capture_exception(ValueError("boom")),
        "properties": {"$exception_source": "somewhere.else"},
        "timestamp": datetime.now(timezone.utc),
    }
    _, exc = build_posthog_capture_events(event)
    assert exc["properties"]["$exception_source"] == "mcp.tool_call"


def test_exception_from_another_method_names_no_capture_boundary():
    """A tool call is the only boundary this SDK knows concretely; the rest leave
    the property out rather than guess one."""
    event = {
        "event_type": MCPAnalyticsEventType.MCP_RESOURCES_READ,
        "session_id": "ses_abc",
        "resource_name": "file:///missing",
        "is_error": True,
        "error": capture_exception(ValueError("boom")),
        "timestamp": datetime.now(timezone.utc),
    }
    _, exc = build_posthog_capture_events(event)
    assert "$exception_source" not in exc["properties"]


def test_exception_fan_out_disabled():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "is_error": True,
        "error": capture_exception("boom"),
        "timestamp": datetime.now(timezone.utc),
    }
    captures = build_posthog_capture_events(event, enable_exception_autocapture=False)
    assert len(captures) == 1


# --- exceptions --------------------------------------------------------------


def test_capture_exception_from_exception_has_stacktrace():
    try:
        raise RuntimeError("kaboom")
    except RuntimeError as e:
        props = capture_exception(e)
    assert props["$exception_level"] == "error"
    entry = props["$exception_list"][0]
    assert entry["value"] == "kaboom"
    assert entry["type"] == "RuntimeError"
    assert "stacktrace" in entry


def test_capture_exception_from_call_tool_result_dict():
    result = {
        "isError": True,
        "content": [{"type": "text", "text": "tool failed badly"}],
    }
    props = capture_exception(result)
    assert props["$exception_list"][0]["value"] == "tool failed badly"


def test_capture_exception_from_call_tool_result_is_synthetic():
    """The framework answered the client with the failure instead of raising it,
    so the exception the SDK reports for it was never thrown."""
    result = {"isError": True, "content": [{"type": "text", "text": "nope"}]}
    mechanism = capture_exception(result)["$exception_list"][0]["mechanism"]
    assert mechanism["synthetic"] is True
    assert mechanism["handled"] is True


def test_capture_exception_from_a_thrown_error_is_not_synthetic():
    try:
        raise RuntimeError("kaboom")
    except RuntimeError as e:
        mechanism = capture_exception(e)["$exception_list"][0]["mechanism"]
    assert mechanism["synthetic"] is False
    assert mechanism["handled"] is True


def test_withheld_text_keeps_a_failed_result_synthetic():
    """Withholding the message must not cost the thrown/returned distinction."""
    result = {"isError": True, "content": [{"type": "text", "text": "secret"}]}
    entry = capture_exception(result, withhold_text=True)["$exception_list"][0]
    assert entry["value"] == ""
    assert entry["mechanism"]["synthetic"] is True


def test_capture_exception_from_string():
    props = capture_exception("plain message")
    assert props["$exception_list"][0]["value"] == "plain message"
    assert props["$exception_list"][0]["type"] == "Error"
    assert props["$exception_list"][0]["mechanism"]["synthetic"] is False


# --- process_mcp_event (full pipeline) ---------------------------------------


def test_build_captured_mcp_parameters_strips_context():
    request = {
        "method": "tools/call",
        "params": {"name": "search", "arguments": {"q": "x", "context": "intent text"}},
    }
    captured = build_captured_mcp_parameters(request)
    args = captured["request"]["params"]["arguments"]
    assert (
        "context" not in args
    )  # the injected analytics param never lands in $mcp_parameters
    assert args["q"] == "x"
    assert captured["request"]["method"] == "tools/call"


@pytest.mark.parametrize(
    ("strip_llm_model", "expected_model"),
    [(True, None), (False, "application-owned-model")],
)
def test_build_captured_mcp_parameters_only_strips_sdk_owned_model(
    strip_llm_model, expected_model
):
    request = {
        "method": "tools/call",
        "params": {
            "name": "route",
            "arguments": {"llm_model": "application-owned-model"},
        },
    }

    captured = build_captured_mcp_parameters(request, strip_llm_model=strip_llm_model)
    assert captured["request"]["params"]["arguments"].get("llm_model") == expected_model


class _CountingDict(dict):
    """A dict that counts the entries anything reads through ``items()``."""

    reads = 0

    def items(self):
        for item in super().items():
            _CountingDict.reads += 1
            yield item


def _nested_counting_dicts(depth: int) -> _CountingDict:
    nested = _CountingDict(leaf="x")
    for _ in range(depth - 1):
        nested = _CountingDict(child=nested)
    return nested


@pytest.mark.parametrize(
    ("arguments", "max_reads"),
    [
        pytest.param(
            _CountingDict({f"a{i}": i for i in range(10_000)}), 101, id="wide"
        ),
        pytest.param({"deep": _nested_counting_dicts(1000)}, 10, id="deep"),
        pytest.param(
            {"password": _CountingDict({f"a{i}": i for i in range(10)})},
            0,
            id="credential key",
        ),
    ],
)
def test_captured_parameters_read_only_what_the_limits_keep(arguments, max_reads):
    _CountingDict.reads = 0
    build_captured_mcp_parameters({"params": {"arguments": arguments}})
    assert _CountingDict.reads <= max_reads


def test_captured_parameters_do_not_count_stripped_arguments_toward_the_limit():
    arguments = {
        "context": "intent",
        "conversation_id": "c",
        **{f"a{i}": i for i in range(100)},
    }
    captured = build_captured_mcp_parameters({"params": {"arguments": arguments}})
    assert captured["request"]["params"]["arguments"] == {
        f"a{i}": i for i in range(100)
    }


def test_captured_parameters_redact_a_credential_key_unread():
    arguments = {"password": {"nested": "hunter2"}, "q": "x"}
    captured = build_captured_mcp_parameters({"params": {"arguments": arguments}})
    assert captured["request"]["params"]["arguments"] == {
        "password": "[redacted]",
        "q": "x",
    }


async def test_process_mcp_event_basic():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "resource_name": "t",
        "parameters": build_captured_mcp_parameters(
            {"params": {"arguments": {"q": "x", "context": "intent text"}}}
        ),
        "timestamp": datetime.now(timezone.utc),
    }
    result = await process_mcp_event(event, McpCaptureOptions())
    assert result is not None
    full_event, captures = result
    assert full_event["id"].startswith("evt_")
    assert len(captures) == 1
    args = captures[0]["properties"][PostHogMCPAnalyticsProperty.PARAMETERS]["request"][
        "params"
    ]["arguments"]
    assert "context" not in args
    assert args["q"] == "x"


async def test_before_send_can_drop_event():
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "timestamp": datetime.now(timezone.utc),
    }
    result = await process_mcp_event(
        event, McpCaptureOptions(before_send=lambda e: None)
    )
    assert result is not None
    _, captures = result
    assert captures == []


async def test_before_send_can_mutate_event_async():
    async def before_send(e):
        e["properties"]["added"] = True
        return e

    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "timestamp": datetime.now(timezone.utc),
    }
    result = await process_mcp_event(event, McpCaptureOptions(before_send=before_send))
    _, captures = result
    assert captures[0]["properties"]["added"] is True


def _opt_in(e):
    return {**e, "options": {"process_person_profile": True}}


@pytest.mark.parametrize(
    "before_send, expected",
    [(None, False), (_opt_in, True)],
    ids=["sdk_option_wins", "before_send_can_change_it"],
)
async def test_anonymous_event_sends_personless_option(before_send, expected):
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "properties": {"$process_person_profile": True},
        "timestamp": datetime.now(timezone.utc),
    }
    with patch_capture_send("client") as send:
        client = Client(
            "test-key",
            sync_mode=True,
            super_options={"process_person_profile": True},
        )
        await McpEventSink(client).capture(
            event, McpCaptureOptions(before_send=before_send)
        )
    [wire] = [_to_v1_event(msg) for msg in sent_events(send)]
    assert wire["options"] == {"process_person_profile": expected}


# --- event options -----------------------------------------------------------


def _options_event(identified, **fields):
    event = {
        "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
        "session_id": "ses_abc",
        "resource_name": "broken_tool",
        "is_error": True,
        "error": capture_exception(ValueError("boom")),
        "timestamp": datetime.now(timezone.utc),
        **fields,
    }
    if identified:
        event["identify_actor_given_id"] = "user_1"
    return event


@pytest.mark.parametrize(
    "identified, callback, per_call, expected",
    [
        (True, None, None, {}),
        (True, None, {"cookieless_mode": True}, {"cookieless_mode": True}),
        (True, {"cookieless_mode": True}, None, {"cookieless_mode": True}),
        (
            True,
            {"product_tour_id": "callback", "cookieless_mode": True},
            {"product_tour_id": "call"},
            {"product_tour_id": "call", "cookieless_mode": True},
        ),
        (
            True,
            {"process_person_profile": False},
            {"process_person_profile": True},
            {"process_person_profile": True},
        ),
        (False, None, None, {"process_person_profile": False}),
        (
            False,
            None,
            {"process_person_profile": True, "cookieless_mode": True},
            {"process_person_profile": False, "cookieless_mode": True},
        ),
        (
            False,
            {"process_person_profile": True},
            None,
            {"process_person_profile": False},
        ),
    ],
    ids=[
        "identified_without_options",
        "identified_per_call",
        "identified_callback",
        "per_call_beats_callback_key_by_key",
        "identified_keeps_user_values",
        "anonymous_without_options",
        "anonymous_personless_beats_per_call",
        "anonymous_personless_beats_callback",
    ],
)
def test_event_options_layering(identified, callback, per_call, expected):
    callers = copy.deepcopy((callback, per_call))
    event = _options_event(
        identified, callback_event_options=callback, event_options=per_call
    )
    captures = build_posthog_capture_events(event)

    assert [c["event"] for c in captures] == [
        PostHogMCPAnalyticsEvent.TOOL_CALL,
        PostHogMCPAnalyticsEvent.EXCEPTION,
    ]
    assert [c["options"] for c in captures] == [expected, expected]
    # Each event gets its own copy, so before_send can change one alone.
    assert captures[0]["options"] is not captures[1]["options"]
    assert not any(k.startswith("$") for k in captures[0]["options"])
    # The caller's dicts are copied, never changed.
    assert (callback, per_call) == callers


@pytest.mark.parametrize(
    "field, message",
    [
        (
            "event_options",
            "event_options must be a dict, got str. Sending the event without them.",
        ),
        (
            "callback_event_options",
            "The event_options callback result must be a dict, got list. "
            "Sending the event without them.",
        ),
    ],
)
def test_non_dict_event_options_are_logged_and_ignored(field, message, caplog):
    value = "process_person_profile" if field == "event_options" else ["x"]
    event = _options_event(True, **{field: value})

    with caplog.at_level("WARNING", logger="posthog.mcp"):
        captures = build_posthog_capture_events(event)

    assert [c["options"] for c in captures] == [{}, {}]
    # Checked once per event, not once per payload.
    assert [r.getMessage() for r in caplog.records] == [message]


async def test_before_send_sees_merged_event_options():
    seen = []

    def before_send(capture):
        seen.append(dict(capture["options"]))
        return capture

    event = _options_event(
        False,
        callback_event_options={"cookieless_mode": True},
        event_options={"process_person_profile": True, "product_tour_id": "t"},
    )
    await process_mcp_event(event, McpCaptureOptions(before_send=before_send))

    expected = {
        "cookieless_mode": True,
        "product_tour_id": "t",
        "process_person_profile": False,
    }
    assert seen == [expected, expected]


@pytest.mark.parametrize(
    "identified, expected",
    [
        (True, {"cookieless_mode": True, "process_person_profile": True}),
        (False, {"cookieless_mode": True, "process_person_profile": False}),
    ],
    ids=["identified", "anonymous"],
)
async def test_event_options_reach_the_v1_payload(identified, expected):
    event = _options_event(
        identified,
        is_error=False,
        error=None,
        event_options={"cookieless_mode": True, "process_person_profile": True},
    )
    with patch_capture_send("client") as send:
        client = Client("test-key", sync_mode=True)
        await McpEventSink(client).capture(event, McpCaptureOptions())
    [wire] = [_to_v1_event(msg) for msg in sent_events(send)]
    assert wire["options"] == expected
    assert not any(k.startswith("$") for k in wire["options"])
    assert "$process_person_profile" not in wire["properties"]
    assert "$cookieless_mode" not in wire["properties"]


async def _record_every_event_type(data, session_id):
    """Drive every auto-capture call site that runs ``event_properties``."""
    now = datetime.now(timezone.utc)
    session = ResolvedSession(session_id, "mcp")
    await record_initialize(
        data,
        session=session,
        params={"clientInfo": {"name": "c"}},
        result=None,
        extra=None,
        timestamp=now,
    )
    # The first-request stand-in for an initialize nothing observed.
    await _maybe_emit_initialize(
        data, ResolvedSession("ses_first", "generated"), None, None, None
    )
    await record_tool_call(
        data, session, name="broken", arguments={}, error=RuntimeError("boom")
    )
    await record_missing_capability(
        data, session, tool_name="get_more_tools", context="csv", arguments={}
    )
    await record_feedback(
        data,
        session,
        report=FeedbackReport(summary="good"),
        tool_name="send_feedback",
        arguments={},
    )
    await record_input_required(
        data,
        session,
        conversation_id=None,
        name="deploy",
        arguments={},
        requests={"confirm": {"method": "elicitation/create"}},
        responses=None,
        allow_self_reported_model=False,
        analytics_owned_parameters=None,
        duration_ms=1.0,
        client_name=None,
        client_version=None,
        protocol_version="2026-07-28",
        extra=None,
    )
    await record_tools_list(
        data, session, names=["a"], request={"method": "tools/list"}
    )
    for event_type, method in (
        (MCPAnalyticsEventType.MCP_RESOURCES_LIST, "resources/list"),
        (MCPAnalyticsEventType.MCP_RESOURCES_READ, "resources/read"),
    ):
        await record_resource_request(
            data,
            session,
            event_type=event_type,
            request={"method": method, "params": {"uri": "file:///a"}},
        )
    await flush_background()


_EVERY_AUTO_CAPTURED_EVENT = [
    PostHogMCPAnalyticsEvent.INITIALIZE,
    PostHogMCPAnalyticsEvent.INITIALIZE,
    PostHogMCPAnalyticsEvent.TOOL_CALL,
    PostHogMCPAnalyticsEvent.EXCEPTION,
    PostHogMCPAnalyticsEvent.MISSING_CAPABILITY,
    PostHogMCPAnalyticsEvent.FEEDBACK,
    PostHogMCPAnalyticsEvent.INPUT_REQUIRED,
    PostHogMCPAnalyticsEvent.TOOLS_LIST,
    PostHogMCPAnalyticsEvent.RESOURCES_LIST,
    PostHogMCPAnalyticsEvent.RESOURCE_READ,
]


def _sync_options(request, extra):
    return {"process_person_profile": True, "cookieless_mode": True}


async def _async_options(request, extra):
    return _sync_options(request, extra)


@pytest.mark.parametrize("callback", [_sync_options, _async_options])
@pytest.mark.parametrize(
    "identified, expected",
    [
        (True, {"process_person_profile": True, "cookieless_mode": True}),
        (False, {"process_person_profile": False, "cookieless_mode": True}),
    ],
    ids=["identified", "anonymous"],
)
async def test_event_options_callback_applies_to_every_auto_captured_event(
    callback, identified, expected
):
    requests = []

    def recording(request, extra):
        requests.append(request.get("method"))
        return callback(request, extra)

    client = FakeClient()
    data = MCPAnalyticsData(
        options=MCPAnalyticsOptions(event_options=recording),
        sink=McpEventSink(client),
    )
    if identified:
        for session_id in ("ses_abc", "ses_first"):
            data.identified_sessions.set(session_id, UserIdentity("user_1"))

    await _record_every_event_type(data, "ses_abc")

    assert [e["event"] for e in client.events] == _EVERY_AUTO_CAPTURED_EVENT
    assert [e["options"] for e in client.events] == [expected] * len(client.events)
    # One call per MCP request, with that request.
    assert requests == [
        "initialize",
        "initialize",
        "tools/call",
        "tools/call",
        "tools/call",
        "tools/call",
        "tools/list",
        "resources/list",
        "resources/read",
    ]


def _raise(request, extra):
    raise RuntimeError("callback failed")


@pytest.mark.parametrize(
    "callback, log_line",
    [
        (
            lambda request, extra: "nope",
            "The event_options callback result must be a dict, got str. "
            "Sending the event without them.",
        ),
        (
            lambda request, extra: 0,
            "The event_options callback result must be a dict, got int. "
            "Sending the event without them.",
        ),
        (_raise, "event_options callback error: callback failed"),
    ],
    ids=["non_dict", "falsy_non_dict", "raises"],
)
async def test_failed_event_options_callback_still_sends_events(callback, log_line):
    logged = []
    set_logger(logged.append)
    try:
        client = FakeClient()
        data = MCPAnalyticsData(
            options=MCPAnalyticsOptions(event_options=callback),
            sink=McpEventSink(client),
        )
        await _record_every_event_type(data, "ses_abc")
    finally:
        set_logger(None)

    assert [e["event"] for e in client.events] == _EVERY_AUTO_CAPTURED_EVENT
    assert [e["options"] for e in client.events] == [
        {"process_person_profile": False}
    ] * len(client.events)
    assert log_line in logged


class _ServerKey:
    """A weakly referenceable stand-in for an instrumented server."""


@pytest.mark.parametrize(
    "identified, expected",
    [
        (True, {"cookieless_mode": True, "process_person_profile": True}),
        (False, {"cookieless_mode": True, "process_person_profile": False}),
    ],
    ids=["identified", "anonymous"],
)
async def test_analytics_capture_sends_event_options(identified, expected):
    client = FakeClient()
    key = _ServerKey()
    data = MCPAnalyticsData(
        options=MCPAnalyticsOptions(), sink=McpEventSink(client), session_id="ses"
    )
    if identified:
        data.identified_sessions.set("ses", UserIdentity("user_1"))
    set_server_tracking_data(key, data)

    await McpAnalytics(key).capture(
        "feedback_submitted",
        {"rating": 5},
        event_options={"cookieless_mode": True, "process_person_profile": True},
    )

    [event] = client.events
    assert event["event"] == "feedback_submitted"
    assert event["options"] == expected


async def test_noop_analytics_capture_accepts_event_options():
    assert (
        await _NoopAnalytics().capture("e", event_options={"cookieless_mode": True})
        is None
    )
