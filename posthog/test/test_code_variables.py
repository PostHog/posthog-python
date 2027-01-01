import collections
import functools
import json
import os
import subprocess
import sys
import types
from dataclasses import dataclass
from textwrap import dedent

import pytest

from posthog.exception_utils import (
    DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS,
    DEFAULT_CODE_VARIABLES_MASK_PATTERNS,
    VariableSizeLimiter,
    _MAX_COLLECTION_ITEMS_TO_SCAN,
    _MAX_EXCEPTION_ENTRIES,
    _MAX_MASK_DEPTH,
    _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH,
    _MaskingConfig,
    _compile_patterns,
    _encode_variable,
    _is_high_entropy_secret,
    _looks_like_secret,
    _mask_value,
    _pattern_matches,
    _redact_url_credentials,
    _safe_repr,
    _serialize_frame_variables,
    attach_code_variables_to_frames,
    exceptions_from_error_tuple,
    iter_stacks,
)
from posthog.exception_utils import (
    CODE_VARIABLES_REDACTED_VALUE as REDACTED,
)
from posthog.exception_utils import (
    CODE_VARIABLES_TOO_LONG_VALUE as TOO_LONG,
)

# --- shared helpers ------------------------------------------------------------------


# Synthetic, format-correct fakes (no real credentials). Vendor keys are assembled from
# prefix + body so no complete secret literal lives in source (which trips secret scanners).
def _key(prefix, body):
    return prefix + body


def redacted_key(n):
    """The placeholder that replaces the n-th redacted key of one mapping."""
    return f"$$_posthog_redacted_key_{n}_$$"


@dataclass(frozen=True)
class _Login:
    user: str
    code: str


class _UnprintableKey:
    def __str__(self):
        raise RuntimeError("no text")


class _BrokenDict(dict):
    def __len__(self):
        raise RuntimeError("no length")


class _KeyWithBrokenField:
    def __init__(self):
        self.index = _BrokenDict()

    def __repr__(self):
        return "KeyWithBrokenField()"


def make_config(
    *, patterns=DEFAULT_CODE_VARIABLES_MASK_PATTERNS, ignore=(), mask_urls=True
):
    """Build a masking config, defaulting to the patterns the SDK ships with."""
    return _MaskingConfig.build(
        list(patterns), list(ignore), mask_url_credentials=mask_urls
    )


def mask(value, **kwargs):
    """Run one value through the recursive masker and return the masked result."""
    return _mask_value(value, make_config(**kwargs))


def encode(value, *, limiter=None, **kwargs):
    """Run one top-level variable through the full wire encoder (mask + format)."""
    return _encode_variable(
        value, make_config(**kwargs), limiter or VariableSizeLimiter()
    )


def extract(
    *,
    mask_patterns=DEFAULT_CODE_VARIABLES_MASK_PATTERNS,
    ignore_patterns=DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS,
    **local_vars,
):
    """Serialize a frame's locals. Pass the locals you want as keyword arguments."""
    config = _MaskingConfig.build(list(mask_patterns), list(ignore_patterns), True)
    frame = types.SimpleNamespace(f_locals=local_vars)
    return _serialize_frame_variables(frame, VariableSizeLimiter(), config)


_APP_HEADER = """\
import os
import posthog
from posthog import Posthog
import posthog.request
from posthog.test.capture_helpers import offline_v1_post


posthog.request._capture_session.post = offline_v1_post


def print_event(event):
    print("captured:", event, flush=True)
    return event


def make_client(**options):
    return Posthog(
        "phc_x",
        host="https://eu.i.posthog.com",
        debug=True,
        enable_exception_autocapture=True,
        project_root=os.path.dirname(os.path.abspath(__file__)),
        before_send=print_event,
        **options,
    )
"""


def run_app(tmpdir, body, *, env=None):
    """Write and run a tiny PostHog app that raises an uncaught exception.

    The app already has ``make_client(**options)`` and ``posthog`` imported; the body
    creates the client, defines the failing code, and triggers it. A ``before_send``
    hook prints the autocaptured payload (including ``code_variables``), which is what
    the end-to-end tests assert against. Returns the combined stdout/stderr.
    """
    app = tmpdir.join("app.py")
    app.write(_APP_HEADER + "\n" + dedent(body))
    run_env = {**os.environ, **(env or {})}
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        subprocess.check_output(
            [sys.executable, str(app)],
            stderr=subprocess.STDOUT,
            env=run_env,
            timeout=15,
        )
    return excinfo.value.output.decode("utf-8")


# --- 1. pattern compilation ----------------------------------------------------------


class TestPatternCompilation:
    """Patterns compile into a (substrings, regexes) pair; simple ones take a fast path."""

    def test_simple_case_insensitive_pattern_becomes_a_substring(self):
        # "(?i)password" is just a case-insensitive contains-check -> plain substring
        substrings, regexes = _compile_patterns([r"(?i)password"])
        assert substrings == ["password"]
        assert regexes == []

    def test_complex_pattern_stays_a_regex(self):
        # "^sk_live_" needs anchoring -> kept as a compiled regex
        substrings, regexes = _compile_patterns([r"^sk_live_"])
        assert substrings == []
        assert len(regexes) == 1

    def test_patterns_can_mix_substrings_and_regexes(self):
        substrings, regexes = _compile_patterns([r"(?i)secret", r"^__.*"])
        assert substrings == ["secret"]
        assert len(regexes) == 1

    def test_no_patterns_compiles_to_none(self):
        assert _compile_patterns([]) is None

    def test_substring_match_is_case_insensitive(self):
        patterns = _compile_patterns([r"(?i)password"])
        assert _pattern_matches("MY_PASSWORD", patterns) is True
        assert _pattern_matches("safe_name", patterns) is False

    def test_regex_match_is_anchored_where_the_pattern_says(self):
        patterns = _compile_patterns([r"^__"])
        assert _pattern_matches("__private", patterns) is True  # starts with __
        assert _pattern_matches("trailing__", patterns) is False  # __ not at start


# --- 2. URL credential scrubbing -----------------------------------------------------


class TestUrlCredentialScrubbing:
    """`scheme://user:pass@host` credentials are stripped from any string."""

    @pytest.mark.parametrize(
        "url, secret",
        [
            ("postgresql://warehouse:topsecret@db:26257/x", "topsecret"),
            ("redis://:p4ss@cache:6379", "p4ss"),  # password-only userinfo
            ("mongodb://admin:hush@mongo:27017", "hush"),
            ("https://admin:hush@api.example.com/v1", "hush"),
        ],
    )
    def test_embedded_credentials_are_removed(self, url, secret):
        # scheme://user:<secret>@host  ->  scheme://<redacted>@host
        result = _redact_url_credentials(url)
        assert secret not in result
        assert REDACTED in result

    def test_every_url_in_the_string_is_scrubbed(self):
        # two DSNs in one string -> both credentials gone
        result = _redact_url_credentials("a=postgres://u:p1@h1 b=redis://u:p2@h2")
        assert "p1" not in result and "p2" not in result

    def test_ipv6_host_is_preserved(self):
        # redis://user:<secret>@[::1]:6379  ->  host kept, credential gone
        result = _redact_url_credentials("redis://user:secret@[::1]:6379")
        assert result == "redis://" + REDACTED + "@[::1]:6379"

    @pytest.mark.parametrize(
        "value",
        [
            "ssh://gituser@github.com/repo",  # bare username, no password slot
            "https://api.example.com:8080/v1",  # port but no credentials
            "just a plain string",  # not a URL at all
        ],
    )
    def test_strings_without_credentials_are_left_untouched(self, value):
        assert _redact_url_credentials(value) == value


# --- 2b. Authorization credential scrubbing ------------------------------------------

_BEARER_TOKEN = _key("tok_", "Zx81Qm7Lp2Vb9Nc4")
_BASIC_CREDENTIAL = _key("c3ZjOmZha2Ut", "cGFzcy0xMjM=")  # svc:fake-pass-123


class TestAuthorizationCredentialScrubbing:
    """A `Bearer` or `Basic` credential is removed even when no header name sits next
    to it, so name patterns can't catch it. The scheme stays for context."""

    @pytest.mark.parametrize(
        "value, credential",
        [
            # header pair list: the name is redacted, the value used to survive
            ([("authorization", "Bearer " + _BEARER_TOKEN)], _BEARER_TOKEN),
            # ASGI scope: raw byte headers
            (
                {
                    "headers": [
                        (b"authorization", b"Basic " + _BASIC_CREDENTIAL.encode())
                    ]
                },
                _BASIC_CREDENTIAL,
            ),
            # a local with a neutral name
            ("Basic " + _BASIC_CREDENTIAL, _BASIC_CREDENTIAL),
            # a short Basic credential: `YTpi` is `a:b`
            ("Basic YTpi", "YTpi"),
            # a credential of lowercase letters only
            ("Bearer " + _key("zqwklmno", "pxyzrstu"), _key("zqwklmno", "pxyzrstu")),
            # a DSN after the scheme keeps its own credential redacted
            (
                "Bearer postgresql://alice:" + _key("sunfl", "ower99") + "@db/app",
                _key("sunfl", "ower99"),
            ),
            # a colon or a quote between the scheme and the credential
            ("Bearer: " + _BEARER_TOKEN, _BEARER_TOKEN),
            ("Bearer '" + _BEARER_TOKEN + "'", _BEARER_TOKEN),
        ],
    )
    def test_credential_is_removed(self, value, credential):
        result = json.dumps(mask(value))
        assert credential not in result
        assert REDACTED in result

    def test_scheme_is_kept(self):
        assert mask("Bearer " + _BEARER_TOKEN) == "Bearer " + REDACTED

    @pytest.mark.parametrize(
        "value",
        [
            "basicConfig(level=10)",
            "basic auth",
            "basic: configuration",
            "Bearer token",
            "bearer transportation",
            "the bearer of bad news",
        ],
    )
    def test_prose_is_left_untouched(self, value):
        # name patterns off, so only the Authorization check can change the text
        assert mask(value, patterns=[]) == value


# --- 2c. byte strings and request scopes ---------------------------------------------

_OPAQUE_TOKEN = _key("Zx81Qm7Lp2Vb9Nc4", "Kd83Hs02Lq")


class TestByteStringMasking:
    """Byte strings get the same checks as text. Their repr has quotes, which would
    otherwise turn off the entropy check."""

    @pytest.mark.parametrize("as_bytes", [bytes, bytearray])
    def test_opaque_secret_is_redacted(self, as_bytes):
        assert mask(as_bytes(_OPAQUE_TOKEN.encode())) == REDACTED

    @pytest.mark.parametrize("value", [b"", b"GET", b"/api/items", b"\xff\x00"])
    def test_plain_bytes_keep_their_repr(self, value):
        assert mask(value) == repr(value)

    def test_partly_redacted_bytes_are_sent_as_text(self):
        value = b"theme=dark; ref=" + _OPAQUE_TOKEN.encode()
        assert mask(value) == "theme=dark; ref=" + REDACTED

    def test_over_length_bytes_are_not_scanned(self):
        assert mask(b"a" * (_MAX_VALUE_LENGTH_FOR_PATTERN_MATCH + 1)) == TOO_LONG

    def test_bytes_key_holding_a_secret_is_replaced(self):
        assert mask({_OPAQUE_TOKEN.encode(): 1}) == {redacted_key(0): 1}

    @pytest.mark.parametrize(
        "value, expected",
        [
            ({_OPAQUE_TOKEN}, "{'%s'}" % REDACTED),
            ({_OPAQUE_TOKEN.encode()}, "{b'%s'}" % REDACTED),
            (frozenset([_OPAQUE_TOKEN]), "frozenset({'%s'})" % REDACTED),
            (
                collections.deque([_OPAQUE_TOKEN, "a"], maxlen=5),
                "deque(['%s', 'a'], maxlen=5)" % REDACTED,
            ),
            ({"a": _OPAQUE_TOKEN}.values(), "dict_values(['%s'])" % REDACTED),
            ({"a": _OPAQUE_TOKEN}.items(), "dict_items([('a', '%s')])" % REDACTED),
        ],
        ids=["set", "set-bytes", "frozenset", "deque", "dict_values", "dict_items"],
    )
    def test_secret_in_a_collection_repr_is_redacted(self, value, expected):
        assert mask(value) == expected

    @pytest.mark.parametrize(
        "value, expected",
        [
            ({"beta"}, "{'beta'}"),
            (collections.deque(["a", "b"], maxlen=5), "deque(['a', 'b'], maxlen=5)"),
            ({"a": 1}.keys(), "dict_keys(['a'])"),
        ],
        ids=["set", "deque", "dict_keys"],
    )
    def test_collection_without_a_secret_keeps_its_repr(self, value, expected):
        assert mask(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            collections.deque(["password", "hunter2"]),
            {"password", "hunter2"},
            {("db", "password", "hunter2")},
            {"args": ["password", "x", "hunter2"]}.items(),
        ],
        ids=["deque", "set", "nested-tuple", "dict_items"],
    )
    def test_collection_repr_that_matches_the_mask_is_redacted_whole(self, value):
        assert mask(value) == REDACTED

    def test_bytes_that_write_their_own_repr_are_not_decoded(self):
        class Hidden(bytes):
            def __repr__(self):
                return "<hidden>"

        assert mask(Hidden(b"pin=1234")) == "<hidden>"
        assert mask(Hidden(b"pin=1234; ref=" + _OPAQUE_TOKEN.encode())) == REDACTED

    def test_bytes_subclass_attributes_are_masked_by_name(self):
        class Blob(bytes):
            def __repr__(self):
                return f"Blob({self.password})"

        blob = Blob(b"GET")
        blob.password = "hunter2"

        assert "hunter2" not in json.dumps(mask(blob))

    def test_bytes_subclass_class_members_are_masked_by_name(self):
        class Blob(bytes):
            api_key = "hunter2"

            def __repr__(self):
                return f"Blob({self.api_key})"

        assert "hunter2" not in json.dumps(mask(Blob(b"GET")))


class TestRequestScopeMasking:
    """Credentials in a request scope held by a frame local, as in an ASGI app."""

    def test_asgi_scope_credentials_are_redacted(self):
        token = _OPAQUE_TOKEN.encode()
        out = mask(
            {
                "method": "GET",
                "query_string": b"page=2&k=" + token,
                "headers": [
                    (b"host", b"api.example.com"),
                    (b"cookie", b"theme=dark; sessionid=" + token + b"; lang=en"),
                    (b"x-api-key", b"lowentropyvalue1"),
                    (b"x-custom", token),
                ],
            }
        )
        assert _OPAQUE_TOKEN not in json.dumps(out)
        assert out["method"] == "GET"
        assert out["query_string"] == REDACTED
        assert out["headers"] == [
            ("b'host'", "b'api.example.com'"),
            ("b'cookie'", REDACTED),
            ("b'x-api-key'", REDACTED),
            ("b'x-custom'", REDACTED),
        ]

    @pytest.mark.parametrize(
        "value",
        [
            ("cookie", "theme=dark; sessionid=" + _OPAQUE_TOKEN),
            ("Set-Cookie", "sessionid=" + _OPAQUE_TOKEN + "; Path=/"),
            ("x-api-key", "lowentropyvalue1"),
            # a header pair that is a list, as after a JSON round trip
            ["x-api-key", "lowentropyvalue1"],
            (b"x.api-key", b"lowentropyvalue1"),
            (b"3scale-api-key", b"lowentropyvalue1"),
            # a form field name
            ("user[api_key]", "lowentropyvalue1"),
            ("client api_key", "lowentropyvalue1"),
            ("x-" + "a" * 80 + "-api-key", "lowentropyvalue1"),
            [b"cookie", b"theme=dark; sessionid=" + _OPAQUE_TOKEN.encode()],
            ("_x_token", "lowentropyvalue1"),
            (b"_x_token", b"lowentropyvalue1"),
        ],
    )
    def test_sensitive_name_redacts_its_value(self, value):
        out = mask(value)
        assert type(out) is type(value)
        assert out[1] == REDACTED

    @pytest.mark.parametrize("to_name", [str, str.encode], ids=["str", "bytes"])
    def test_pair_name_too_long_to_scan_redacts_its_value(self, to_name):
        name = to_name("a" * (_MAX_VALUE_LENGTH_FOR_PATTERN_MATCH + 1))
        assert mask((name, "lowentropyvalue1")) == (TOO_LONG, REDACTED)

    def test_namedtuple_iteration_stops_at_the_field_count(self):
        def items():
            yield "x"
            yield "x"
            # Fails here, not by running out of memory, if the bound is lost.
            raise AssertionError("read past the field count")

        class Overlong(collections.namedtuple("Overlong", ["name", "value"])):
            def __iter__(self):
                return items()

        out = mask(Overlong("a", "b"))
        assert (out["name"], out["value"]) == ("x", "x")

    def test_namedtuple_pair_keeps_a_secret_field_name_redacted(self):
        Header = collections.namedtuple("Header", ["name", _OPAQUE_TOKEN])
        assert mask(Header("cookie", "lowentropyvalue1")) == {
            "name": "cookie",
            redacted_key(0): REDACTED,
            "__class__": "Header",
        }

    @pytest.mark.parametrize(
        "key", ["HTTP_COOKIE", "x-api-key", "X-Api-Key", "x_api_key", "private-key"]
    )
    def test_sensitive_key_redacts_its_value(self, key):
        assert mask({key: "lowentropyvalue1"}) == {key: REDACTED}

    def test_bytes_header_key_redacts_its_value(self):
        assert mask({b"x-api-key": b"lowentropyvalue1"}) == {redacted_key(0): REDACTED}

    def test_namedtuple_pair_redacts_its_value(self):
        Header = collections.namedtuple("Header", ["name", "value"])
        assert mask(Header("x-api-key", "lowentropyvalue1")) == {
            "name": "x-api-key",
            "value": REDACTED,
            "__class__": "Header",
        }

    @pytest.mark.parametrize(
        "name",
        [
            "cookie",
            "cookies",
            "_cookies",
            "set_cookie",
            "session",
            "sessionid",
            "session_id",
            "_session_key",
            "sid",
            "csrf",
        ],
    )
    def test_variable_with_a_sensitive_exact_name_is_redacted(self, name):
        assert extract(**{name: "k3x9q7m2z8w4b6n1"}) == {name: REDACTED}

    @pytest.mark.parametrize(
        "key", ["sessionid", "Session-Id", "HTTP_COOKIE", "X-CSRF", "X-XSRF", b"sid"]
    )
    def test_key_with_a_sensitive_exact_name_redacts_its_value(self, key):
        assert REDACTED in mask({key: "k3x9q7m2z8w4b6n1"}).values()

    def test_slot_with_a_sensitive_exact_name_is_redacted(self):
        class Request:
            __slots__ = ("path", "sessionid")

            def __init__(self):
                self.path = "/x"
                self.sessionid = "k3x9q7m2z8w4b6n1"

            def __repr__(self):
                return f"Request({self.path}, {self.sessionid})"

        out = mask(Request())
        assert out["sessionid"] == REDACTED
        assert "k3x9q7m2z8w4b6n1" not in json.dumps(out)

    @pytest.mark.parametrize("name", ["session", "sid", "_session"])
    def test_session_names_redact_text_only(self, name):
        for text in ("k3x9q7m2z8w4b6n1", b"k3x9q7m2z8w4b6n1"):
            assert mask({name: text}) == {name: REDACTED}
            assert mask((name, text)) == (name, REDACTED)
            assert extract(**{name: text}) == {name: REDACTED}

    def test_session_object_is_traversed_instead_of_redacted(self):
        class HttpSession:
            def __init__(self):
                self.verify = True
                self.headers = {"x-api-key": "lowentropyvalue1", "accept": "*/*"}

        expected = {
            "verify": True,
            "headers": {"x-api-key": REDACTED, "accept": "*/*"},
        }
        out = mask({"session": HttpSession()})["session"]
        assert {k: v for k, v in out.items() if k != "__class__"} == expected
        assert mask({"session": {"user_id": 5}}) == {"session": {"user_id": 5}}
        assert mask(("sid", 42)) == ("sid", 42)
        assert json.loads(extract(session={"user_id": 5})["session"]) == {"user_id": 5}

    @pytest.mark.parametrize("name", ["pass", "pass_", "pw", "_pw"])
    def test_password_names_are_matched_whole(self, name):
        assert mask({name: "hunter2", "passenger": "bob"}) == {
            name: REDACTED,
            "passenger": "bob",
        }
        assert mask((name, "hunter2")) == (name, REDACTED)
        assert extract(**{name: "hunter2"}) == {name: REDACTED}

    def test_cookie_names_redact_any_value(self):
        assert mask({"cookies": {"theme": "dark"}}) == {"cookies": REDACTED}

    def test_names_that_only_contain_a_sensitive_exact_name_are_kept(self):
        value = {
            "cookie_consent": True,
            "note": "cookie banner dismissed",
            "session_count": 3,
            "side": "left",
            "csrf_exempt": True,
        }
        assert mask(value) == value
        assert extract(cookies_enabled=False) == {"cookies_enabled": "False"}

    def test_sensitive_exact_names_are_redacted_with_custom_patterns(self):
        value = {"password": "xyz", "session": "abc", "cookie": "c", "bank": "1"}
        assert mask(value, patterns=["(?i)bank"]) == {
            "password": "xyz",
            "session": REDACTED,
            "cookie": REDACTED,
            "bank": REDACTED,
        }

    def test_sensitive_exact_names_are_kept_when_name_masking_is_off(self):
        assert mask(("cookie", "theme=dark"), patterns=[]) == ("cookie", "theme=dark")
        assert mask({"session": "abc"}, patterns=[]) == {"session": "abc"}

    @pytest.mark.parametrize(
        "value",
        [
            ("host", "api.example.com"),
            ["content-type", "text/html"],
            # three items are not a pair
            ("api_key_name", "plain", "b"),
        ],
    )
    def test_other_sequences_keep_their_values(self, value):
        assert mask(value)[1] in ("api.example.com", "text/html", "plain")

    def test_plain_keys_with_hyphens_are_kept(self):
        value = {"content-type": "text/html", "x-request-id": "abc"}
        assert mask(value) == value

    def test_hyphenated_word_ending_in_sk_is_not_matched_as_a_key_prefix(self):
        value = {"risk-score": 1, "task-id": 42, "disk-usage": "9G", "Kiosk-Mode": "on"}
        assert mask(value) == value
        assert mask(("risk-level", "high")) == ("risk-level", "high")

    @pytest.mark.parametrize("name", ["x-api-key", "db-pass", "task-api-key"])
    def test_hyphenated_credential_name_redacts_its_value(self, name):
        assert mask({name: "hunter2"}) == {name: REDACTED}

    @pytest.mark.parametrize(
        "name",
        [
            "X-Amz-Security-Token",
            "X-Shopify-Access-Token",
            "X-Hasura-Admin-Secret",
            "X-Firebase-Auth-Token",
            "X-Cloudflare-Api-Key",
        ],
    )
    def test_title_case_header_name_redacts_its_value(self, name):
        assert mask((name, "lowentropyvalue1"))[1] == REDACTED
        assert mask((name.encode(), b"lowentropyvalue1"))[1] == REDACTED

    def test_secret_first_item_does_not_redact_its_neighbour(self):
        secret = _key("sk_live_", "4eC39HqLyjWDarjtT1zdp7dc")
        assert mask((secret, "plain-value")) == (REDACTED, "plain-value")


# --- 2d. secrets embedded in a larger string -----------------------------------------


class _SlottedSession:
    __slots__ = ("user", "ref")

    def __init__(self, user, ref):
        self.user = user
        self.ref = ref

    def __repr__(self):
        return f"SlottedSession(user={self.user!r}, ref={self.ref!r})"


class TestEmbeddedSecretMasking:
    """A secret-looking token is redacted where it sits in a longer string or a repr. The
    text around it stays."""

    @pytest.mark.parametrize(
        "template",
        [
            "theme=dark; ref={}",
            "ref={}; Path=/; HttpOnly",
            '{{"ref": "{}"}}',
            "https://x.test/cb?code={}",
            "https://x.test/cb#ref={}",
            "https://x.test/cb?code={}#done",
            "user logged in with {} ok",
            "{};",
            "{},{}",
            "'{}'",
            "line1\n{}\nline3",
        ],
    )
    def test_token_in_a_string_is_redacted(self, template):
        assert mask(template.format(_OPAQUE_TOKEN, _OPAQUE_TOKEN)) == template.format(
            REDACTED, REDACTED
        )

    @pytest.mark.parametrize(
        "value, expected",
        [
            (ValueError(_OPAQUE_TOKEN), "ValueError('%s')" % REDACTED),
            (KeyError(_OPAQUE_TOKEN), "KeyError('%s')" % REDACTED),
            (
                _SlottedSession("bob", _OPAQUE_TOKEN),
                "SlottedSession(user='bob', ref='%s')" % REDACTED,
            ),
        ],
    )
    def test_token_in_a_repr_is_redacted(self, value, expected):
        assert mask(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "see /usr/local/lib/python3.11/site-packages/requests/adapters.py:519",
            "GET /api/projects/12345/feature_flags/evaluation_reasons ok",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "application/vnd.api+json, text/html",
            "s3://my-bucket/uploads/2026/12/IMG_20261221_101530.jpg",
            "cd /Users/bob/Projects/MyApp2/Sources/AppDelegate",
            "GET /api/v2/Organizations/Members/ListAll/PageSize50/Sorted ok",
        ],
    )
    def test_paths_and_media_types_are_kept(self, value):
        assert mask(value) == value

    def test_token_in_a_path_segment_is_redacted(self):
        assert (
            mask("GET /api/sessions/%s/events ok" % _OPAQUE_TOKEN)
            == "GET /api/sessions/%s/events ok" % REDACTED
        )

    @pytest.mark.parametrize(
        "make",
        [
            lambda token: functools.partial(print, token),
            lambda token: _SlottedSession("bob", token).__repr__,
            lambda token: __import__("pathlib").PurePosixPath("/tmp/" + token),
        ],
        ids=["partial", "bound-method", "path"],
    )
    def test_token_in_an_opaque_object_is_redacted(self, make):
        out = mask(make(_OPAQUE_TOKEN))
        assert _OPAQUE_TOKEN not in out
        assert REDACTED in out

    @pytest.mark.parametrize(
        "value",
        [
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "User(id=12345, email='bob.smith42@example.com', name='Bob Smith')",
            "Box(db.example.com/us-east-1)",
            "GET /api/v1/users/12345/orders?page=2&limit=50 HTTP/1.1",
            "https://github.com/PostHog/posthog-python/blob/7e900994a1b2c3d4/client.py",
            "/app/.venv/lib/python3.12/site-packages/starlette/middleware/base.py",
            "SELECT id, name FROM users WHERE created_at > '2026-01-01'",
            "trace_id=4bf92f3577b34da6a3ce929d0e0e4736 span_id=00f067aa0ba902b7",
            "UUID('550e8400-e29b-41d4-a716-446655440000')",
            "ModelConfig(model='claude-sonnet-4-20250514', max_output=1024)",
            "posthog-python/8.19.1 CPython/3.12.4 Darwin/27.3.0",
            "timeout=30.0s retries=3 endpoint=api.example.com:443",
        ],
    )
    def test_structured_text_without_a_secret_is_kept(self, value):
        assert mask(value) == value

    def test_embedded_tokens_are_kept_when_secret_detection_is_off(self):
        value = "theme=dark; ref=" + _OPAQUE_TOKEN
        config = _MaskingConfig.build(
            list(DEFAULT_CODE_VARIABLES_MASK_PATTERNS), [], detect_secrets=False
        )
        assert _mask_value(value, config) == value


# --- 3. scalar masking ---------------------------------------------------------------


class TestScalarMasking:
    """Simple scalars pass through untouched; non-finite floats become strings."""

    @pytest.mark.parametrize("value", [None, True, False, 42, -7, 3.14, "plain text"])
    def test_safe_scalars_pass_through_unchanged(self, value):
        assert mask(value) == value

    @pytest.mark.parametrize(
        "value, expected",
        [(float("nan"), "nan"), (float("inf"), "inf"), (float("-inf"), "-inf")],
    )
    def test_non_finite_floats_become_strings(self, value, expected):
        # NaN/Infinity are invalid JSON, so they are rendered as strings instead
        assert mask(value) == expected

    def test_non_finite_floats_are_converted_even_when_nested(self):
        # [inf, 2.0]  ->  ["inf", 2.0]   (so json.dumps never sees a NaN/Infinity token)
        assert mask([float("inf"), 2.0]) == ["inf", 2.0]


# --- 4. string masking ---------------------------------------------------------------


class TestStringMasking:
    """A string is redacted by content, capped by length, and scrubbed of URL creds."""

    def test_plain_string_passes_through(self):
        assert mask("hello world") == "hello world"

    def test_string_matching_a_pattern_is_redacted(self):
        # the value itself contains "password" -> redact the whole string
        assert mask("contains_password_here") == REDACTED

    def test_overly_long_string_is_replaced(self):
        # too long to scan within budget -> placeholder, not the raw value
        assert mask("x" * (_MAX_VALUE_LENGTH_FOR_PATTERN_MATCH + 1)) == TOO_LONG

    def test_url_credentials_are_scrubbed_even_with_no_mask_patterns(self):
        # name masking off, URL scrubbing on (they are independent toggles)
        result = mask("postgresql://user:p4ss@host/db", patterns=[])
        assert "p4ss" not in result
        assert REDACTED in result

    def test_url_scrubbing_can_be_turned_off(self):
        result = mask("postgresql://user:p4ss@host/db", patterns=[], mask_urls=False)
        assert result == "postgresql://user:p4ss@host/db"

    def test_signed_url_is_redacted(self):
        # an Azure SAS URL carries its signature in the `sig` query parameter
        url = "https://acct.blob.core.windows.net/c/f?sv=2022-11-02&sp=r&sig=" + _key(
            "q2VxT8", "fKz1aB3dE%3D"
        )
        assert mask(url) == REDACTED

    @pytest.mark.parametrize("value", ["design", "signal_handler", "/signup?step=2"])
    def test_sig_inside_other_words_is_left_untouched(self, value):
        assert mask(value) == value


# --- 5. collection masking -----------------------------------------------------------


class TestCollectionMasking:
    """Dicts, lists and tuples are walked; size, depth and cycles are all bounded."""

    def test_safe_dict_is_unchanged(self):
        # {"name": "test", "value": 123}  ->  unchanged
        assert mask({"name": "test", "value": 123}) == {"name": "test", "value": 123}

    @pytest.mark.parametrize("name", ["password", "Proxy-Authorization", "db.password"])
    def test_dict_key_matching_a_pattern_redacts_its_value(self, name):
        # {"password": ...}  ->  value redacted on the strength of the key name alone
        assert mask({name: "anything"}) == {name: REDACTED}

    def test_dict_value_matching_a_pattern_is_redacted(self):
        # {"note": "...password..."}  ->  value redacted because the value matches
        assert mask({"note": "contains_password_here"}) == {"note": REDACTED}

    def test_nested_dict_is_masked_at_every_depth(self):
        # {"l1": {"l2": {"api_key": <secret>, "safe": "ok"}}}
        out = mask({"l1": {"l2": {"api_key": "xyz", "safe": "ok"}}})
        assert out["l1"]["l2"]["api_key"] == REDACTED
        assert out["l1"]["l2"]["safe"] == "ok"

    def test_list_items_are_masked_individually(self):
        # ["safe", "...password...", "safe2"]  ->  only the middle item is redacted
        assert mask(["safe", "contains_password_here", "safe2"]) == [
            "safe",
            REDACTED,
            "safe2",
        ]

    def test_tuple_stays_a_tuple(self):
        # ("a", "secret_token", "b")  ->  still a tuple, middle redacted by value
        out = mask(("a", "secret_token", "b"))
        assert isinstance(out, tuple)
        assert out == ("a", REDACTED, "b")

    def test_list_of_dicts_is_masked(self):
        # [{"id": 1, "password": <secret>}, {"id": 2, "value": "ok"}]
        out = mask([{"id": 1, "password": "x"}, {"id": 2, "value": "ok"}])
        assert out == [{"id": 1, "password": REDACTED}, {"id": 2, "value": "ok"}]

    def test_overly_long_dict_key_replaces_only_that_entry(self):
        # {"short": "ok", <very long key>: ..., "password": ...}  ->  the long key is too
        # long to scan, so the key itself is replaced along with its value
        long_key = "k" * 20000
        out = mask({"short": "ok", long_key: "v", "password": "x"})
        assert out == {
            "short": "ok",
            redacted_key(0): TOO_LONG,
            "password": REDACTED,
        }

    @pytest.mark.parametrize(
        "build",
        [
            lambda n: {f"key{i}": i for i in range(n)},
            lambda n: list(range(n)),
            lambda n: tuple(range(n)),
        ],
        ids=["dict", "list", "tuple"],
    )
    def test_collection_with_too_many_items_is_replaced(self, build):
        # over the item cap -> placeholder; comfortably under it -> masked normally
        assert mask(build(_MAX_COLLECTION_ITEMS_TO_SCAN + 1)) == TOO_LONG
        assert mask(build(2)) != TOO_LONG

    def test_circular_dict_reference_is_detected(self):
        # d = {"key": "value", "self": d}
        d = {"key": "value"}
        d["self"] = d
        out = mask(d)
        assert out["key"] == "value"
        assert out["self"] == "<circular ref>"

    def test_circular_list_reference_is_detected(self):
        # items = ["item", items]
        items = ["item"]
        items.append(items)
        out = mask(items)
        assert out[0] == "item"
        assert out[1] == "<circular ref>"

    def test_non_string_dict_key_is_coerced_to_stay_serializable(self):
        # {(1, 2): "ok"}  ->  key stringified so the masked dict is always JSON-safe
        assert mask({(1, 2): "ok"}) == {"(1, 2)": "ok"}

    def test_non_string_dict_key_matching_a_pattern_is_replaced_with_its_value(self):
        # a stringified key is a repr, so a pattern match can mean the key text holds the
        # secret itself: the key is replaced, not only its value
        assert mask({("db", "password"): "x"}) == {redacted_key(0): REDACTED}

    def test_credentials_inside_a_namedtuple_key_do_not_leak(self):
        # a connection pool keyed by a namedtuple that embeds proxy credentials, like
        # aiohttp's ConnectionKey(..., proxy_auth=BasicAuth(login, password))
        Auth = collections.namedtuple("Auth", "login password")
        PoolKey = collections.namedtuple("PoolKey", "host port proxy_auth")
        key = PoolKey("api.example.com", 443, Auth("proxy-user", "hunter2-proxy-pw"))
        out = mask({"_conns": {key: ["conn"]}, "_limit": 100})
        assert out == {"_conns": {redacted_key(0): REDACTED}, "_limit": 100}
        assert "hunter2-proxy-pw" not in json.dumps(out)

    @pytest.mark.parametrize(
        "value, expected",
        [
            (
                {("a", "password"): 1, ("b", "password"): 2, "ok": 3},
                {redacted_key(0): REDACTED, redacted_key(1): REDACTED, "ok": 3},
            ),
            (
                {
                    "postgres://alice:p1@db.example.com/prod": "A",
                    "postgres://bob:p2@db.example.com/prod": "B",
                },
                {
                    f"postgres://{REDACTED}@db.example.com/prod": "A",
                    redacted_key(0): "B",
                },
            ),
            (
                {("a", "password"): 1, redacted_key(0): 2},
                {redacted_key(0): REDACTED, redacted_key(1): 2},
            ),
        ],
        ids=[
            "two-replaced-keys",
            "urls-differing-in-credentials",
            "literal-placeholder",
        ],
    )
    def test_keys_that_end_up_with_the_same_text_keep_their_own_entries(
        self, value, expected
    ):
        assert mask(value) == expected

    @pytest.mark.parametrize(
        "secret_key, expected_value",
        [
            # no pattern matches, so only the key is replaced and the value is kept
            (_key("AKIA", "IOSFODNN7EXAMPLE"), "customer-1"),
            # `sk_` also matches a pattern, which must not keep the key as a name
            (_key("sk_live_", "4eC39HqLyjWDarjtT1zdp7dc"), REDACTED),
            # a query cache keyed by SQL: the text matches a pattern but is not a name
            ("SELECT * FROM users WHERE auth_token = 'abc123'", REDACTED),
        ],
        ids=["aws-key-id", "stripe-key", "sql-with-a-token"],
    )
    def test_string_key_that_holds_a_secret_is_replaced(
        self, secret_key, expected_value
    ):
        assert mask({secret_key: "customer-1"}) == {redacted_key(0): expected_value}

    @pytest.mark.parametrize(
        "build_key",
        [
            lambda secret: ("admin", secret),
            lambda secret: _Login("admin", secret),
        ],
        ids=["tuple", "frozen-dataclass"],
    )
    def test_non_string_key_holding_an_unnamed_secret_is_replaced(self, build_key):
        # the key's repr has quotes and brackets, which turn off the entropy check, so
        # the parts of the key are masked one by one
        secret = "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH"
        out = mask({build_key(secret): "client"})
        assert out == {redacted_key(0): "client"}

    @pytest.mark.parametrize(
        "key, expected_value",
        [
            # no key text, so nothing shows whether the key names a secret
            (_UnprintableKey(), REDACTED),
            # the key text is known, but masking the parts of the key raises
            (_KeyWithBrokenField(), "hunter2"),
        ],
        ids=["str-raises", "key-probe-raises"],
    )
    def test_key_that_cannot_be_read_does_not_stop_masking(self, key, expected_value):
        # a raise must not abort masking, because the fallback repr of the whole dict
        # skips the entropy check for every other entry
        out = mask({"note": "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH", key: "hunter2"})
        assert out == {"note": REDACTED, redacted_key(0): expected_value}

    def test_url_credentials_are_scrubbed_from_a_string_key(self):
        out = mask({"postgres://app:hunter2@db.example.com/prod": "pool"})
        assert out == {f"postgres://{REDACTED}@db.example.com/prod": "pool"}

    def test_non_string_dict_key_does_not_defeat_value_masking(self):
        # a tuple key used to break json.dumps and fall back to a repr of the *original*
        # dict, leaking everything - the value must still be masked structurally
        class Conn:
            def __init__(self):
                self.password = "hunter2"

            def __repr__(
                self,
            ):  # repr hides the field name, so only name-masking saves it
                return f"Conn({self.password})"

        out = mask({(1, 2): Conn()})
        assert out["(1, 2)"]["password"] == REDACTED
        assert "hunter2" not in str(out)

    def test_sequence_subclass_that_cannot_be_rebuilt_falls_back_to_a_list(self):
        # a subclass whose __new__ won't take a single iterable must not raise out of
        # masking (which would repr the original); its items are already masked
        class Pair(tuple):
            def __new__(cls, a, b):
                return super().__new__(cls, (a, b))

        assert mask(Pair("ok", "contains_password_here")) == ["ok", REDACTED]

    def test_total_node_budget_caps_runaway_structures(self):
        # depth and per-collection caps are per-level; a moderately wide+deep tree still
        # blows past the *total* node budget -> truncated, so masking stays cheap
        def tree(width, depth):
            if depth == 0:
                return {}
            return {f"k{i}": tree(width, depth - 1) for i in range(width)}

        assert TOO_LONG in json.dumps(mask(tree(8, 3)))  # ~580 nodes, over the budget
        assert TOO_LONG not in json.dumps(mask(tree(4, 2)))  # ~20 nodes, well under

    def test_key_probes_share_the_node_budget(self):
        # object keys that point back to their dict must not make each key probe walk
        # the whole graph again, which grows exponentially with the number of keys
        class Tree:
            def __init__(self):
                self.children = {}

        class Node:
            def __init__(self, parent):
                self.parent = parent

        root = Tree()
        for i in range(_MAX_COLLECTION_ITEMS_TO_SCAN):
            root.children[Node(root)] = i

        out = mask(root)
        assert out["children"] == {
            redacted_key(i): i for i in range(_MAX_COLLECTION_ITEMS_TO_SCAN)
        }

    def test_key_probe_does_not_hide_a_value_the_key_shares(self):
        # probing the key must not mark its parts visited for the value traversal, which
        # would render the value as a circular ref
        login = _Login("admin", "1234")
        assert mask({(login,): login}) == {
            "(_Login(user='admin', code='1234'),)": {
                "user": "admin",
                "code": "1234",
                "__class__": "_Login",
            }
        }


# --- 6. object traversal -------------------------------------------------------------


class TestObjectTraversal:
    """Custom objects are decomposed into their real fields, so a `password` attribute
    is caught by name instead of leaking through repr()."""

    def test_dataclass_is_decomposed_into_its_fields(self):
        # Config(host="db", user="wh", password=<secret>)  ->  dict; password redacted
        @dataclass
        class Config:
            host: str
            user: str
            password: str

        out = mask(Config("db.example.com", "warehouse", "uHjH9secret"))
        assert out["host"] == "db.example.com"
        assert out["user"] == "warehouse"
        assert out["password"] == REDACTED
        assert "Config" in out["__class__"]
        assert "uHjH9secret" not in str(out)

    def test_plain_object_is_decomposed_via_its_dict(self):
        # obj.username="alice", obj.api_key=<secret>
        class Credentials:
            def __init__(self):
                self.username = "alice"
                self.api_key = "sk_live_abc123"

        out = mask(Credentials())
        assert out["username"] == "alice"
        assert out["api_key"] == REDACTED
        assert "sk_live_abc123" not in str(out)

    def test_object_nested_in_a_tuple_is_still_masked(self):
        # (Config(password=<secret>), Inputs(schema_name="traffic"))
        @dataclass
        class Config:
            host: str
            password: str

        @dataclass
        class Inputs:
            schema_name: str

        out = mask((Config("db", "topsecret"), Inputs("traffic")))
        assert out[0]["host"] == "db"
        assert out[0]["password"] == REDACTED
        assert out[1]["schema_name"] == "traffic"
        assert "topsecret" not in str(out)

    def test_object_with_too_many_attributes_is_replaced(self):
        class Wide:
            def __init__(self, n):
                for i in range(n):
                    setattr(self, f"attr{i}", i)

        assert mask(Wide(_MAX_COLLECTION_ITEMS_TO_SCAN + 1)) == TOO_LONG
        assert isinstance(mask(Wide(2)), dict)

    def test_shallow_object_secret_is_redacted_by_name(self):
        # Box(password=<secret>)  ->  field redacted, secret absent
        @dataclass
        class Box:
            password: str

        out = mask(Box("hunter2"))
        assert out["password"] == REDACTED
        assert "hunter2" not in str(out)

    @pytest.mark.parametrize("depth", [_MAX_MASK_DEPTH, _MAX_MASK_DEPTH + 5])
    def test_secret_past_the_depth_limit_does_not_leak(self, depth):
        # Node(Node(...Node(Box(password=<secret>))))  nested past the depth cap.
        # Box.__repr__ hides the field name, so only name-based traversal could catch
        # it - past the cap we must fail closed and never emit the repr.
        @dataclass
        class Box:
            password: str

            def __repr__(self):
                return f"Box({self.password})"

        class Node:
            def __init__(self, child):
                self.child = child

        value = Box("hunter2")
        for _ in range(depth):
            value = Node(value)
        assert "hunter2" not in str(mask(value))

    def test_structure_past_the_depth_limit_degrades_to_a_placeholder(self):
        # [[[ ... ["leaf"] ... ]]] nested past the cap  ->  placeholder, leaf dropped
        value = "leaf"
        for _ in range(_MAX_MASK_DEPTH + 1):
            value = [value]
        out = mask(value)
        assert TOO_LONG in str(out)
        assert "leaf" not in str(out)

    def test_namedtuple_is_decomposed_by_field_name(self):
        # Creds(user="alice", password=<secret>)  ->  dict; password redacted by name
        Creds = collections.namedtuple("Creds", ["user", "password"])
        out = mask(Creds("alice", "uHjH9secret"))
        assert out["user"] == "alice"
        assert out["password"] == REDACTED
        assert "Creds" in out["__class__"]
        assert "uHjH9secret" not in str(out)

    def test_namedtuple_field_is_caught_by_name_not_repr(self):
        # a custom __repr__ that hides the field names can't relabel a sensitive field
        # out of the mask: we traverse the real fields, not the repr
        class Token(collections.namedtuple("Token", ["label", "secret"])):
            def __repr__(self):
                return f"<{self.label}>"

        out = mask(Token("prod", "sk_live_xyz"))
        assert out["secret"] == REDACTED
        assert "sk_live_xyz" not in str(out)

    def test_sensitively_named_property_is_not_leaked_through_repr(self):
        # a @property lives on the class, not in __dict__, so attribute traversal never
        # sees it - but a custom __repr__ can expose it. Catch it by name, don't repr.
        class Config:
            @property
            def password(self):
                return "hunter2"

            def __repr__(self):  # hides the field name, so the repr scan can't catch it
                return f"Config({self.password})"

        out = mask(Config())
        assert out["password"] == REDACTED
        assert "Config" in out["__class__"]
        assert "hunter2" not in str(out)

    def test_sensitively_named_cached_property_is_not_leaked(self):
        # functools.cached_property is a class descriptor until first access, so an
        # un-accessed one isn't in __dict__ either - catch it by name like @property
        class Client:
            @functools.cached_property
            def api_key(self):
                return "sk_live_xyz"

            def __repr__(self):
                return f"Client({self.api_key})"

        out = mask(Client())
        assert out["api_key"] == REDACTED
        assert "sk_live_xyz" not in str(out)

    def test_sensitively_named_slot_is_redacted_by_name(self):
        # a __slots__ value lives outside __dict__; a custom __repr__ that hides the slot
        # name would otherwise leak it, so catch the slot by name
        class Session:
            __slots__ = ("token",)

            def __init__(self, token):
                self.token = token

            def __repr__(self):  # hides the slot name
                return f"Session({self.token})"

        out = mask(Session("sk_live_xyz"))
        assert out["token"] == REDACTED
        assert "sk_live_xyz" not in str(out)

    def test_sensitively_named_class_attribute_is_redacted_by_name(self):
        # a class-level data attribute also lives outside instance __dict__; redact it by
        # name so a custom __repr__ can't leak it
        class Config:
            password = "hunter2"

            def __repr__(self):
                return f"Config({self.password})"

        out = mask(Config())
        assert out["password"] == REDACTED
        assert "hunter2" not in str(out)

    def test_non_sensitive_members_are_left_to_the_normal_repr(self):
        # only members whose *name* matches the mask are redacted; a plain property/slot
        # must not trip redaction (and no getter is ever called)
        class Box:
            __slots__ = ("region",)

            def __init__(self):
                self.region = "us-east-1"

            @property
            def host(self):
                return "db.example.com"

            def __repr__(self):
                return f"Box({self.host}/{self.region})"

        assert mask(Box()) == "Box(db.example.com/us-east-1)"


# --- 7. opaque repr fallback ---------------------------------------------------------


class TestOpaqueReprFallback:
    """Slotted objects have no __dict__ to walk, so they fall back to a fail-closed
    repr: keep it only if nothing about it looks sensitive."""

    def test_repr_is_kept_when_nothing_looks_sensitive(self):
        class Point:
            __slots__ = ("x", "y")

            def __repr__(self):
                return "Point(x=1, y=2)"

        assert _safe_repr(Point(), make_config()) == "Point(x=1, y=2)"

    def test_whole_value_is_redacted_when_repr_mentions_a_secret(self):
        # repr embeds the word "password" -> redact the entire repr, don't emit it.
        # No maskable member here (empty slots), so this exercises the repr fallback.
        class Creds:
            __slots__ = ()

            def __repr__(self):
                return "Creds(password=s3cr3t)"

        assert _safe_repr(Creds(), make_config()) == REDACTED
        assert mask(Creds()) == REDACTED  # same outcome through the masker

    def test_broken_repr_yields_a_type_placeholder(self):
        # a __repr__ that raises must neither crash capture nor leak its fields
        class Boom:
            __slots__ = ("secret",)

            def __init__(self):
                self.secret = "leak123"

            def __repr__(self):
                raise RuntimeError("boom")

        result = _safe_repr(Boom(), make_config())
        assert "leak123" not in result
        assert result.startswith("<") and result.endswith(">")
        assert "Boom" in result  # a type-name placeholder, nothing from the instance

    def test_overly_long_repr_is_redacted(self):
        # a repr too long to scan can't be vouched for -> redact it whole
        class Huge:
            __slots__ = ("payload",)

            def __init__(self, payload):
                self.payload = payload

            def __repr__(self):
                return self.payload

        payload = "topsecret" + "x" * (_MAX_VALUE_LENGTH_FOR_PATTERN_MATCH + 1)
        assert _safe_repr(Huge(payload), make_config()) == REDACTED

    def test_url_credentials_in_repr_are_scrubbed(self):
        # repr embeds a connection string -> credential scrubbed, rest of repr kept
        class Conn:
            __slots__ = ()

            def __repr__(self):
                return "Conn(url=postgresql://user:leakpw@db/app)"

        assert "leakpw" not in _safe_repr(Conn(), make_config())
        assert "leakpw" in _safe_repr(Conn(), make_config(mask_urls=False))


# --- 8. variable encoding ------------------------------------------------------------


class TestVariableEncoding:
    """The top-level encoder decides the wire format: numbers stay raw, everything else
    becomes a string, and the size budget is enforced."""

    @pytest.mark.parametrize("value", [0, 42, -7, 3.14, 1.0])
    def test_numbers_stay_raw_json_numbers(self, value):
        assert encode(value) == value

    def test_none_and_booleans_become_strings(self):
        assert encode(None) == "None"
        assert encode(True) == "True"
        assert encode(False) == "False"

    @pytest.mark.parametrize(
        "value, expected",
        [(float("nan"), "nan"), (float("inf"), "inf"), (float("-inf"), "-inf")],
    )
    def test_non_finite_floats_become_strings(self, value, expected):
        assert encode(value) == expected

    def test_string_is_emitted_unchanged(self):
        assert encode("hello world") == "hello world"

    def test_dict_becomes_a_json_string(self):
        # {"name": "test", "value": 123}  ->  '{"name": "test", "value": 123}'
        assert (
            encode({"name": "test", "value": 123}) == '{"name": "test", "value": 123}'
        )

    def test_nested_non_finite_floats_keep_the_json_strict_valid(self):
        # {"ratio": inf, "ok": 1.5}  ->  inf becomes "inf", output parses as strict JSON
        out = encode({"ratio": float("inf"), "ok": 1.5})
        assert "NaN" not in out and "Infinity" not in out
        assert json.loads(out) == {"ratio": "inf", "ok": 1.5}

    def test_value_is_truncated_to_the_length_budget(self):
        out = encode("a" * 2000)
        assert len(out) == 1024
        assert out.endswith("...")

    def test_value_is_dropped_when_the_shared_budget_is_exhausted(self):
        limiter = VariableSizeLimiter(max_size=4)
        assert encode("ok", limiter=limiter) == "ok"  # 2 bytes fit
        assert encode("overflow", limiter=limiter) is None  # budget already spent

    def test_dict_with_a_non_string_key_encodes_to_valid_json(self):
        # the tuple key used to break json.dumps and leak a repr of the original dict;
        # now it stays strict JSON with the sensitive value masked
        out = encode({(1, 2): {"password": "hunter2"}})
        assert json.loads(out) == {"(1, 2)": {"password": REDACTED}}
        assert "hunter2" not in out

    def test_namedtuple_encodes_to_valid_json(self):
        # Creds(user, password)  ->  a JSON object keyed by field name, password masked
        Creds = collections.namedtuple("Creds", ["user", "password"])
        out = encode(Creds("alice", "hunter2"))
        assert json.loads(out)["password"] == REDACTED
        assert "hunter2" not in out


# --- 9. frame variable extraction ----------------------------------------------------


class TestFrameVariableExtraction:
    """Reading a frame's locals: ignored names dropped, masked names redacted, scalars
    ordered ahead of complex values."""

    def test_simple_and_complex_locals_are_serialized(self):
        # locals: count=3 (scalar), data={"a": 1} (complex)
        out = extract(count=3, data={"a": 1})
        assert out == {"count": 3, "data": '{"a": 1}'}

    def test_ignored_names_are_skipped(self):
        # locals: visible=1, __hidden=2  ->  __hidden dropped by the ignore patterns
        assert extract(visible=1, __hidden=2) == {"visible": 1}

    def test_variable_whose_name_matches_the_mask_is_redacted_whole(self):
        # a local named "password" is redacted without inspecting its value at all
        assert extract(password="anything") == {"password": REDACTED}

    def test_scalars_come_first_then_complex_values_each_group_sorted(self):
        # scalars z, a  +  complex data, m  ->  a, z, then data, m
        out = extract(z=1, a=2, m=[1], data={"k": 1})
        assert list(out) == ["a", "z", "data", "m"]

    def test_patterns_are_compiled_once_per_capture(self, monkeypatch):
        # A multi-frame in-app stack must compile the mask/ignore patterns ONCE for the
        # whole capture, not once per frame (the regression this refactor fixes).
        from posthog import exception_utils

        # Each frame carries a local so it has something to serialize.
        def deepest(note):
            raise ValueError(note)

        def middle(note):
            deepest(note)

        def outer(note):
            middle(note)

        try:
            outer("boom")
        except ValueError:
            exc_info = sys.exc_info()

        tb_frames = list(iter_stacks(exc_info[2]))
        assert len(tb_frames) >= 3  # several in-app frames to process
        frames = [{"in_app": True} for _ in tb_frames]
        all_exceptions = [{"stacktrace": {"frames": frames}}]

        compile_calls = []
        real_compile = exception_utils._compile_patterns
        monkeypatch.setattr(
            exception_utils,
            "_compile_patterns",
            lambda patterns: compile_calls.append(patterns) or real_compile(patterns),
        )

        attach_code_variables_to_frames(
            all_exceptions,
            exc_info,
            list(DEFAULT_CODE_VARIABLES_MASK_PATTERNS),
            list(DEFAULT_CODE_VARIABLES_IGNORE_PATTERNS),
        )

        # exactly two compiles (mask + ignore) regardless of how many frames there are
        assert len(compile_calls) == 2
        # and multiple frames really were processed
        assert sum("code_variables" in frame for frame in frames) >= 2


def _raise(marker, cause=None):
    raise ValueError(marker) from cause


def _caught(marker, cause=None):
    try:
        _raise(marker, cause)
    except ValueError as error:
        return error


def _markers(error):
    """(message, `marker` local of its `_raise` frame) for every captured exception."""
    exc_info = (type(error), error, error.__traceback__)
    exceptions = exceptions_from_error_tuple(exc_info)
    for exception in exceptions:
        for frame in exception.get("stacktrace", {}).get("frames", []):
            frame["in_app"] = True
    attach_code_variables_to_frames(exceptions, exc_info, [], [])
    return [
        (
            exception["value"],
            next(
                (
                    frame.get("code_variables", {}).get("marker")
                    for frame in exception.get("stacktrace", {}).get("frames", [])
                    if frame["function"] == "_raise"
                ),
                None,
            ),
        )
        for exception in exceptions
    ]


class TestChainedExceptions:
    """Every exception in the list gets variables from its own traceback."""

    def test_explicit_cause(self):
        error = _caught("outer", _caught("middle", _caught("root")))
        assert _markers(error) == [
            ("outer", "outer"),
            ("middle", "middle"),
            ("root", "root"),
        ]

    def test_implicit_context(self):
        try:
            try:
                _raise("root")
            except ValueError:
                raise RuntimeError("outer")
        except RuntimeError as error:
            assert _markers(error) == [("outer", None), ("root", "root")]

    def test_outer_exception_that_was_never_raised(self):
        error = RuntimeError("outer")
        error.__cause__ = _caught("root")
        assert _markers(error) == [("outer", None), ("root", "root")]

    def test_cause_that_was_never_raised(self):
        cause = RuntimeError("middle")
        cause.__cause__ = _caught("root")
        assert _markers(_caught("outer", cause)) == [
            ("outer", "outer"),
            ("middle", None),
            ("root", "root"),
        ]

    def test_cyclic_chain(self):
        root = _caught("root")
        outer = _caught("outer", root)
        root.__cause__ = outer
        assert _markers(outer) == [("outer", "outer"), ("root", "root")]

    def test_chain_longer_than_the_exception_limit(self):
        error = None
        for index in range(_MAX_EXCEPTION_ENTRIES + 5):
            error = _caught(str(index), error)
        markers = _markers(error)
        assert len(markers) == _MAX_EXCEPTION_ENTRIES
        assert all(value == marker for value, marker in markers)

    @pytest.mark.skipif(
        sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11"
    )
    def test_group_members_and_their_causes(self):
        shared = _caught("shared")
        inner = ExceptionGroup("inner", [_caught("c"), shared])  # noqa: F821
        group = ExceptionGroup(  # noqa: F821
            "group", [_caught("a", _caught("a cause")), shared, inner, _caught("b")]
        )
        assert _markers(_caught("outer", group)) == [
            ("outer", "outer"),
            ("group", None),
            ("a", "a"),
            ("a cause", "a cause"),
            ("shared", "shared"),
            ("inner", None),
            ("c", "c"),
            ("b", "b"),
        ]


# --- 10. end to end ------------------------------------------------------------------


class TestEndToEnd:
    """The whole code-variables pipeline through a real subprocess: an uncaught
    exception is autocaptured and its payload (with code_variables) is printed by a
    before_send hook."""

    def test_code_variables_are_captured_and_masked(self, tmpdir):
        # the failing frame's locals: one safe dict, two secrets, one ignored dunder
        #   greeting="hello world"  count=42  data={"name": "test", ...}
        #   password=<secret-by-name>   note=<secret-by-value>   __hidden=<ignored>
        output = run_app(
            tmpdir,
            """
            make_client(capture_exception_code_variables=True)

            def trigger_error():
                greeting = "hello world"
                count = 42
                data = {"name": "test", "value": 123}
                password = "secret123"           # name matches -> redacted
                note = "contains_password_here"  # value matches -> redacted
                __hidden = "ignored"             # dunder -> skipped
                1 / 0

            trigger_error()
            """,
        )
        assert "ZeroDivisionError" in output
        assert "'code_variables':" in output  # the key form, not the temp-path word
        # scalars show up in the printed payload in their repr form
        assert "'greeting': 'hello world'" in output
        assert "'count': 42" in output
        # a dict variable is double-encoded as a JSON string (locks the wire format)
        assert '"data": "{\\"name\\": \\"test\\", \\"value\\": 123}"' in output
        # both secrets are redacted, and the ignored name never appears
        assert "'password': '%s'" % REDACTED in output
        assert "'note': '%s'" % REDACTED in output
        assert "'__hidden'" not in output

    def test_code_variables_are_not_captured_when_disabled(self, tmpdir):
        output = run_app(
            tmpdir,
            """
            make_client(capture_exception_code_variables=False)

            def trigger_error():
                value = "hello world"
                1 / 0

            trigger_error()
            """,
        )
        assert "ZeroDivisionError" in output
        # check the key forms (repr + JSON), not the bare word - the temp path that
        # gets serialized into the payload happens to contain "code_variables" too.
        assert "'code_variables':" not in output
        assert '"code_variables":' not in output

    def test_a_context_can_enable_and_customize_masking(self, tmpdir):
        # client has capture OFF; the context turns it ON with a custom "bank" pattern
        output = run_app(
            tmpdir,
            """
            client = make_client(capture_exception_code_variables=False)

            def process_data():
                bank = "should_be_masked"  # matched by the custom context pattern
                account = "visible"
                1 / 0

            with posthog.new_context(client=client):
                posthog.set_capture_exception_code_variables_context(True)
                posthog.set_code_variables_mask_patterns_context([r"(?i).*bank.*"])
                posthog.set_code_variables_ignore_patterns_context([])
                process_data()
            """,
        )
        assert "code_variables" in output
        assert "'bank': '%s'" % REDACTED in output
        assert "'account': 'visible'" in output

    def test_object_secret_is_never_emitted(self, tmpdir):
        # args = (PostgresConfig(host=..., password=<env secret>), Inputs(schema=...))
        # The secret is read from the environment so it is never a source literal.
        output = run_app(
            tmpdir,
            """
            from dataclasses import dataclass

            @dataclass
            class PostgresConfig:
                host: str
                password: str

            @dataclass
            class Inputs:
                schema_name: str

            make_client(capture_exception_code_variables=True)

            def trigger_error():
                secret = os.environ["TEST_DB_PASSWORD"]
                args = (
                    PostgresConfig(host="db.example.com", password=secret),
                    Inputs(schema_name="traffic_stats"),
                )
                1 / 0

            trigger_error()
            """,
            env={"TEST_DB_PASSWORD": "uHjH9WJuEV0VT2NKoP7zpQ"},
        )
        assert "code_variables" in output
        assert "uHjH9WJuEV0VT2NKoP7zpQ" not in output  # the secret never leaks
        assert REDACTED in output
        assert "PostgresConfig" in output  # surrounding context is kept
        assert "traffic_stats" in output

    def test_url_credential_masking_can_be_disabled(self, tmpdir):
        # db_uri = "postgresql://user:<env secret>@host/db" with a neutral name and no
        # masked keyword - so only the URL heuristic could scrub it, and it is off here.
        output = run_app(
            tmpdir,
            """
            make_client(
                capture_exception_code_variables=True,
                code_variables_mask_url_credentials=False,
            )

            def trigger_error():
                db_uri = "postgresql://user:" + os.environ["TEST_DB_PASSWORD"] + "@host/db"
                1 / 0

            trigger_error()
            """,
            env={"TEST_DB_PASSWORD": "p4ssRUNTIME"},
        )
        assert "code_variables" in output
        assert "p4ssRUNTIME" in output  # URL masking disabled -> credential retained


# --- entropy-based secret detection (last resort) ------------------------------------


KNOWN_FORMAT_SECRETS = [
    _key("sk-proj-", "T3BlbkFJabcd1234efgh5678ijkl9012mnop3456qrst7890wxyz"),  # OpenAI
    _key(
        "sk-", "Hf8sJd72hsKbNd83jdH5sQp2T3BlbkFJabcdEFGH1234ijklMNOPqrst"
    ),  # OpenAI legacy
    _key(
        "sk-ant-", "api03-aBcDeFgHiJkLmNoPqRsTuVwX0123456789-AbCdEf_gHiJkLmQQ"
    ),  # Anthropic
    _key("AKIA", "IOSFODNN7EXAMPLE"),  # AWS access key id (AWS's own doc example)
    _key("sk_live_", "4eC39HqLyjWDarjtT1zdp7dc"),  # Stripe secret key
    _key("pk_live_", "TYooMQauvdEDq54NiTphI7jx"),  # Stripe publishable key
    _key("ghp_", "16C7e42F292c6912E7710c838347Ae178B4a"),  # GitHub PAT
    _key(
        "github_pat_", "11ABCDEFG0aBcDeFgHiJkL_mNoPqRsTuVwXyZ0123456789abcdef"
    ),  # GitHub
    _key("glpat-", "aB1cD2eF3gH4iJ5kL6mN"),  # GitLab PAT
    _key(
        "xoxb-", "1234567890-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx"
    ),  # Slack bot token
    _key("AIza", "SyD-1a2B3c4D5e6F7g8H9i0JkLmNoPqRsTuVw"),  # Google API key
    _key(
        "eyJ", "hbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N"
    ),  # JWT
    _key("hf_", "aBcDeFgHiJkLmNoPqRsTuVwXyZ01234567"),  # Hugging Face
    _key("ya29.", "a0AfH6SMBx1y2z3-_abcDEFghiJKLmnoPQ"),  # Google OAuth
    _key("sq0atp-", "1a2B3c4D5e6F7g8H9i0JkL"),  # Square
    _key("glsa_", "aBcDeFgHiJkLmNoPqRsTuVwXyZ012345_a1b2c3d4"),  # Grafana
    _key("SK", "0123456789abcdef0123456789abcdef"),  # Twilio
    _key(
        "SG.", "aBcDeFgHiJkLmNoPqRsTuV.abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ"
    ),  # SendGrid
    _key("npm_", "aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"),  # npm
    _key("dapi", "0123456789abcdef0123456789abcdef"),  # Databricks
    _key(
        "PMAK-", "0123456789abcdef01234567-0123456789abcdef0123456789abcdef0123"
    ),  # Postman
    _key("lin_api_", "0123456789abcdef0123456789abcdef01234567"),  # Linear
    _key("shpat_", "0123456789abcdef0123456789abcdef"),  # Shopify
    _key("NRAK-", "0123456789ABCDEFGHIJKLMNOPQ"),  # New Relic
    _key("0123456789abcdef0123456789abcdef", "-us12"),  # Mailchimp
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA1234",  # PEM private key
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXkt",  # OpenSSH private key
]

HIGH_ENTROPY_SECRETS = [
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # AWS secret key (no prefix, base64)
    "xK9#mP2$vL5nQ8w!",  # strong password with symbols
    "P@ssw0rd!2024#Secure$Key",  # strong password
    "xK9mP2vL5nQ8wRtZ",  # strong password, no symbols
    "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH",  # random mixed-case+digit token
    "dGhpc2lzYVNlY3JldFRva2VuMTIzNA==",  # base64 blob
    "k3x9_q7m2_z8w4_p1v6_r5t0",  # random token split by underscores
    "a1b2c3d4e5_f6g7h8i9j0k1",  # random token, digits interleaved
    "Xkmp-qrvt-wzab-cdef-7",  # mixed-case token split by dashes
    "Trout.Cobalt.Ample.Pivot9",  # generated passphrase
    "Trout-Cobalt-Ample-Pivot",  # generated passphrase, no digit
    "vortex17-jigsaw4-quartz8-nymph29",  # generated passphrase, digits on words
    "v2_zqkmtvfjbdnrxwspghycuelaoski",  # version prefix on a random letter run
    "7kqzv-3mxpt-9brnw-2zflq",  # random digit-first chunks
    "ABCDE-12345-FGHIJ-67890",  # uppercase product key
    "948307qx-260581vm-793214bz-609528wk",  # long digit runs in each chunk
]

NON_SECRETS = [
    # structured high-entropy ids/hashes/encodings -- must never be flagged
    "550e8400-e29b-41d4-a716-446655440000",  # UUID v4 (lowercase)
    "F47AC10B-58CC-4372-A567-0E02B2C3D479",  # UUID (uppercase)
    "507f1f77bcf86cd799439011",  # Mongo ObjectId
    "e83c5163316f89bfbde7d9ab23ca2e25604af290",  # git SHA-1
    "d41d8cd98f00b204e9800998ecf8427e",  # md5 hex digest
    "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",  # sha256 hex
    "a7F2c9E1b4D8a3C6e0F5b2D9c7A1e4F8",  # pure mixed-case hex (treated as an id)
    # object reprs / structured strings -- common in code variables, high-entropy but
    # must stay readable (regression: a real prod event flagged the first one)
    "CheckActivityInput(proxy_record_id=UUID('019df333-e9e2-0000-fa8e-ba3dd4217c09'))",
    "<posthog.temporal.common._ActivityInterceptor object at 0xffff77a7a850>",
    "ExecuteActivityInput(fn=check_status,args=[Input(id=42,name=widget)])",
    # ordinary code values -- must stay readable for debugging
    "user_authentication_handler",  # snake_case identifier
    "orders_shipped_within_30_days",  # snake_case identifier with a number
    "checkout_latency_seconds_p95",  # snake_case identifier with a percentile
    "http.server.duration_p99",  # dotted metric name
    "claude-sonnet-4-20250514",  # dated model id
    "getUserByIdAndOrganization",  # camelCase identifier
    "getUserById2024",  # camelCase with digits
    "ApplicationConfigurationManager",  # PascalCase class name
    "PENDING_APPROVAL",  # SCREAMING_CASE enum
    "created-at-descending",  # dashed slug
    "application/json",  # mime type
    "alice.smith@example.com",  # email
    "the quick brown fox jumps over",  # prose (has spaces)
    "/usr/local/lib/python3.13/site-packages/posthog/client.py",  # unix path
    "C:\\Users\\admin\\app\\config.yaml",  # windows path
    "https://api.example.com/v2/users/12345/orders",  # url
    "1234567890123456",  # long number
    "3.141592653589793",  # float
    "2026-06-23T11:11:00.000Z",  # ISO timestamp
    "v1.2.3-beta.4",  # version string
    "active",  # short word
]


class TestSecretDetection:
    """The entropy-based last-resort detector: catches vendor keys and strong
    random secrets, while leaving ids/hashes/identifiers/paths readable."""

    @pytest.mark.parametrize("value", KNOWN_FORMAT_SECRETS)
    def test_known_vendor_formats_are_detected(self, value):
        assert _looks_like_secret(value) is True

    @pytest.mark.parametrize("value", HIGH_ENTROPY_SECRETS)
    def test_high_entropy_secrets_are_detected(self, value):
        assert _looks_like_secret(value) is True

    @pytest.mark.parametrize("value", NON_SECRETS)
    def test_non_secrets_are_not_flagged(self, value):
        assert _looks_like_secret(value) is False

    def test_uuids_and_object_ids_are_never_flagged(self):
        assert _looks_like_secret("550e8400-e29b-41d4-a716-446655440000") is False
        assert _looks_like_secret("507f1f77bcf86cd799439011") is False

    def test_short_strings_bail_cheaply(self):
        assert _looks_like_secret("xK9#mP2$") is False
        assert _is_high_entropy_secret("xK9#mP2$") is False

    def test_pure_hex_is_treated_as_an_id_not_a_secret(self):
        assert _is_high_entropy_secret("d41d8cd98f00b204e9800998ecf8427e") is False

    # -- integration with the masking pipeline --------------------------------------

    @pytest.mark.parametrize("statements", [3, 60], ids=["just-over-200", "near-2048"])
    def test_known_format_inside_a_long_string_is_detected(self, statements):
        # a key embedded in a longer string, e.g. a SQL query that inlines credentials
        query = "SET max_execution_time = 30; " * statements + (
            "DESCRIBE TABLE s3('https://bucket.example.com/data/', "
            f"'{_key('AKIA', 'IOSFODNN7EXAMPLE')}', "
            f"'{_key('wJalrXUtnFEMI/K7MDENG', '/bPxRfiCYEXAMPLEKEY')}', 'Parquet')"
        )
        assert 200 < len(query) <= _MAX_VALUE_LENGTH_FOR_PATTERN_MATCH
        assert _looks_like_secret(query) is True
        assert extract(query=query) == {"query": REDACTED}

    @pytest.mark.parametrize(
        "text",
        [
            "https://example.com/login?next=https%3A%2F%2Fapi.example.com%2Fv1%3Fkey%3D",
            'config dump: {"keys": "old\\n',
        ],
        ids=["percent-encoded-url", "escaped-newline"],
    )
    def test_known_format_after_a_letter_or_digit_is_redacted(self, text):
        # `%3D` and `\n` end in a letter or digit, and a URL or a space turns off the
        # entropy check, so a word boundary before `sk-` would let the key through
        key = _key("sk-proj-", "T3BlbkFJabcd1234efgh5678ijkl9012mnop3456qrst7890wxyz")
        assert mask(text + key) == REDACTED

    def test_high_entropy_value_in_a_neutral_variable_is_redacted(self):
        result = extract(api_response="n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH")
        assert result == {"api_response": REDACTED}

    def test_secret_inside_a_nested_structure_is_redacted(self):
        out = mask(
            {"entries": [_key("sk_live_", "4eC39HqLyjWDarjtT1zdp7dc"), "plain-value"]}
        )
        assert out == {"entries": [REDACTED, "plain-value"]}

    def test_object_id_value_survives(self):
        result = extract(order_id="507f1f77bcf86cd799439011")
        assert result == {"order_id": "507f1f77bcf86cd799439011"}

    def test_opaque_object_whose_repr_is_a_secret_is_redacted(self):
        # an untraversable object whose __repr__ is a bare token must not bypass
        # detection through the repr fallback
        class OpaqueToken:
            __slots__ = ()

            def __repr__(self):
                return "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH"

        assert mask(OpaqueToken()) == REDACTED

    def test_ordinary_object_repr_is_not_redacted(self):
        class Thing:
            __slots__ = ()

            def __repr__(self):
                return "<Thing alive=True count=3>"

        assert mask(Thing()) == "<Thing alive=True count=3>"

    def test_detection_can_be_disabled(self):
        config = _MaskingConfig.build(
            list(DEFAULT_CODE_VARIABLES_MASK_PATTERNS), [], detect_secrets=False
        )
        secret = "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH"
        assert _mask_value(secret, config) == secret

    def test_detection_is_independent_of_url_scrubbing(self):
        config = _MaskingConfig.build(
            [], [], mask_url_credentials=False, detect_secrets=True
        )
        assert _mask_value("n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH", config) == REDACTED

    def test_end_to_end_neutral_named_secret_is_redacted(self, tmpdir):
        # neutral local, no keyword, no known prefix -> only the entropy gate can catch it
        output = run_app(
            tmpdir,
            """
            make_client(capture_exception_code_variables=True)

            def trigger_error():
                handle = os.environ["TEST_TOKEN"]
                1 / 0

            trigger_error()
            """,
            env={"TEST_TOKEN": "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH"},
        )
        assert "code_variables" in output
        assert "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH" not in output
        assert REDACTED in output

    def test_end_to_end_detection_disabled_via_client_option(self, tmpdir):
        # detection off on the client -> value captured verbatim (full public plumbing)
        output = run_app(
            tmpdir,
            """
            make_client(
                capture_exception_code_variables=True,
                code_variables_detect_secrets=False,
            )

            def trigger_error():
                handle = os.environ["TEST_TOKEN"]
                1 / 0

            trigger_error()
            """,
            env={"TEST_TOKEN": "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH"},
        )
        assert "code_variables" in output
        assert "n8fK2pQ9vX7mL4wR8tY3uZ6bC1dE5gH" in output  # detection off -> retained


@pytest.mark.parametrize(
    "base, value, expected",
    [
        (str, "contains_password_here", REDACTED),
        (int, 42, 42),
        (float, 1.5, 1.5),
        (float, float("inf"), "inf"),
    ],
)
def test_scalar_subclasses_are_masked_before_object_attribute_traversal(
    base, value, expected
):
    class Scalar(base):
        pass

    scalar = Scalar(value)
    scalar.extra = {"password": "not part of the scalar wire representation"}
    assert mask(scalar) == expected
    assert encode(scalar) == expected


def test_oversized_namedtuple_is_replaced_without_reading_items():
    class Wide(collections.namedtuple("Wide", [f"field{n}" for n in range(51)])):
        def __iter__(self):
            raise AssertionError("oversized values must not be read")

    assert mask(Wide(*range(51))) == TOO_LONG


@pytest.mark.parametrize(
    "value, expected", [(float("nan"), "nan"), (float("inf"), "inf")]
)
def test_disabled_masking_still_encodes_non_finite_numbers_as_strings(value, expected):
    config = _MaskingConfig.build(
        [], [], mask_url_credentials=False, detect_secrets=False
    )
    assert _encode_variable(value, config, VariableSizeLimiter()) == expected


def test_numeric_variables_charge_the_shared_budget_without_string_truncation():
    limiter = VariableSizeLimiter(max_size=3)
    assert encode(123, limiter=limiter) == 123
    assert limiter.get_remaining_space() == 0
    assert encode(1, limiter=limiter) is None


def test_encoding_failure_uses_masked_repr_and_charges_the_budget():
    # Reading this dict fails before it can be serialized structurally. Its repr holds
    # a named secret, so the fallback must redact rather than expose that repr.
    broken = _BrokenDict(password="hunter2")
    limiter = VariableSizeLimiter(max_size=len(REDACTED))
    assert encode(broken, limiter=limiter) == REDACTED
    assert limiter.get_remaining_space() == 0
    assert encode(broken, limiter=limiter) is None


def test_disabling_name_patterns_does_not_read_property_getters():
    class Opaque:
        __slots__ = ()

        @property
        def password(self):
            raise AssertionError("masking must not read getters")

        def __repr__(self):
            return "<opaque>"

    assert mask(Opaque(), patterns=[]) == "<opaque>"
    assert mask(Opaque())["password"] == REDACTED
